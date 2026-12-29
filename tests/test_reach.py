"""Who may be emailed: confirmed, catch-all too, or everyone but known-bad."""
import shutil
from pathlib import Path

import pytest

from sellbird.config import (
    REACH, ConfigError, load_config, reach_of, refresh_reach, sendable_statuses,
    set_max_bounce_rate, set_reach,
)
from sellbird.gate import pre_send_check
from sellbird.state import StateManager
from tests.test_outbox_native import seed_prospect


@pytest.fixture
def yaml_file(tmp_path):
    path = tmp_path / "sellbird.yaml"
    shutil.copy(Path(__file__).parent.parent / "sellbird.yaml", path)
    return path


def test_each_choice_is_saved_and_a_running_config_picks_it_up(yaml_file):
    running = load_config(str(yaml_file))
    assert reach_of(running.channels.email) == "confirmed"
    wants = {"confirmed": {"verified"}, "catch_all": {"verified", "risky"},
             "everyone": {"verified", "risky", "guess"}}
    for who in ("everyone", "catch_all", "confirmed"):
        set_reach(who, yaml_file)
        assert refresh_reach(running) and not refresh_reach(running)
        assert sendable_statuses(running.channels.email) == wants[who]
    set_max_bounce_rate(0, yaml_file)
    assert refresh_reach(running) and running.channels.email.max_bounce_rate == 0
    with pytest.raises(ConfigError):
        set_reach("anyone", yaml_file)
    with pytest.raises(ConfigError):
        set_max_bounce_rate(5, yaml_file)


@pytest.mark.asyncio
async def test_everyone_means_uploads_and_target_trades_never_known_bad(tmp_path, yaml_file):
    state = StateManager(str(tmp_path / "s.db"))
    await state.init_db()
    people = [("upload", "guess", "import", ""), ("trade", "guess", "x", "HVAC"),
              ("old", "guess", "x", "Dental"), ("blank", "", "x", "HVAC"),
              ("bad", "invalid", "import", "HVAC"), ("risky", "risky", "x", "Dental"),
              ("good", "verified", "x", "Dental")]
    for name, status, source, industry in people:
        pid = await seed_prospect(state, email=f"{name}@{name}.example")
        async with state._connect() as db:
            await db.execute("UPDATE prospects SET email_status=?, source=?, industry=?, status='new'"
                             " WHERE id=?", (status, source, industry, pid))
            await db.commit()
    config = load_config(str(yaml_file))
    config.icp.industries = ["HVAC", "Plumbing"]
    wants = {"confirmed": {"good"}, "catch_all": {"good", "risky"},
             "everyone": {"good", "risky", "upload", "trade", "blank"}}
    for who, names in wants.items():
        config.channels.email.send_to_risky, config.channels.email.send_to_guess = REACH[who]
        state.set_reach(config)
        new = await state.get_prospects_by_status("new")
        assert {p.email.split("@")[0] for p in new if state.can_write_to(p)} == names
        assert await state.count_writable_prospects() == len(names)
        for p in new:
            ok = pre_send_check(p.email, "Quick question", "Hello there.", prospect=p,
                                allow_risky=config.channels.email.send_to_risky,
                                allow_guess=config.channels.email.send_to_guess).ok
            assert ok == ((p.email_status or "guess") in sendable_statuses(config.channels.email))


@pytest.mark.asyncio
async def test_the_page_saves_it_and_an_agent_pane_cannot(tmp_path, yaml_file, monkeypatch):
    from types import SimpleNamespace as NS

    from sellbird import dashboard
    monkeypatch.setattr(dashboard, "_resolve_config_file", lambda: yaml_file)
    monkeypatch.setattr(dashboard, "_state", lambda: StateManager(str(tmp_path / "d.db")))

    def req(principal, body):
        async def json():
            return body
        return NS(state=NS(principal=principal), json=json)
    refused = await dashboard.set_reach_route(req("pane", {"who": "everyone"}))
    assert refused.status_code == 403
    assert (await dashboard.get_reach())["who"] == "confirmed"
    done = await dashboard.set_reach_route(req("user", {"who": "everyone", "max_bounce_rate": 0.1}))
    assert done == {"success": True}
    now = await dashboard.get_reach()
    assert (now["who"], now["max_bounce_rate"]) == ("everyone", 0.1)
    assert set(now["people"]) == set(REACH)
