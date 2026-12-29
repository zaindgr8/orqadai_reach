"""Writing and sending an email yourself from the dashboard."""

import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import sellbird.compose as compose
import sellbird.config
import sellbird.dashboard as dash
from sellbird.config import SellbirdConfig
from sellbird.integrations.mail_provider import SendResult
from sellbird.models.conversation import Conversation, Message
from sellbird.state import MANUAL_SEND_KEY
from tests.test_outbox_review import _seed, client  # noqa: F401

TO = "team@brightline.example"


class FakeMailbox:
    name = "gmail"
    carries_headers = False

    def __init__(self):
        self.sent, self.result, self.raises = [], SendResult(ok=True, message_id="<m1@example.com>", thread_ref="t1"), None

    def is_configured(self):
        return True

    async def send_email(self, to_email, subject, body, thread_ref="", in_reply_to=""):
        self.sent.append({"to": to_email, "subject": subject, "body": body,
                          "thread_ref": thread_ref, "in_reply_to": in_reply_to})
        if self.raises:
            raise self.raises
        return self.result


@pytest.fixture
def mailbox(monkeypatch):
    box = FakeMailbox()
    config = SellbirdConfig(
        persona={"name": "Sam Example", "role": "Founder", "company": "Example Co", "email": "sam@example.com",
                 "linkedin": "", "tone": ""},
        product={"name": "Example", "description": "An example", "pricing": "",
                 "key_benefits": [], "objection_responses": {}},
        icp={"industries": [], "company_size": "1-10", "titles": [], "geography": []})
    config.channels.email.enabled = True
    config.channels.email.provider = "gmail"
    config.compliance.postal_address = "1 Example Street"
    box.config = config
    monkeypatch.setattr(sellbird.config, "load_config", lambda *a, **k: config)
    monkeypatch.setattr(sellbird.config, "load_env", lambda *a, **k: None)
    monkeypatch.setattr(compose, "get_mail_provider", lambda c, e: box)
    monkeypatch.setattr(compose, "live_do_not_contact", lambda c: ())
    return box


def _post(client, **kw):  # noqa: F811
    return client.post("/api/compose", json={"to": TO, "subject": "Hello", "body": "Hi there", **kw})


def test_an_email_to_someone_new_goes_out_and_is_kept(client, mailbox):  # noqa: F811
    res = _post(client, to=" New@Example.com ", footer=True)
    assert res.status_code == 200, res.text
    assert mailbox.sent[0]["to"] == "new@example.com"
    assert mailbox.sent[0]["body"].startswith("Hi there\n\n") and "1 Example Street" in mailbox.sent[0]["body"]
    row = client.get("/api/outbox").json()["sent"][0]
    assert (row["kind"], row["status"], row["message_id"]) == ("manual", "sent", "<m1@example.com>")
    person = asyncio.run(dash._state().get_prospect_by_email("new@example.com"))
    # Kept with the person, so a reply is recognised, and never cold-emailed.
    assert row["prospect_id"] == person.id and person.status == "contacted"
    waiting = client.get("/api/conversations?awaiting=true").json()
    assert waiting[0]["emails"][0]["kind"] == "manual"


def test_automatic_emails_to_that_person_stop(client, mailbox):  # noqa: F811
    state, item = asyncio.run(_seed(client.db_path, status="approved"))
    assert _post(client).status_code == 200
    row = asyncio.run(state.get_outbox_item(item))
    assert row["status"] == "cancelled"
    # Undoing the mark would let Orqad Reach write to them again.
    assert client.post(f"/api/prospects/{row['prospect_id']}/sent", json={"sent": False}).status_code == 409


def test_a_failed_send_leaves_everything_as_it_was(client, mailbox):  # noqa: F811
    state, item = asyncio.run(_seed(client.db_path, status="approved"))
    mailbox.result = SendResult(ok=False, error="signed out", signed_out=True)
    res = _post(client)
    assert res.status_code == 502 and "signed out" in res.json()["message"]
    row = asyncio.run(state.get_outbox_item(item))
    assert row["status"] == "approved"
    assert not asyncio.run(state.get_setting(MANUAL_SEND_KEY + row["prospect_id"]))
    assert _post(client, to="new@example.com").status_code == 502
    assert asyncio.run(state.get_prospect_by_email("new@example.com")) is None


