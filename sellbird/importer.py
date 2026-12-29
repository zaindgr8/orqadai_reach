"""Bring your own list in: Upload leads on People, or ``sellbird import people.csv``.

A CSV with a header row. ``email`` or ``website`` is required;
``first_name``, ``last_name`` (or one ``name`` column), ``title``,
``company``, ``phone``, ``linkedin_url``, ``industry`` and ``location`` are
used when present, under the usual spellings. A row with a website and no
email becomes a company, and the Scout looks for a person there. A list with
no header works too: one address per line, or "Name <address>". Each
address is checked the same way a found one is, so an imported person is
labelled verified, risky, invalid or guess, and a guess is never sent to.

What an import never does: email anyone (people land in People with the
source "import" and wait for a campaign), import someone who opted out or
bounced (the never-email list wins), or record consent to calls or texts. A
column saying someone agreed to texts is ignored: a yes is recorded one
person at a time, with how they agreed (sellbird.consent).
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
from urllib.parse import urlsplit

from sellbird.models.company import Company
from sellbird.models.prospect import Prospect

MAX_ROWS = 20_000
# Addresses checked at once: quick, without flooding any one mail server.
CHECKS_AT_ONCE = 8
_DOMAIN_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}$")
# Pages on these belong to the site, not to the business listed on them.
_NOT_THEIR_SITE = ("facebook.com", "instagram.com", "linkedin.com", "yelp.com", "google.com",
                   "goo.gl", "linktr.ee", "x.com", "twitter.com", "youtube.com", "tiktok.com",
                   "yellowpages.com", "bbb.org", "angi.com", "thumbtack.com")
_EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,63}$", re.I)

# Header spellings, lower-cased with spaces, dashes and underscores removed.
_COLUMNS = {
    "email": ("email", "emailaddress", "workemail", "mail", "businessemail",
              "companyemail", "email1"),
    "first_name": ("firstname", "first", "givenname"),
    "last_name": ("lastname", "last", "surname", "familyname"),
    "name": ("name", "fullname", "contact", "contactname"),
    "title": ("title", "jobtitle", "role", "position"),
    "company": ("company", "companyname", "organization", "organisation", "account", "business",
                "businessname"),
    "phone": ("phone", "phonenumber", "mobile", "cell", "telephone"),
    "linkedin_url": ("linkedin", "linkedinurl", "linkedinprofile", "personlinkedinurl"),
    "website": ("website", "companywebsite", "domain", "companydomain", "site", "websiteurl",
                "url", "web"),
    "industry": ("industry", "category", "niche", "businesstype"),
    "location": ("location", "city", "address", "fulladdress", "companycity"),
}


def _key(header: str) -> str:
    return re.sub(r"[\s_\-]+", "", str(header or "").strip().lower())


def _clean(value, limit: int = 200) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


# "Jane Doe <jane@acme.example>" or a bare address, as pasted from a mail client.
_LIST_LINE = re.compile(r"^\s*(?:\"?([^\"<>,;]*?)\"?\s*<)?([^@\s,;<>]+@[^\s,;<>]+?)>?\s*$")


def _is_plain_list(text: str) -> bool:
    """A pasted list with no header row: its first line is an address."""
    first = next((line for line in text.splitlines() if line.strip()), "")
    return bool(_LIST_LINE.match(first)) or ("@" in first and "," not in first)


def _plain_list_as_csv(text: str) -> str:
    """One person per line (an address, or a name and an address in angle
    brackets; commas, semicolons and spaces between addresses work too), as
    a CSV with a name and an email column."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["name", "email"])
    for line in text.splitlines():
        match = _LIST_LINE.match(line)
        if match:
            writer.writerow([(match.group(1) or "").strip(), match.group(2)])
            continue
        for part in re.split(r"[\s,;]+", line):
            if part.strip():
                writer.writerow(["", part.strip("<>\"'")])
    return out.getvalue()


def site_domain(website: str) -> str:
    """acme.example from any way of writing the site, or "" when it isn't
    the business's own."""
    value = (website or "").strip().lower()
    if not value:
        return ""
    try:
        host = urlsplit(value if "://" in value else "//" + value).hostname or ""
    except ValueError:
        return ""
    host = host.removeprefix("www.").rstrip(".")
    if not _DOMAIN_RE.match(host) or any(
            host == d or host.endswith("." + d) for d in _NOT_THEIR_SITE):
        return ""
    return host


def _separator(text: str) -> str:
    """Excel in many countries saves "CSV" with semicolons; a paste has tabs."""
    header = text.split("\n", 1)[0]
    return max(",;\t", key=header.count)


