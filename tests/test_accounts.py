"""Several people on one install: who gets in, and that nobody sees another."""

import asyncio
import json
import sqlite3
import uuid
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from sellbird import accounts as A
from sellbird.state import StateManager

OWNER = ("owner@example.com", "owner-pass-1")
PASSWORD = "member-pass-1"
JSON = {"Content-Type": "application/json"}


class FakeSupabase:
    """Supabase Auth's answers, with no network."""

    def __init__(self, confirm=True):
        self.confirm, self.people, self.calls = confirm, {}, []

    def add(self, email, confirmed=True):
        self.people[email] = {"id": str(uuid.uuid4()), "email": email,
                              "email_confirmed_at": "2026-01-01T00:00:00Z" if confirmed else None}
        return self.people[email]["id"]

    def __call__(self, request):
        path = request.url.path.removeprefix("/auth/v1/")
        self.calls.append(path)
        assert request.headers["apikey"] == "sb_publishable_test"
        if path == "settings":
            return httpx.Response(200, json={"mailer_autoconfirm": not self.confirm})
        body = json.loads(request.content or b"{}")
        if path == "signup":
            self.add(body["email"], confirmed=False)
            return httpx.Response(200, json={})
        if path == "token":
            person = self.people.get(body["email"])
            if not person or body["password"] != PASSWORD:
                return httpx.Response(400, json={"error_code": "invalid_credentials"})
            if self.confirm and not person["email_confirmed_at"]:
                return httpx.Response(400, json={"error_code": "email_not_confirmed"})
            return httpx.Response(200, json={"access_token": "x", "user": person})
        return httpx.Response(200, json={})


@pytest.fixture
def auth():
    return FakeSupabase()


@pytest.fixture
def gate(tmp_path, auth):
    app = A.build_gateway(
        root=tmp_path, owner=lambda: OWNER,
        supabase=A.Supabase("https://project.example.com", "sb_publishable_test",
                            httpx.MockTransport(auth)))
    with TestClient(app, base_url="http://127.0.0.1:5556", follow_redirects=False) as client:
        client.app_ = app
        yield client


def browser(gate):
    return TestClient(gate.app_, base_url="http://127.0.0.1:5556", follow_redirects=False)


def sign_in(client, email, password=PASSWORD):
    return client.post("/account/sign-in", json={"email": email, "password": password})


def test_nothing_without_signing_in(gate):
    assert gate.get("/").headers["location"] == "/account"
    for path in ("/api/today", "/api/settings/env", "/account/api/users", "/account/me"):
        assert gate.get(path).status_code == 401
    assert gate.post("/account/api/users", json={"email": "a@example.com"}).status_code == 401


def test_a_stranger_waits_until_the_owner_approves(gate, auth):
    user_id = auth.add("new@example.com")
    member = browser(gate)
    assert sign_in(member, "new@example.com").json()["error"] == "pending"
    assert member.get("/api/today").status_code == 401
    assert sign_in(gate, *OWNER).status_code == 200
    assert gate.get("/account/me").json()["waiting"] == 1
    assert gate.post(f"/account/api/users/{user_id}/approve", json={}).status_code == 200
    assert sign_in(member, "new@example.com").status_code == 200


def test_an_added_address_gets_straight_in_only_when_supabase_proves_it(gate, auth):
    sign_in(gate, *OWNER)
    gate.post("/account/api/users", json={"email": "Ann@Example.com"})
    auth.add("ann@example.com")
    assert sign_in(browser(gate), "ann@example.com").status_code == 200

    auth.confirm = False      # anyone could claim the address now
    gate.post("/account/api/users", json={"email": "bob@example.com"})
    auth.add("bob@example.com")
    assert sign_in(browser(gate), "bob@example.com").json()["error"] == "pending"


def test_the_owners_address_never_goes_to_supabase(gate, auth):
    auth.add(OWNER[0])
    assert sign_in(gate, OWNER[0], PASSWORD).status_code == 401
    assert gate.post("/account/sign-up", json={"email": OWNER[0], "password": PASSWORD}).status_code == 409
    assert auth.calls == []


def test_a_remade_login_does_not_inherit_the_old_workspace(gate, auth):
    sign_in(gate, *OWNER)
    gate.post("/account/api/users", json={"email": "ann@example.com"})
    auth.add("ann@example.com")
    assert sign_in(browser(gate), "ann@example.com").status_code == 200
    auth.add("ann@example.com")       # same address, new Supabase user
    assert sign_in(browser(gate), "ann@example.com").status_code == 409