def test_a_dropped_connection_counts_as_maybe_sent(client, mailbox):  # noqa: F811
    state, item = asyncio.run(_seed(client.db_path, status="approved"))
    mailbox.raises = TimeoutError("slow")
    assert "may have gone out" in _post(client).json()["message"]
    assert asyncio.run(state.get_outbox_item(item))["status"] == "cancelled"


def test_a_reply_stays_in_the_thread(client, mailbox):  # noqa: F811
    state, item = asyncio.run(_seed(client.db_path, status="sent"))

    async def setup():
        await state.update_outbox_item(item, sent_at="2026-01-01T00:00:00",
                                       message_id="<first@example.com>", thread_ref="thread-1")
        pid = (await state.get_outbox_item(item))["prospect_id"]
        await state.update_prospect_status(pid, "replied")
        return await state.add_conversation(Conversation(
            id="", prospect_id=pid, thread=[Message(sender="prospect", content="Tell me more")]))
    convo = asyncio.run(setup())
    # The recipient comes from the conversation, whatever else is passed.
    res = client.post("/api/compose", json={"conversation_id": convo, "body": "Gladly", "to": "x@example.com"})
    assert res.status_code == 200, res.text
    assert mailbox.sent == [{"to": TO, "subject": "Re: your client portal", "body": "Gladly",
                             "thread_ref": "thread-1", "in_reply_to": "<first@example.com>"}]
    thread = client.get("/api/conversations").json()[0]["thread"]
    assert (thread[-1]["sender"], thread[-1]["content"]) == ("you", "Gladly")


@pytest.mark.parametrize("change, says", [
    ({"to": "a@example.com, b@example.com"}, "one full email"), ({"subject": " "}, "subject"),
    ({"body": ""}, "message"), ({"body": "Hi {{first_name}}"}, "Fill in"),
])
def test_an_unfinished_email_is_not_sent(client, mailbox, change, says):  # noqa: F811
    res = _post(client, **change)
    assert res.status_code == 400 and says in res.json()["message"] and not mailbox.sent


def test_opt_outs_pause_the_limit_and_double_clicks_hold(client, mailbox):  # noqa: F811
    state, _ = asyncio.run(_seed(client.db_path))
    asyncio.run(state.set_setting("sending_paused", "paused"))
    assert "paused" in _post(client).json()["message"]
    assert "paused" in client.get("/api/compose").json()["problem"]
    asyncio.run(state.set_setting("sending_paused", ""))
    assert _post(client).status_code == 200
    assert "just sent" in _post(client).json()["message"]
    mailbox.config.channels.email.max_daily_sends = 1
    assert "limit" in _post(client, subject="Another").json()["message"]
    mailbox.config.channels.email.max_daily_sends = 50
    person = asyncio.run(state.get_prospect_by_email(TO))
    asyncio.run(state.update_prospect_status(person.id, "opted_out"))
    assert "opted out" in _post(client, subject="Another").json()["message"]
    assert len(mailbox.sent) == 1


def test_only_the_person_can_send():
    from sellbird import agent_policy
    assert not any(re.fullmatch(p, "/api/compose") for _, p in agent_policy.AGENT_ROUTES)


def test_the_window_escapes_and_says_what_stops_it():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    source = (Path(dash.__file__).parent / "web" / "app.js").read_text(encoding="utf-8")
    funcs = [re.search(rf"^function {n}\(.*?^}}\n", source, re.S | re.M).group(0)
             for n in ("escHtml", "inboxDialogHead", "composeHtml")]
    m = {"to": "a@example.com", "convo": "", "opts": {
        "from": [{"id": "", "address": "sam@example.com"}], "footer": "1 Example Street", "problem": "Paused <b>"}}
    html = subprocess.run([node, "-e", "const icon = () => '';\n" + "\n".join(funcs)
                           + f"\nprocess.stdout.write(composeHtml({json.dumps(m)}, {{body: '</textarea><img>'}}));"],
                          capture_output=True, text=True, check=True, timeout=30).stdout
    assert "<img>" not in html and "Paused &lt;b&gt;" in html and " disabled" in html
    assert "From sam@example.com" in html and "1 Example Street" in html