def read_rows(text: str, companies: list[dict] | None = None) -> tuple[list[dict], list[str]]:
    """(people, problems). Each person is a dict of the fields above; a
    problem is one plain sentence about a row that was left out. A repeated
    address is kept once. Rows with a website and no email are added to
    ``companies`` when a list is given."""
    text = text.lstrip("﻿")
    if _is_plain_list(text):
        text = _plain_list_as_csv(text)
    reader = csv.DictReader(io.StringIO(text), delimiter=_separator(text))
    if not reader.fieldnames:
        return [], ["The file is empty."]
    column = {}
    for header in reader.fieldnames:
        for field, spellings in _COLUMNS.items():
            if _key(header) in spellings and field not in column:
                column[field] = header
    if "email" not in column and (companies is None or "website" not in column):
        return [], ["No email column. The first row must name the columns, and one must be 'email'."]
    people, problems, seen, seen_sites = [], [], set(), set()
    for number, row in enumerate(reader, start=2):
        if len(people) + len(companies or []) >= MAX_ROWS:
            problems.append(f"Stopped at {MAX_ROWS} people. Split the file and import the rest.")
            break
        get = lambda field: _clean(row.get(column[field])) if field in column else ""  # noqa: E731
        email = get("email").lower()
        place = {"company": get("company"), "website": get("website"),
                 "industry": get("industry"), "location": get("location")}
        if not email:
            site = site_domain(place["website"])
            if companies is not None and site and site not in seen_sites:
                seen_sites.add(site)
                companies.append({**place, "domain": site, "phone": get("phone")[:40]})
            continue
        if not _EMAIL_RE.match(email):
            problems.append(f"Row {number}: not an email address.")
            continue
        if email in seen:
            continue
        seen.add(email)
        first, last = get("first_name"), get("last_name")
        if not first and not last and get("name"):
            first, _, last = get("name").partition(" ")
        people.append({"email": email, "first_name": first, "last_name": last.strip(),
                       "title": get("title"), **place,
                       "phone": get("phone")[:40], "linkedin_url": get("linkedin_url")})
    return people, problems


async def _company_id(state, person: dict) -> str:
    """The person's company, added when new, so its site is read and a reply
    from one colleague stops email to the others. "" when nothing says which."""
    from sellbird.state import FREE_MAIL_DOMAINS
    domain = site_domain(person.get("website", ""))
    if not domain:
        mail = person["email"].rpartition("@")[2]
        domain = "" if mail in FREE_MAIL_DOMAINS else mail
    if not domain:
        return ""
    return await state.add_company(Company(
        name=person.get("company") or domain, domain=domain, website=f"https://{domain}",
        industry=person.get("industry", ""), location=person.get("location", ""),
        source="import"))


async def import_companies(state, companies: list[dict], *, dry_run: bool = False) -> int:
    """Add businesses that came without an email address. The Scout looks for
    a person at each. Returns how many are new."""
    added = 0
    for c in companies:
        if await state.get_company_by_domain(c["domain"]) is not None:
            continue
        added += 1
        if not dry_run:
            await state.add_company(Company(
                name=c["company"] or c["domain"], domain=c["domain"],
                website=f"https://{c['domain']}", industry=c["industry"],
                location=c["location"], phone=c["phone"], source="import"))
    return added


async def import_people(state, people: list[dict], *, check=None, dry_run: bool = False,
                        progress=None, who: str = "cli") -> dict:
    """Add these people. ``check`` is an async function that grades one
    address (verified, risky, invalid or guess); without it every address is
    a guess, which is never sent to. ``progress`` is called with how many are
    done. Returns the counts."""
    counts = {"added": 0, "already_here": 0, "never_email": 0, "invalid": 0,
              "verified": 0, "risky": 0, "guess": 0}
    blocked = await state.suppressed_among([p["email"] for p in people])

    async def grade(person: dict) -> str:
        if person["email"] in blocked:
            return "never_email"
        if await state.get_prospect_by_email(person["email"]) is not None:
            return "already_here"
        if check is None or dry_run:
            return "guess"
        try:
            return await check(person["email"]) or "guess"
        except Exception:
            return "guess"   # couldn't ask: unconfirmed, so never sent to

    for start in range(0, len(people), CHECKS_AT_ONCE):
        batch = people[start:start + CHECKS_AT_ONCE]
        for person, status in zip(batch, await asyncio.gather(*map(grade, batch))):
            if status in ("never_email", "already_here", "invalid"):
                counts[status] += 1
                continue
            counts["added"] += 1
            if dry_run:
                continue
            prospect = Prospect(
                company_id=await _company_id(state, person),
                first_name=person["first_name"], last_name=person["last_name"],
                email=person["email"], email_status=status, email_verified=status == "verified",
                phone=person["phone"], linkedin_url=person["linkedin_url"], title=person["title"],
                company=person["company"], industry=person.get("industry", ""), source="import")
            prospect_id = await state.add_prospect(prospect)
            await state.set_lead_source(prospect_id, "import")
            counts[status if status in ("verified", "risky") else "guess"] += 1
        if progress is not None:
            progress(min(start + CHECKS_AT_ONCE, len(people)))
    if not dry_run and counts["added"]:
        await state.log_action("people_imported", who, {k: v for k, v in counts.items() if v})
    return counts