def test_the_owner_creates_a_user_with_a_password(gate, auth, tmp_path):
    sign_in(gate, *OWNER)
    make = lambda email, pw: gate.post("/account/api/users", json={"email": email, "password": pw})  # noqa: E731
    assert make("cat@example.com", "short").status_code == 400
    assert make(OWNER[0], "first-pass-1").status_code == 400
    assert make("Cat@Example.com", "first-pass-1").json()["status"] == "created"
    assert make("cat@example.com", "other-pass-1").status_code == 409
    assert b"first-pass-1" not in (tmp_path / "data" / "accounts.db").read_bytes()

    cat = browser(gate)
    assert sign_in(cat, "cat@example.com", "first-pass-1").status_code == 200
    assert cat.get("/account/me").json() == {"email": "cat@example.com", "owner": False, "waiting": 0}
    assert cat.post("/account/api/users", json={"email": "d@example.com", "password": PASSWORD}).status_code == 403

    # A Supabase login made with the same address opens nothing here.
    auth.add("cat@example.com")
    assert sign_in(browser(gate), "cat@example.com", PASSWORD).status_code == 401
    assert gate.post("/account/sign-up", json={"email": "cat@example.com", "password": PASSWORD}).status_code == 409
    assert auth.calls == []

    # A new password ends the old one and every open session.
    user_id = gate.get("/account/api/users").json()["users"][0]["id"]
    assert cat.post(f"/account/api/users/{user_id}/password", json={"password": "stolen-pass"}).status_code == 403
    assert gate.post(f"/account/api/users/{user_id}/password", json={"password": "second-pass-1"}).status_code == 200
    assert cat.get("/account/me").status_code == 401
    assert sign_in(cat, "cat@example.com", "first-pass-1").status_code == 401
    assert sign_in(cat, "cat@example.com", "second-pass-1").status_code == 200

    gate.post(f"/account/api/users/{user_id}/block", json={})
    assert sign_in(cat, "cat@example.com", "second-pass-1").json()["error"] == "blocked"


