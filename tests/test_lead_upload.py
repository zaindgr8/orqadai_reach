"""Uploading your own leads: what is read, what is added, what is left out."""

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

import sellbird.dashboard as dash
from sellbird import importer
from sellbird.state import StateManager

CSV = """First Name;Last Name;Email;Company;Website;Industry;City
Jane;Doe;jane@acme.example;Acme Air;https://www.acme.example/about;HVAC;Dallas
Sam;Roe;sam@gmail.com;Roe Plumbing;;Plumbing;Houston
;;;Beta Air;beta.example;HVAC;Austin
;;;Listing Only;https://www.facebook.com/listing;HVAC;Austin
"""


@pytest_asyncio.fixture
async def state(tmp_path):
    sm = StateManager(str(tmp_path / "t.db"))
    await sm.init_db()
    return sm


def test_semicolons_and_rows_with_only_a_website_are_read():
    companies = []
    people, problems = importer.read_rows(CSV, companies)
    assert [p["email"] for p in people] == ["jane@acme.example", "sam@gmail.com"]
    assert people[0]["industry"] == "HVAC" and people[0]["location"] == "Dallas"
    assert [c["domain"] for c in companies] == ["beta.example"] and problems == []


def test_a_file_without_an_email_column_needs_a_website_column():
    companies = []
    assert importer.read_rows("company,website\nAcme,acme.example\n", companies) == ([], [])
    assert companies[0]["domain"] == "acme.example"
    assert importer.read_rows("company\nAcme\n", [])[1]


@pytest.mark.asyncio
async def test_people_are_checked_and_tied_to_their_company(state):
    people, _ = importer.read_rows(CSV, [])
    done = []

    async def check(email):
        if email.startswith("sam"):
            raise OSError("mail server away")
        return "verified"

    counts = await importer.import_people(state, people, check=check, progress=done.append)
    assert (counts["added"], counts["verified"], counts["guess"]) == (2, 1, 1)
    assert done == [2]
    jane = await state.get_prospect_by_email("jane@acme.example")
    company = await state.get_company_by_domain("acme.example")
    assert jane.company_id == company.id and company.industry == "HVAC"
    sam = await state.get_prospect_by_email("sam@gmail.com")
    assert not sam.company_id and sam.email_status == "guess"
    assert await state.get_company_by_domain("gmail.com") is None


@pytest.mark.asyncio
async def test_uploaded_leads_are_worked_whatever_their_trade(state):
    companies = []
    people, _ = importer.read_rows(CSV.replace("HVAC", "Bakery"), companies)
    assert await importer.import_companies(state, companies) == 1
    assert await importer.import_companies(state, companies) == 0
    await importer.import_people(state, people[:1])
    wanted = await state.companies_needing_prospects(industries=["Plumbing"])
    assert [c["domain"] for c in wanted] == ["beta.example"]
    # A big unconfirmed list must not pause finding people for a day.
    assert await state.count_recent_unusable_prospects() == 0


@pytest.mark.asyncio
async def test_catch_all_addresses_are_not_drafted_for_when_they_are_never_sent(state):
    people, _ = importer.read_rows(CSV, [])

    async def check(email):
        return "risky"

    await importer.import_people(state, people, check=check)
    assert await state.count_writable_prospects() == 2
    state.write_to_risky = False
    assert await state.count_writable_prospects() == 0


def client(tmp_path, monkeypatch):
    monkeypatch.setattr(dash, "DB_PATH", tmp_path / "d.db")
    monkeypatch.setattr(dash, "_import_task", None)
    monkeypatch.setattr(dash, "_import_status", {"running": False})

    async def check(email, env=None):
        return "verified"

    import sellbird.integrations.email_finder as ef
    monkeypatch.setattr(ef, "verify_published_address", check)
    token = dash.token_store.get()
    return TestClient(dash.app, base_url="http://127.0.0.1:5555",
                      headers={"Authorization": f"Bearer {token}"})


def test_the_page_previews_then_adds(tmp_path, monkeypatch):
    with client(tmp_path, monkeypatch) as c:
        r = c.post("/api/people/import", json={"csv": CSV, "dry_run": True}).json()
        assert r["success"] and r["counts"]["added"] == 2 and r["new_companies"] == 1
        assert c.get("/api/people/import").json() == {"running": False}
        assert c.post("/api/people/import", json={"csv": CSV}).json()["success"]
        for _ in range(100):
            s = c.get("/api/people/import").json()
            if not s["running"]:
                break
            import time
            time.sleep(0.05)
        assert s["counts"]["verified"] == 2 and s["new_companies"] == 1
        again = c.post("/api/people/import", json={"csv": CSV, "dry_run": True}).json()
        assert again["counts"]["already_here"] == 2 and again["new_companies"] == 0


@pytest.mark.parametrize("text", ["", "PK\x03\x04", "company\nAcme\n"])
def test_a_file_that_cannot_be_used_says_so(tmp_path, monkeypatch, text):
    with client(tmp_path, monkeypatch) as c:
        r = c.post("/api/people/import", json={"csv": text})
        assert r.status_code == 400 and r.json()["message"]
