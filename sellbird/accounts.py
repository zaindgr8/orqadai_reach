"""Several people, each with their own Orqad Reach: ``sellbird accounts``.

One small server stands in front. It signs people in and passes each
person's requests to *their own* dashboard process, which runs in their own
home folder (``SELLBIRD_HOME``): their own database, settings, keys, mailbox
sign-in and engine. Nothing in a member's process knows another home exists,
so there is no shared table a forgotten filter could leak from.

- **The owner** signs in with DASHBOARD_LOGIN_EMAIL / DASHBOARD_LOGIN_PASSWORD
  from .env and gets this install's own home. That works without Supabase.
- **Members the owner creates** on the Users page sign in with the password
  the owner set. It is kept here only as a salted scrypt hash.
- **Members who sign up themselves** go through Supabase Auth (SUPABASE_URL and
  SUPABASE_PUBLISHABLE_KEY, both public values; no secret key is used), which
  holds their passwords. They get in only once the owner has added their
  address or approved them.

The browser holds one random session id in an HttpOnly cookie, stored here
only as a hash. A dashboard's own token never reaches the browser.

Processes share one operating-system user. That separates people using the
app, not someone who can run programs on this computer.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.staticfiles import StaticFiles

from sellbird import dashboard_auth as auth
from sellbird import dashboard_instance
from sellbird.home import bundled_defaults, seed_home
from sellbird.paths import HOME_ENV, PROJECT_ROOT

logger = logging.getLogger("orqad_reach.accounts")

WEB_DIR = Path(__file__).parent / "web"
OWNER_ID = "owner"
COOKIE = "orqad_session"
SESSION_SECONDS = 7 * 24 * 3600
MAX_BODY = 10_000_000
START_SECONDS = 40
PROXY_TIMEOUT = httpx.Timeout(300.0, connect=5.0)
_EMAIL_RE = re.compile(r"^[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\"]+$")
_ID_RE = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
_UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}

# What a member's process may inherit. Everything else in this server's
# environment (the owner's keys above all) stays here.
_ENV_KEPT = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL",
             "LC_CTYPE", "TZ", "SYSTEMROOT", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PATHEXT",
             "SSL_CERT_FILE", "SSL_CERT_DIR")
# The Google app people sign their own Gmail in to. It names this app; it
# gives no access to anyone's mail.
_APP_IDENTITY = ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "M365_CLIENT_ID", "M365_TENANT_ID")

# Refused for members: these reach into the owner's computer, not a workspace.
_OWNER_ONLY = (re.compile(r"^/api/agents/"), re.compile(r"^/api/desktop"))
# The dashboard's own sign-ins, which this server replaces for everyone.
_NOT_PROXIED = re.compile(r"^/api/(?:login|pane)(?:/|$)")

# Written before the defaults are copied: on an install trained for its
# owner, the "defaults" in skills/ describe the owner's company.
_BLANK_KNOWLEDGE = {
    "skills/product_knowledge.md": "# Product knowledge\n\nNothing here yet. Fill in Your company, "
                                   "or let Orqad Reach read your website.\n",
    "skills/competitive_intel.md": "# Competitors\n\nNothing here yet.\n",
}


class AccountError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "refused"):
        super().__init__(message)
        self.message, self.status, self.code = message, status, code


@dataclass(frozen=True)
class Account:
    id: str
    email: str
    status: str           # active | pending | blocked

    @property
    def owner(self) -> bool:
        return self.id == OWNER_ID


def clean_email(value) -> str:
    email = str(value or "").strip().lower()
    return email if len(email) <= 254 and _EMAIL_RE.match(email) else ""


def check_new_password(password: str) -> str:
    if not 8 <= len(password) <= 72:
        raise AccountError("Choose a password of 8 to 72 characters.")
    return password


def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=2**26)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"{salt.hex()}:{_scrypt(password, salt).hex()}"


def password_matches(password: str, stored: str) -> bool:
    salt, _, digest = stored.partition(":")
    return hmac.compare_digest(_scrypt(password, bytes.fromhex(salt)), bytes.fromhex(digest))


# ── Who has an account ──


class Accounts:
    """The register: members, invited addresses, sessions, and the hashed
    passwords of members the owner created."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL CHECK (status IN ('active','pending','blocked')),
                    created_at REAL NOT NULL, last_seen REAL);
                CREATE TABLE IF NOT EXISTS invites (email TEXT PRIMARY KEY, created_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY, account_id TEXT NOT NULL, expires_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS passwords (account_id TEXT PRIMARY KEY, hash TEXT NOT NULL);
            """)
        if os.name != "nt":
            os.chmod(self.path, 0o600)

    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row

        class _Closing:
            def __enter__(self):
                return db

            def __exit__(self, kind, *_):
                db.rollback() if kind else db.commit()
                db.close()
        return _Closing()

    def get(self, account_id: str) -> Account | None:
        with self._db() as db:
            r = db.execute("SELECT id, email, status FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return Account(**dict(r)) if r else None

    def signed_in(self, user_id: str, email: str, *, email_proved: bool) -> Account:
        """The account for a person Supabase just vouched for. A new one is
        active only when the owner added that address and Supabase made them
        prove it is theirs; anyone else waits for the owner."""
        if not _ID_RE.match(user_id or ""):
            raise AccountError("Sign-in failed. Try again.", 502, "bad_answer")
        now = time.time()
        with self._db() as db:
            row = db.execute("SELECT status FROM accounts WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                # The login behind an address was deleted and made again: a new
                # person as far as anyone can tell, so never the old workspace.
                if db.execute("SELECT 1 FROM accounts WHERE email = ?", (email,)).fetchone():
                    raise AccountError("This email already belongs to another account here. Ask the owner.",
                                       409, "email_taken")
                invited = db.execute("SELECT 1 FROM invites WHERE email = ?", (email,)).fetchone()
                status = "active" if invited and email_proved else "pending"
                db.execute("INSERT INTO accounts (id, email, status, created_at) VALUES (?,?,?,?)",
                           (user_id, email, status, now))
                db.execute("DELETE FROM invites WHERE email = ?", (email,))
            db.execute("UPDATE accounts SET last_seen = ? WHERE id = ?", (now, user_id))
        return self.get(user_id)

    def create(self, email: str, password_hash: str) -> Account:
        """A member the owner made, able to sign in at once."""
        account_id, now = str(uuid.uuid4()), time.time()
        with self._db() as db:
            if db.execute("SELECT 1 FROM accounts WHERE email = ?", (email,)).fetchone():
                raise AccountError("This email already has an account. Use New password in the list below.",
                                   409, "email_taken")
            db.execute("INSERT INTO accounts (id, email, status, created_at) VALUES (?,?,'active',?)",
                       (account_id, email, now))
            db.execute("INSERT INTO passwords VALUES (?,?)", (account_id, password_hash))
            db.execute("DELETE FROM invites WHERE email = ?", (email,))
        return self.get(account_id)

    def set_password(self, account_id: str, password_hash: str) -> None:
        """Replace a password and sign the person out everywhere. From now on
        they sign in with this one, however the account was made."""
        with self._db() as db:
            if not db.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone():
                raise AccountError("No such user.", 404, "not_found")
            db.execute("INSERT OR REPLACE INTO passwords VALUES (?,?)", (account_id, password_hash))
            db.execute("DELETE FROM sessions WHERE account_id = ?", (account_id,))

    def local(self, email: str) -> tuple[Account, str] | None:
        """The account and password hash, when this server holds the password."""
        with self._db() as db:
            r = db.execute("SELECT a.id, a.email, a.status, p.hash FROM accounts a "
                           "JOIN passwords p ON p.account_id = a.id WHERE a.email = ?", (email,)).fetchone()
        return (Account(r["id"], r["email"], r["status"]), r["hash"]) if r else None

    def seen(self, account_id: str) -> None:
        with self._db() as db:
            db.execute("UPDATE accounts SET last_seen = ? WHERE id = ?", (time.time(), account_id))

    def set_status(self, account_id: str, status: str) -> Account:
        with self._db() as db:
            if not db.execute("UPDATE accounts SET status = ? WHERE id = ?", (status, account_id)).rowcount:
                raise AccountError("No such user.", 404, "not_found")
            if status != "active":
                db.execute("DELETE FROM sessions WHERE account_id = ?", (account_id,))
        return self.get(account_id)

    def invite(self, email: str) -> str:
        """Let this address in. Returns "invited", or "active" when someone
        who already signed up with it was waiting."""
        with self._db() as db:
            row = db.execute("SELECT id, status FROM accounts WHERE email = ?", (email,)).fetchone()
            if row is None:
                db.execute("INSERT OR IGNORE INTO invites VALUES (?, ?)", (email, time.time()))
                return "invited"
        if row["status"] != "active":
            self.set_status(row["id"], "active")
        return "active"

    def uninvite(self, email: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM invites WHERE email = ?", (email,))

    def everyone(self) -> dict:
        with self._db() as db:
            return {
                "users": [dict(r) for r in db.execute(
                    "SELECT id, email, status, created_at, last_seen FROM accounts "
                    "ORDER BY status = 'pending' DESC, created_at")],
                "invites": [r["email"] for r in db.execute("SELECT email FROM invites ORDER BY created_at")],
            }

    # Sessions: the browser has the id, this file only its hash.

    @staticmethod
    def _hash(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def open_session(self, account_id: str) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self._db() as db:
            db.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            db.execute("INSERT INTO sessions VALUES (?,?,?)", (self._hash(token), account_id, now + SESSION_SECONDS))
        return token

    def session_account(self, token: str) -> str | None:
        if not token:
            return None
        with self._db() as db:
            r = db.execute("SELECT account_id FROM sessions WHERE token_hash = ? AND expires_at > ?",
                           (self._hash(token), time.time())).fetchone()
        return r["account_id"] if r else None

    def close_session(self, token: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (self._hash(token or ""),))


# ── Supabase Auth ──

_SUPABASE_SAYS = {
    "invalid_credentials": "That email and password don't match.",
    "email_not_confirmed": "Confirm your email first: open the link we sent you, then sign in.",
    "weak_password": "Choose a stronger password: at least 8 characters, not a common one.",
    "over_email_send_rate_limit": "Too many emails were sent. Wait an hour and try again.",
    "over_request_rate_limit": "Too many attempts. Wait a few minutes and try again.",
    "email_address_not_authorized": "The confirmation email couldn't be sent. The owner needs to connect "
                                    "an email service in Supabase first.",
    "email_address_invalid": "That email address can't be used.",
    "signup_disabled": "New accounts are switched off.",
    "same_password": "That is already your password. Choose a different one.",
    "user_banned": "This account is blocked.",
}


class Supabase:
    def __init__(self, url: str, key: str, transport=None):
        self.url, self.key, self._transport = (url or "").rstrip("/"), key or "", transport

    @property
    def ready(self) -> bool:
        parts = urlsplit(self.url)
        # The publishable key only: a secret one would skip every rule there.
        return parts.scheme == "https" and bool(parts.hostname) and bool(self.key) \
            and not self.key.startswith("sb_secret_")

    async def _call(self, method: str, path: str, *, body=None, bearer: str = "", params=None) -> dict:
        if not self.ready:
            raise AccountError("New accounts aren't set up yet. The owner adds SUPABASE_URL and "
                               "SUPABASE_PUBLISHABLE_KEY to .env.", 503, "not_set_up")
        headers = {"apikey": self.key}
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        try:
            async with httpx.AsyncClient(timeout=20, transport=self._transport) as client:
                r = await client.request(method, f"{self.url}/auth/v1/{path}", json=body,
                                         headers=headers, params=params)
            data = r.json() if r.content else {}
        except (httpx.HTTPError, ValueError):
            raise AccountError("Can't reach the sign-in service. Check the internet connection "
                               "and try again.", 503, "unreachable") from None
        data = data if isinstance(data, dict) else {}
        if r.status_code >= 400:
            code = str(data.get("error_code") or data.get("code") or "")
            status = 429 if r.status_code == 429 else 401 if code == "invalid_credentials" else 400
            raise AccountError(_SUPABASE_SAYS.get(code, "That didn't work. Try again."), status,
                               code or "refused")
        return data

    async def sign_in(self, email: str, password: str) -> dict:
        data = await self._call("POST", "token", params={"grant_type": "password"},
                                body={"email": email, "password": password})
        return data.get("user") if isinstance(data.get("user"), dict) else {}

    async def sign_up(self, email: str, password: str, back_to: str) -> None:
        await self._call("POST", "signup", params={"redirect_to": back_to},
                         body={"email": email, "password": password})

    async def forgot(self, email: str, back_to: str) -> None:
        await self._call("POST", "recover", params={"redirect_to": back_to}, body={"email": email})

    async def set_password(self, access_token: str, password: str) -> None:
        await self._call("PUT", "user", bearer=access_token, body={"password": password})

    async def proves_email(self) -> bool:
        """Whether Supabase makes people open a link before they can sign in."""
        try:
            return (await self._call("GET", "settings")).get("mailer_autoconfirm") is False
        except AccountError:
            return False


# ── One running dashboard per person ──


class Space:
    def __init__(self, process, base: str, token: str):
        self.process, self.base, self.token = process, base, token

    @property
    def alive(self) -> bool:
        return self.process.poll() is None


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Spaces:
    """Starts each person's dashboard when they first need it."""

    def __init__(self, root: Path, app_identity: dict[str, str] | None = None):
        self.root = Path(root)
        self.app_identity = {k: v for k, v in (app_identity or {}).items() if k in _APP_IDENTITY and v}
        self._running: dict[str, Space] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def home(self, account: Account) -> Path:
        if account.owner:
            return self.root
        if not _ID_RE.match(account.id):     # it becomes a folder name
            raise AccountError("No such user.", 404, "not_found")
        return self.root / "data" / "accounts" / account.id

    def prepare(self, account: Account) -> Path:
        """The member's folder, with neutral defaults. Never overwrites."""
        home = self.home(account)
        if account.owner:
            return home
        home.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(home, 0o700)
        for name, text in _BLANK_KNOWLEDGE.items():
            path = home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_text(text, encoding="utf-8")
        seed_home(home, bundled_defaults())
        env_file = home / ".env"
        if not env_file.exists():
            fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.write(fd, b"# This person's own keys. Added in Set up, Sending and keys.\n")
            os.close(fd)
        return home

    def environment(self, account: Account, home: Path) -> dict[str, str]:
        if account.owner:
            env = dict(os.environ)
            if home != PROJECT_ROOT:
                env[HOME_ENV] = str(home)
            return env
        from dotenv import dotenv_values
        own = dotenv_values(home / ".env")      # their own Google app wins over the shared one
        env = {k: os.environ[k] for k in _ENV_KEPT if k in os.environ}
        shared = {k: v for k, v in self.app_identity.items() if not (own.get(k) or "").strip()}
        return {**env, **shared, HOME_ENV: str(home)}

    async def get(self, account: Account) -> Space:
        lock = self._locks.setdefault(account.id, asyncio.Lock())
        async with lock:
            space = self._running.get(account.id)
            if space is None or not space.alive:
                space = await self._start(account)
                self._running[account.id] = space
            return space

    async def _start(self, account: Account) -> Space:
        home = await asyncio.to_thread(self.prepare, account)
        data = home / "data"
        data.mkdir(parents=True, exist_ok=True)
        port = free_port()
        with open(data / "dashboard.log", "ab") as log:
            # stdout prints the unlock link, token included: not into a file.
            process = subprocess.Popen(
                [sys.executable, "-m", "sellbird", "dashboard", "--port", str(port)],
                cwd=str(home), env=self.environment(account, home),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log)
        deadline = time.monotonic() + START_SECONDS
        try:
            while time.monotonic() < deadline and process.poll() is None:
                info = dashboard_instance.read(data)
                if info is not None and info.pid == process.pid and info.port == port:
                    base = f"http://127.0.0.1:{port}"
                    try:
                        async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
                            r = await client.get(base + "/api/instance")
                        if r.json().get("instance") == info.instance:
                            token = auth.TokenStore(data / "dashboard-token").get()
                            return Space(process, base, token)
                    except (httpx.HTTPError, ValueError):
                        pass
                await asyncio.sleep(0.15)
        except BaseException:
            process.terminate()
            raise
        process.terminate()
        logger.error("a dashboard did not start; see %s", data / "dashboard.log")
        raise AccountError("Your workspace didn't start. Try again in a moment.", 503, "not_started")

    async def stop_engine(self, account: Account) -> None:
        """Stop this person's engine, so nothing more is sent for them."""
        space = await self.get(account)
        async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
            await client.post(space.base + "/api/sellbird/stop",
                              headers={"Authorization": f"Bearer {space.token}"})

    async def close(self, account_id: str) -> None:
        space = self._running.pop(account_id, None)
        if space is None or not space.alive:
            return
        space.process.terminate()
        try:
            await asyncio.to_thread(space.process.wait, 10)
        except subprocess.TimeoutExpired:
            space.process.kill()

    async def close_all(self) -> None:
        await asyncio.gather(*(self.close(i) for i in list(self._running)))


# ── The server ──


class Limiter:
    """Slows down guessing: a few tries a minute per address, and overall."""

    def __init__(self, each: int = 5, total: int = 40, window: float = 60.0):
        self.each, self.total, self.window = each, total, window
        self._tries: list[tuple[float, str]] = []

    def check(self, who: str) -> None:
        now = time.monotonic()
        self._tries = [t for t in self._tries if now - t[0] < self.window]
        if len(self._tries) >= self.total or sum(w == who for _, w in self._tries) >= self.each:
            raise AccountError("Too many attempts. Wait a minute and try again.", 429, "too_many_attempts")
        self._tries.append((now, who))

    def clear(self, who: str) -> None:
        self._tries = [t for t in self._tries if t[1] != who]


def build_gateway(*, root: Path = PROJECT_ROOT, supabase: Supabase, owner=lambda: ("", ""),
                  spaces: Spaces | None = None, public_url: str = "",
                  start_owner: bool = False) -> FastAPI:
    """``owner`` returns the owner's (email, password) as .env has them now."""
    accounts = Accounts(Path(root) / "data" / "accounts.db")
    spaces = spaces or Spaces(root)
    limiter = Limiter()
    public = urlsplit(public_url.rstrip("/")) if public_url else None

    @asynccontextmanager
    async def lifespan(_):
        async def warm():
            try:
                await spaces.get(Account(OWNER_ID, "", "active"))
            except AccountError as e:
                logger.error("%s", e.message)
        # The owner's agent finds the dashboard by its running process.
        task = asyncio.create_task(warm()) if start_owner else None
        yield
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await spaces.close_all()

    app = FastAPI(title="Orqad Reach accounts", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
    app.state.accounts, app.state.spaces = accounts, spaces

    def origin(request: Request) -> str:
        host = request.headers.get("host", "").lower()
        if public and host == public.netloc.lower():
            return f"{public.scheme}://{public.netloc}".lower()
        return f"http://{host}"

    def current(request: Request) -> Account | None:
        account_id = accounts.session_account(request.cookies.get(COOKIE, ""))
        if account_id == OWNER_ID:
            return Account(OWNER_ID, owner()[0].strip().lower(), "active")
        account = accounts.get(account_id) if account_id else None
        return account if account and account.status == "active" else None

    def require_owner(request: Request) -> Account:
        account = current(request)
        if account is None:
            raise AccountError("Sign in first.", 401, "unauthorized")
        if not account.owner:
            raise AccountError("Only the owner can do this.", 403, "owner_only")
        return account

    async def fields(request: Request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            body = None
        return body if isinstance(body, dict) else {}

    def signed_in(request: Request, account_id: str) -> JSONResponse:
        accounts.close_session(request.cookies.get(COOKIE, ""))
        r = JSONResponse({"success": True})
        r.set_cookie(COOKIE, accounts.open_session(account_id), max_age=SESSION_SECONDS, httponly=True,
                     samesite="lax", secure=origin(request).startswith("https"), path="/")
        return r

    @app.exception_handler(AccountError)
    async def _refused(_, e: AccountError):
        return JSONResponse({"success": False, "error": e.code, "message": e.message}, status_code=e.status)

    @app.middleware("http")
    async def _guard(request: Request, call_next):
        def deny(status, code, message):
            return JSONResponse({"success": False, "error": code, "message": message}, status_code=status)

        response = None
        hosts = request.headers.getlist("host")
        name = auth.parse_host(hosts[0]) if len(hosts) == 1 else None
        local = name is not None and auth.is_loopback(name)
        if not local and not (public and len(hosts) == 1 and hosts[0].lower() == public.netloc.lower()):
            response = deny(400, "bad_host", "This address isn't allowed.")
        else:
            navigation = (request.method in ("GET", "HEAD")
                          and request.headers.get("sec-fetch-mode") == "navigate")
            sent = request.headers.getlist("origin")
            site = request.headers.get("sec-fetch-site", "same-origin").lower()
            if not navigation and ((sent and (len(sent) != 1 or sent[0].lower() != origin(request)))
                                   or site not in ("same-origin", "none")):
                response = deny(403, "cross_origin", "Cross-site requests are refused.")
            elif request.method in _UNSAFE:
                length = request.headers.get("content-length", "0")
                has_body = bool(request.headers.get("transfer-encoding")) or length not in ("", "0")
                kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
                if has_body and kind != "application/json":
                    response = deny(415, "unsupported_media_type", "Request bodies must be application/json.")
                elif not length.isdigit() or int(length) > MAX_BODY:
                    response = deny(413, "too_large", "That is too large.")
        if response is None:
            response = await call_next(request)
        for key, value in auth.SECURITY_HEADERS:
            response.headers[key.decode()] = value.decode()
        return response

    # Signing in

    @app.get("/account")
    async def account_page(request: Request):
        return HTMLResponse((WEB_DIR / "account.html").read_text(encoding="utf-8"))

    @app.get("/account/me")
    async def me(request: Request):
        account = current(request)
        if account is None:
            raise AccountError("Sign in first.", 401, "unauthorized")
        waiting = sum(u["status"] == "pending" for u in accounts.everyone()["users"]) if account.owner else 0
        return {"email": account.email, "owner": account.owner, "waiting": waiting}

    @app.post("/account/sign-in")
    async def sign_in(request: Request):
        body = await fields(request)
        email, password = clean_email(body.get("email")), str(body.get("password") or "")
        if not email or not password or len(password) > 1000:
            raise AccountError("Enter your email and password.")
        limiter.check(email)
        owner_email, owner_password = owner()
        if owner_email and owner_password and email == owner_email.strip().lower():
            # Never passed on: a Supabase account made with the owner's
            # address must not open the owner's workspace.
            if not hmac.compare_digest(password.encode(), owner_password.encode()):
                raise AccountError("That email and password don't match.", 401, "invalid_credentials")
            limiter.clear(email)
            return signed_in(request, OWNER_ID)
        local = accounts.local(email)
        if local:
            # Never passed on either: a Supabase login made with this address
            # must not open the workspace the owner made.
            account, stored = local
            if not await asyncio.to_thread(password_matches, password, stored):
                raise AccountError("That email and password don't match.", 401, "invalid_credentials")
            accounts.seen(account.id)
        else:
            user = await supabase.sign_in(email, password)
            if clean_email(user.get("email")) != email:
                raise AccountError("Sign-in failed. Try again.", 502, "bad_answer")
            proved = bool(user.get("email_confirmed_at")) and await supabase.proves_email()
            account = accounts.signed_in(str(user.get("id") or "").lower(), email, email_proved=proved)
        limiter.clear(email)
        if account.status == "blocked":
            raise AccountError("This account is blocked. Ask the owner.", 403, "blocked")
        if account.status == "pending":
            raise AccountError("Your account is ready and waiting for the owner to approve it. "
                               "Sign in again once they have.", 403, "pending")
        return signed_in(request, account.id)

    @app.post("/account/sign-up")
    async def sign_up(request: Request):
        body = await fields(request)
        email, password = clean_email(body.get("email")), str(body.get("password") or "")
        if not email:
            raise AccountError("Enter a valid email address.")
        check_new_password(password)
        limiter.check(email)
        if email == owner()[0].strip().lower() or accounts.local(email):
            raise AccountError("This email already has an account. Sign in instead.", 409, "email_taken")
        await supabase.sign_up(email, password, origin(request) + "/account")
        if await supabase.proves_email():
            message = "Check your email and open the link to confirm your address. Then sign in here."
        else:
            message = "Your account is made. You can sign in now."
        return {"success": True, "message": message}

    @app.post("/account/forgot")
    async def forgot(request: Request):
        email = clean_email((await fields(request)).get("email"))
        if not email:
            raise AccountError("Enter your email address first.")
        limiter.check(email)
        if email != owner()[0].strip().lower() and not accounts.local(email):
            await supabase.forgot(email, origin(request) + "/account")
        return {"success": True, "message": "If you signed up yourself, a link to choose a new password is on "
                                            "its way. If someone made your account for you, ask them for a new one."}

    @app.post("/account/new-password")
    async def new_password(request: Request):
        body = await fields(request)
        password, token = str(body.get("password") or ""), str(body.get("access_token") or "")
        check_new_password(password)
        if not re.fullmatch(r"[A-Za-z0-9._-]{20,4096}", token):
            raise AccountError("This link has expired. Ask for a new one.")
        limiter.check("new-password")
        await supabase.set_password(token, password)
        return {"success": True, "message": "Your new password is saved. Sign in with it."}

    @app.post("/account/sign-out")
    async def sign_out(request: Request):
        accounts.close_session(request.cookies.get(COOKIE, ""))
        r = JSONResponse({"success": True})
        r.delete_cookie(COOKIE, path="/")
        return r

    # The owner's Users page

    @app.get("/account/users")
    async def users_page(request: Request):
        account = current(request)
        if account is None or not account.owner:
            return RedirectResponse("/", status_code=303)
        return HTMLResponse((WEB_DIR / "users.html").read_text(encoding="utf-8"))

    @app.get("/account/api/users")
    async def users(request: Request):
        me_ = require_owner(request)
        return {"owner": me_.email, "sign_up_ready": supabase.ready,
                "sign_up_url": origin(request) + "/account", **accounts.everyone()}

    @app.post("/account/api/users")
    async def add_user(request: Request):
        me_ = require_owner(request)
        body = await fields(request)
        email = clean_email(body.get("email"))
        if not email:
            raise AccountError("Enter a valid email address.")
        if email == me_.email:
            raise AccountError("That's your own address.")
        if "password" in body:
            password = check_new_password(str(body["password"] or ""))
            accounts.create(email, await asyncio.to_thread(hash_password, password))
            return {"success": True, "status": "created"}
        return {"success": True, "status": accounts.invite(email)}

    @app.post("/account/api/invites/remove")
    async def remove_invite(request: Request):
        require_owner(request)
        accounts.uninvite(clean_email((await fields(request)).get("email")))
        return {"success": True}

    @app.post("/account/api/users/{account_id}/{action}")
    async def change_user(account_id: str, action: str, request: Request):
        require_owner(request)
        if action == "approve":
            accounts.set_status(account_id, "active")
        elif action == "password":
            password = check_new_password(str((await fields(request)).get("password") or ""))
            accounts.set_password(account_id, await asyncio.to_thread(hash_password, password))
        elif action == "block":
            account = accounts.set_status(account_id, "blocked")   # signed out first
            stopped = True
            if (spaces.home(account) / "data" / "sellbird.db").exists():
                try:
                    await spaces.stop_engine(account)
                except (AccountError, httpx.HTTPError):
                    stopped = False
            await spaces.close(account_id)
            if not stopped:
                return {"success": True, "message": "Blocked, but their engine may still be running. "
                                                    "Restart this computer to be sure."}
        else:
            raise AccountError("Unknown action.", 404, "not_found")
        return {"success": True}

    # Everyone's own dashboard

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    @app.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
    async def workspace(path: str, request: Request):
        account = current(request)
        target = "/" + path
        if account is None:
            if target == "/":
                return RedirectResponse("/account", status_code=303)
            raise AccountError("Sign in first.", 401, "unauthorized")
        if _NOT_PROXIED.match(target):
            raise AccountError("Not found.", 404, "not_found")
        if not account.owner and any(p.match(target) for p in _OWNER_ONLY):
            raise AccountError("Only the owner of this computer can do this.", 403, "owner_only")
        space = await spaces.get(account)
        headers = {"Authorization": f"Bearer {space.token}"}
        for key in ("content-type", "accept", "range"):
            if key in request.headers:
                headers[key] = request.headers[key]
        raw_path = request.scope.get("raw_path") or target.encode()
        url = httpx.URL(space.base).copy_with(
            raw_path=raw_path + (b"?" + request.scope["query_string"] if request.scope["query_string"] else b""))
        body = await request.body()
        if len(body) > MAX_BODY:
            raise AccountError("That is too large.", 413, "too_large")
        try:
            async with httpx.AsyncClient(timeout=PROXY_TIMEOUT, trust_env=False) as client:
                r = await client.request(request.method, url, content=body, headers=headers)
        except httpx.HTTPError:
            raise AccountError("Your workspace isn't answering. Try again in a moment.", 502,
                               "not_answering") from None
        content = r.content
        kind = r.headers.get("content-type", "")
        if target == "/" and kind.startswith("text/html"):
            content = content.replace(b'<script src="/static/auth.js"></script>',
                                      b'<script src="/static/auth.js"></script>\n'
                                      b'<script src="/static/account-shell.js"></script>', 1)
        kept = {k: r.headers[k] for k in ("content-disposition", "content-range", "accept-ranges")
                if k in r.headers}
        if kind:
            kept["content-type"] = kind
        return Response(content, status_code=r.status_code, headers=kept)

    return app


def _settings() -> dict[str, str]:
    """What this server needs from .env, read without loading the rest of it
    into the environment."""
    from dotenv import dotenv_values
    path = PROJECT_ROOT / ".env"
    values = dotenv_values(path) if path.is_file() else {}
    names = ("SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY", "ACCOUNTS_PUBLIC_URL",
             "DASHBOARD_LOGIN_EMAIL", "DASHBOARD_LOGIN_PASSWORD", *_APP_IDENTITY)
    return {n: (values.get(n) or os.environ.get(n) or "").strip() for n in names}


def serve(port: int = 5555) -> None:
    """Run the front door on this computer only. To put it on the internet,
    place an HTTPS proxy in front and set ACCOUNTS_PUBLIC_URL."""
    import uvicorn
    s = _settings()
    if not (s["DASHBOARD_LOGIN_EMAIL"] and s["DASHBOARD_LOGIN_PASSWORD"]):
        raise AccountError("Set DASHBOARD_LOGIN_EMAIL and DASHBOARD_LOGIN_PASSWORD in .env first: "
                           "that is how you, the owner, sign in.")
    if s["ACCOUNTS_PUBLIC_URL"] and not s["ACCOUNTS_PUBLIC_URL"].startswith("https://"):
        raise AccountError("ACCOUNTS_PUBLIC_URL must start with https://.")

    def owner() -> tuple[str, str]:
        now = _settings()
        return now["DASHBOARD_LOGIN_EMAIL"], now["DASHBOARD_LOGIN_PASSWORD"]

    app = build_gateway(
        supabase=Supabase(s["SUPABASE_URL"], s["SUPABASE_PUBLISHABLE_KEY"]), owner=owner,
        spaces=Spaces(PROJECT_ROOT, {k: s[k] for k in _APP_IDENTITY}), public_url=s["ACCOUNTS_PUBLIC_URL"],
        start_owner=True)
    print(f"\n  Orqad Reach is running. Sign in at http://127.0.0.1:{port}/\n")
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning",
                proxy_headers=False, server_header=False, date_header=False)