def test_other_sites_and_other_hosts_are_refused(gate):
    sign_in(gate, *OWNER)
    body = {"email": "x@example.com"}
    assert gate.post("/account/api/users", json=body, headers={"Origin": "https://evil.example"}).status_code == 403
    assert gate.post("/account/api/users", json=body, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert gate.post("/account/api/users", content=json.dumps(body),
                     headers={"Content-Type": "text/plain"}).status_code == 415
    assert gate.get("/account", headers={"Host": "rebind.example"}).status_code == 400


def test_guessing_is_slowed_and_the_cookie_is_locked_down(gate, tmp_path):
    r = sign_in(gate, *OWNER)
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert gate.cookies[A.COOKIE].encode() not in (tmp_path / "data" / "accounts.db").read_bytes()
    codes = [sign_in(browser(gate), "who@example.com", "wrong").status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]


def test_a_secret_key_is_never_accepted():
    assert not A.Supabase("https://project.example.com", "sb_secret_x").ready
    assert not A.Supabase("http://project.example.com", "sb_publishable_x").ready


def test_a_members_process_gets_none_of_the_owners_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("SMTP_PASSWORD", "owner-secret")
    monkeypatch.setenv("DASHBOARD_LOGIN_PASSWORD", "owner-secret")
    spaces = A.Spaces(tmp_path, {"GMAIL_CLIENT_ID": "app", "REOON_API_KEY": "owner-secret"})
    member = A.Account(str(uuid.uuid4()), "ann@example.com", "active")
    home = spaces.prepare(member)
    env = spaces.environment(member, home)
    assert "owner-secret" not in env.values()
    assert env["GMAIL_CLIENT_ID"] == "app" and env["SELLBIRD_HOME"] == str(home)
    assert "Nothing here yet" in (home / "skills" / "product_knowledge.md").read_text()
    assert home.stat().st_mode & 0o077 == 0
    with pytest.raises(A.AccountError):
        spaces.home(A.Account("../../etc", "x@example.com", "active"))


def test_load_env_reads_only_this_homes_file(tmp_path, monkeypatch):
    from sellbird import config
    seen = []
    monkeypatch.setattr(config, "load_dotenv", lambda *a, **k: seen.append(a))
    config.load_env()
    assert seen == [(config.PROJECT_ROOT / ".env",)]


def test_two_people_have_separate_databases_and_settings(gate, auth, tmp_path):
    """The real thing: two dashboards running, one person's lead and key added."""
    sign_in(gate, *OWNER)
    people = {}
    for name in ("ann", "bob"):
        email = f"{name}@example.com"
        gate.post("/account/api/users", json={"email": email})
        people[name] = (auth.add(email), browser(gate))
        assert sign_in(people[name][1], email).status_code == 200
    ann, bob = people["ann"][1], people["bob"][1]
    assert ann.get("/").status_code == 200 and "account-shell.js" in ann.get("/").text
    r = ann.post("/api/settings/env", json={"HUNTER_API_KEY": "ann-key"})
    assert r.json()["success"], r.text
    assert ann.get("/api/prospects").status_code == 200
    db = tmp_path / "data" / "accounts" / people["ann"][0] / "data" / "sellbird.db"
    asyncio.run(StateManager(str(db)).init_db())
    with sqlite3.connect(db) as c:
        c.execute("INSERT INTO prospects (id, email, first_name) VALUES ('p1', 'lead@example.com', 'Lead')")
    assert "lead@example.com" in ann.get("/api/prospects").text
    for other in (bob, gate):
        r = other.get("/api/prospects")
        assert r.status_code == 200 and "lead@example.com" not in r.text
    key = lambda c: c.get("/api/settings").json()["hunter_api_key_set"]  # noqa: E731
    assert key(ann) is True and key(bob) is False

    # Members can't reach the owner's page or computer, nor the token sign-ins.
    assert bob.get("/account/api/users").status_code == 403
    assert bob.post("/api/agents/connect", json={}).status_code == 403
    assert bob.post("/api/login", json={}).status_code == 404

    # Blocking signs them out at once and keeps their data.
    assert gate.post(f"/account/api/users/{people['ann'][0]}/block", json={}).json() == {"success": True}
    assert ann.get("/api/prospects").status_code == 401
    assert sign_in(ann, "ann@example.com").json()["error"] == "blocked"
    assert db.exists()


def test_a_new_database_survives_many_first_requests_at_once(tmp_path):
    async def go():
        states = [StateManager(str(tmp_path / "new.db")) for _ in range(12)]
        await asyncio.gather(*(s.init_db() for s in states))
        return await states[0].get_state_summary()
    assert asyncio.run(go())["draft_campaigns"] == 0


def test_choosing_an_email_provider_changes_only_that_line(tmp_path):
    from sellbird.config import ConfigError, load_config, set_email_provider
    f = tmp_path / "sellbird.yaml"
    f.write_text((Path(__file__).parent.parent / "sellbird.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    before = f.read_text(encoding="utf-8").splitlines()
    set_email_provider("smtp", f)
    after = f.read_text(encoding="utf-8").splitlines()
    assert sum(a != b for a, b in zip(before, after, strict=True)) == 1
    assert load_config(str(f)).channels.email.provider == "smtp"
    with pytest.raises(ConfigError):
        set_email_provider("pigeon", f)


def test_today_says_why_nothing_is_sending(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    from sellbird import dashboard, main
    state = StateManager(str(tmp_path / "t.db"))
    asyncio.run(state.init_db())
    with sqlite3.connect(state.db_path) as c:
        for i, status in enumerate(("verified", "guess", "risky")):
            c.execute("INSERT INTO prospects (id, email, email_status, source, status) VALUES (?,?,?,'import','new')",
                      (f"p{i}", f"p{i}@example.com", status))

    async def query(sql, params=()):
        with sqlite3.connect(state.db_path) as c:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute(sql, params)]
    monkeypatch.setattr(dashboard, "query_db", query)
    config = NS(brain=NS(provider="claude", model=""), channels=NS(email=NS(
        provider="gmail", send_to_risky=False, require_approval=True, max_daily_sends=50)))

    def now(pid, quiet, paused=False):
        monkeypatch.setattr(dashboard, "_check_sellbird_pid", lambda: pid)
        monkeypatch.setattr(main, "in_quiet_hours", lambda c: quiet)
        monkeypatch.setattr(main, "seconds_until_quiet_hours_end", lambda c: 600)
        return asyncio.run(dashboard._whats_happening(state, config, 0, 0, paused))
    r = now(1, True)
    assert (r["state"], r["ready"], r["unconfirmed"]) == ("resting", 1, 2) and r["resumes_at"]
    assert [now(None, True)["state"], now(1, False, True)["state"], now(1, False)["state"]] == [
        "stopped", "paused", "working"]
