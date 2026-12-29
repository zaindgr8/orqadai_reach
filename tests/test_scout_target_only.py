"""Scout only keeps businesses in the trades and places being targeted.

A search engine once ignored the city and answered with dictionaries and PDF
tools; every one was saved under the first target industry and emailed.
"""

from types import SimpleNamespace

import pytest

from sellbird.agents.scout import Scout
from sellbird.models.company import Company
from sellbird.state import StateManager


def make_scout(state=None, industries=("HVAC", "Plumbing"), geography=("Dallas, TX", "Houston, TX")):
    icp = SimpleNamespace(titles=["Owner"], industries=list(industries), geography=list(geography),
                          geo_coordinates={g: "1,2,30" for g in geography}, company_size="")
    scout = Scout(brain=None, state=state, config=SimpleNamespace(icp=icp), env=SimpleNamespace())
    scout._seen_domains = set()
    return scout


@pytest.mark.parametrize("html,fits", [
    ("<h1>Air conditioning repair in Plano, TX</h1>", True),
    ("<h1>HVAC service across greater Dallas</h1>", True),
    ("<h1>Air conditioning in Dubai</h1>", False),
    ("<h1>Merge PDF files online</h1> Offices in Dallas", False),
    ("<script>var a='hvac Dallas'</script><h1>Typing test</h1>", False),
    ("", False),
])
def test_homepage_must_show_the_trade_and_the_place(html, fits):
    assert make_scout()._homepage_fits(html, "HVAC") is fits


def test_queries_come_from_the_icp_and_carry_their_own_industry():
    for query, industry in make_scout()._build_company_search_queries():
        assert industry in query and ("Dallas, TX" in query or "Houston, TX" in query)
    assert make_scout(industries=())._build_company_search_queries() == []


@pytest.mark.asyncio
async def test_backfill_ignores_companies_from_an_earlier_target(tmp_path):
    state = StateManager(str(tmp_path / "t.db"))
    await state.init_db()
    await state.add_company(Company(name="Old", domain="old.example", industry="Dental"))
    await state.add_company(Company(name="New", domain="new.example", industry="HVAC"))
    got = await state.companies_needing_prospects(industries=["hvac", "Plumbing"])
    assert [c["domain"] for c in got] == ["new.example"]
    assert len(await state.companies_needing_prospects()) == 2


@pytest.mark.asyncio
async def test_each_trade_and_city_is_asked_once_a_day(monkeypatch):
    from sellbird.collectors import discover
    asked = []

    async def fetch(self, client, env, query):
        asked.append((query.term, query.location))
        return []

    monkeypatch.setattr(discover.OpenStreetMap, "fetch", fetch)

    class State:
        settings = {}

        async def get_setting(self, key, default=None):
            return self.settings.get(key, default)

        async def set_setting(self, key, value):
            self.settings[key] = value

    scout = make_scout(State())
    for _ in range(6):
        await scout._find_companies_via_osm()
    assert sorted(asked) == [("HVAC", "Dallas, TX"), ("HVAC", "Houston, TX"),
                             ("Plumbing", "Dallas, TX"), ("Plumbing", "Houston, TX")]


@pytest.mark.asyncio
async def test_a_guess_is_checked_again_the_next_day(tmp_path, monkeypatch):
    import sqlite3

    from sellbird.agents import scout as module
    from sellbird.models.prospect import Prospect
    path = str(tmp_path / "t.db")
    state = StateManager(path)
    await state.init_db()
    for name, score, industry in (("ana", 80, "HVAC"), ("bo", 40, "HVAC"), ("cy", 90, "Dental")):
        await state.add_prospect(Prospect(first_name=name, last_name="Q", company=name, industry=industry,
                                          email=f"{name}@shop.example", email_status="guess", score=score))
    asked = []

    async def verify(email, env=None):
        asked.append(email)
        return "verified"

    monkeypatch.setattr(module, "verify_published_address", verify)
    scout = make_scout(state)
    scout.config.channels = SimpleNamespace(email=SimpleNamespace(min_write_score=60))
    assert await scout._recheck_guesses() == 0 and asked == []  # found today
    with sqlite3.connect(path) as db:
        db.execute("UPDATE prospects SET updated_at = datetime('now', '-1 day')")
    assert await scout._recheck_guesses() == 1
    assert asked == ["ana@shop.example"]
