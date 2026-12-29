"""Opening a queued, sent or failed email in full from the Outbox lists."""

import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import sellbird.dashboard as dash
from sellbird.config import ComplianceConfig
from tests.test_outbox_review import _seed, client  # noqa: F401

FOOTER = "1 Example Street\nReply no to opt out"


def _dialog(item, footer=FOOTER):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    source = (Path(dash.__file__).parent / "web" / "app.js").read_text(encoding="utf-8")
    funcs = [re.search(rf"^function {n}\(.*?^}}\n", source, re.S | re.M).group(0)
             for n in ("escHtml", "jsq", "formatDate", "parseTs", "sendsWhen", "inboxDialogHead", "emailDialogHtml")]
    script = ("const icon = () => '';\n" + "\n".join(funcs)
              + f"\nprocess.stdout.write(emailDialogHtml({json.dumps(item)}, {json.dumps(footer)}));")
    return subprocess.run([node, "-e", script], capture_output=True, text=True,
                          check=True, timeout=30).stdout


def _item(**kw):
    return {"id": "1", "kind": "sequence", "step": 1, "status": "approved",
            "to_email": "sam@example.com", "subject": "night calls",
            "body": "Hi Sam,\n\nWhole email here.", "send_at": "2026-01-05T10:00:00", **kw}


def test_the_whole_email_is_shown_with_its_footer():
    html = _dialog(_item())
    assert "Whole email here." in html and "sam@example.com" in html and "night calls" in html
    assert "1 Example Street" in html and "Next in line" in html
    assert "Jan 5" in _dialog(_item(send_at="2999-01-05T10:00:00"))


def test_the_footer_is_not_doubled_and_replies_have_none():
    assert _dialog(_item(body="Hi\n\n" + FOOTER)).count("1 Example Street") == 1
    assert "1 Example Street" not in _dialog(_item(kind="reply"))


def test_email_text_is_escaped_and_a_failure_says_why():
    html = _dialog(_item(status="failed", body="<img src=x>", error="mailbox <gone>"))
    assert "<img" not in html and "&lt;img" in html and "mailbox &lt;gone&gt;" in html


def test_queued_email_carries_the_full_sign_off(client, monkeypatch):  # noqa: F811
    import sellbird.config
    config = SimpleNamespace(
        persona=SimpleNamespace(name="Sam Example", role="Founder", company="Example Co"),
        channels=SimpleNamespace(email=SimpleNamespace(
            enabled=True, signature=SimpleNamespace(sign_off="full"))),
        compliance=ComplianceConfig(postal_address="1 Example Street"))
    monkeypatch.setattr(sellbird.config, "load_config", lambda: config)
    asyncio.run(_seed(client.db_path, status="approved"))
    assert "Sam Example" in client.get("/api/outbox").json()["approved"][0]["body"]


@pytest.mark.parametrize("text, shown", [
    ("Yes please.\n\nOn Mon, Jan 5, 2026 at 9:00 AM Sam <sam@example.com> wrote:\n> Hi", "Yes please."),
    ("Got it.\n   On\n   Wed, 16 Dec at 5:11 PM\n  , Sam <sam@example.com> wrote:\nhi", "Got it."),
    ("Not now\n> old line", "Not now"),
    ("Call me\n-----Original Message-----\nFrom: Sam", "Call me"),
    ("> only a quote", "> only a quote"),
    ("On Monday I can talk.\nThanks", "On Monday I can talk.\nThanks"),
    ("[Logo]<https://example.com>\nOpen our chat<http://example.com/?c> now.\n[https://example.com/a.png]", "Open our chat now."),
    ("p { margin: 0; }\n .a { color: red }\n Hi Sam", "Hi Sam"),
    ("Sure.\nBest regards,\nKim\nOwner\n\n1 Example Street", "Sure.\nBest regards,\nKim\nOwner"),
    ("Dear Sam,  We got it. Thanks!  We will reply.", "Dear Sam,\nWe got it. Thanks! We will reply."),
])
def test_a_reply_reads_like_a_message_not_like_code(text, shown):
    source = (Path(dash.__file__).parent / "web" / "app.js").read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    consts = "".join(re.findall(r"^const REPLY_.*\n", source, re.M))
    func = re.search(r"^function readableReply\(.*?^}\n", source, re.S | re.M).group(0)
    out = subprocess.run([node, "-e", f"{consts}{func}process.stdout.write(JSON.stringify(readableReply({json.dumps(text)})))"],
                         capture_output=True, text=True, check=True, timeout=30).stdout
    result = json.loads(out)
    assert result["text"] == shown
    assert bool(result["original"]) == (shown != text)


def test_cancelling_an_approved_email_stops_its_follow_ups_only(client):  # noqa: F811
    async def seed():
        state, first = await _seed(client.db_path, status="approved")
        item = (await state.get_outbox(status="approved"))[0]
        same = dict(prospect_id=item["prospect_id"], to_email=item["to_email"], body="Hi",
                    send_at="2026-01-09T00:00:00")
        await state.add_outbox_item(**same, subject="f2", step=2, status="approved", campaign_id=item["campaign_id"])
        await state.add_outbox_item(**same, subject="f3", step=3, status="pending_review", campaign_id=item["campaign_id"])
        await state.add_outbox_item(**same, subject="other", step=2, status="approved", campaign_id="other")
        return first
    first = asyncio.run(seed())
    assert client.post(f"/api/outbox/{first}/cancel").json() == {"success": True, "cancelled": 3}
    data = client.get("/api/outbox").json()
    assert [r["subject"] for r in data["approved"]] == ["other"] and not data["pending"]
    assert {r["error"] for r in data["failed"]} == {"you cancelled it"}
    assert not client.post(f"/api/outbox/{first}/cancel").json()["success"]


@pytest.mark.parametrize("status", ["sent", "sending", "pending_review"])
def test_only_an_approved_email_can_be_cancelled(client, status):  # noqa: F811
    _, item_id = asyncio.run(_seed(client.db_path, status=status))
    assert not client.post(f"/api/outbox/{item_id}/cancel").json()["success"]


def test_the_open_email_offers_cancel_only_while_it_can_be_stopped():
    assert "Cancel this email" in _dialog(_item())
    assert "Cancel this email" not in _dialog(_item(status="sent", sent_at="2026-01-05T10:00:00"))
