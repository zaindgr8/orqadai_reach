"""An email the user writes and sends from the dashboard.

It leaves at once from a connected mailbox: nobody has to approve what they
wrote themselves, so the writing rules, quiet hours and the warmup ramp don't
apply. What protects the recipient and the mailbox does: the never-email list,
opt-outs, Pause all sending and the daily limit.
"""

import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sellbird import extensions
from sellbird.config import compliance_footer_lines, live_do_not_contact
from sellbird.gate import EMAIL_RE, MERGE_TAG_RE, do_not_contact_match
from sellbird.integrations.mail_provider import get_mail_provider
from sellbird.integrations.signature import signature_problem
from sellbird.mailboxes import MAIN, Inboxes, load_inboxes
from sellbird.models.conversation import Message
from sellbird.models.prospect import Prospect
from sellbird.send_hooks import SendCheck, SendHookError, extra_headers, first_verdict
from sellbird.state import HAND_SENT_REASON, MANUAL_SEND_KEY, MAYBE_SENT_PREFIX

MAX_SUBJECT = 200
MAX_BODY = 20_000
# The same email to the same person this soon is a second click.
SAME_EMAIL_WITHIN = timedelta(minutes=10)
NO_MAILBOX = "No mailbox is connected. Connect one under Set up, Inboxes."
_one_at_a_time = asyncio.Lock()


@dataclass
class Outcome:
    ok: bool
    message: str
    code: int = 200
    extra: dict = field(default_factory=dict)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _refused(message: str, code: int = 409) -> Outcome:
    return Outcome(False, message, code)


async def mailboxes(state, config, env) -> Inboxes:
    return await load_inboxes(state, config, env, get_mail_provider(config, env))


async def options(state, config, env) -> dict:
    """What the compose window needs: the addresses to send from, and the
    lines a first email to someone should carry."""
    boxes = (await mailboxes(state, config, env)).sendable() if config.channels.email.enabled else []
    paused = bool(await state.get_setting("sending_paused"))
    return {
        "from": [{"id": b.id, "address": b.address}
                 for b in sorted(boxes, key=lambda b: (not b.main, b.address))],
        "footer": "\n".join(compliance_footer_lines(config)),
        "problem": "Sending is paused. Resume it on Outbound first." if paused
                   else "" if boxes else NO_MAILBOX,
    }


async def _thread(state, prospect_id: str) -> dict:
    """The newest email with this person that a reply can be threaded onto."""
    async with state._connect() as db:
        async with db.execute(
            "SELECT status, subject, message_id, thread_ref, in_reply_to, COALESCE(mailbox_id, '') "
            "FROM outbox WHERE prospect_id = ? AND (status = 'sent' OR COALESCE(in_reply_to, '') != '') "
            "ORDER BY COALESCE(sent_at, created_at) DESC LIMIT 1", (prospect_id,)) as cursor:
            row = await cursor.fetchone()
    if row is None:
        return {}
    status, subject, message_id, thread_ref, in_reply_to, mailbox_id = row
    parent = (message_id if status == "sent" else in_reply_to) or ""
    return {"subject": subject or "", "thread_ref": thread_ref or "",
            # Some providers only gave back their own id: not one to thread on.
            "in_reply_to": parent if "@" in parent else "", "mailbox_id": mailbox_id}


async def _already_sent(state, to_email: str, subject: str, body: str) -> bool:
    async with state._connect() as db:
        async with db.execute(
            "SELECT 1 FROM outbox WHERE to_email = ? AND subject = ? AND body = ? "
            "AND status IN ('sending', 'sent') AND datetime(created_at) > datetime(?) LIMIT 1",
            (to_email, subject, body, (_now() - SAME_EMAIL_WITHIN).isoformat())) as cursor:
            return await cursor.fetchone() is not None


async def _sending_now(state, prospect_id: str) -> bool:
    async with state._connect() as db:
        async with db.execute("SELECT 1 FROM outbox WHERE prospect_id = ? AND status = 'sending' LIMIT 1",
                              (prospect_id,)) as cursor:
            return await cursor.fetchone() is not None


async def send(state, config, env, *, to: str = "", subject: str = "", body: str = "",
               conversation_id: str = "", mailbox_id: str | None = None,
               add_footer: bool = False) -> Outcome:
    """Send one email now. With ``conversation_id`` it is a reply: the
    recipient and the thread come from the conversation, not the caller."""
    async with _one_at_a_time:
        return await _send(state, config, env, to, subject, body, conversation_id, mailbox_id, add_footer)


async def _send(state, config, env, to, subject, body, conversation_id, mailbox_id, add_footer) -> Outcome:
    body = str(body or "").replace("\r\n", "\n").strip()
    subject = re.sub(r"\s+", " ", str(subject or "")).strip()   # a header is one line
    convo, person, thread = None, None, {}
    if conversation_id:
        convo = await state.get_conversation(conversation_id)
        person = await state.get_prospect(convo.prospect_id) if convo else None
        if person is None or not person.email:
            return _refused("That conversation has no address to reply to.", 404)
        to = person.email
        thread = await _thread(state, person.id)
        base = subject or thread.get("subject") or "your note"
        subject = base if base.lower().startswith("re:") else "Re: " + base
    to = str(to or "").strip().lower()
    if not EMAIL_RE.match(to):
        return _refused("Enter one full email address.", 400)
    if not subject:
        return _refused("Add a subject.", 400)
    if not body:
        return _refused("Write a message first.", 400)
    if len(subject) > MAX_SUBJECT or len(body) > MAX_BODY:
        return _refused("That email is too long.", 400)
    left = MERGE_TAG_RE.findall(subject + " " + body)
    if left:
        return _refused(f"Fill in {left[0]} before sending.", 400)

    person = person or await state.get_prospect_by_email(to)
    if (await state.is_suppressed(to) or do_not_contact_match(to, live_do_not_contact(config))
            or (person is not None and person.status == "opted_out")):
        return _refused("This address opted out, bounced or is on your never-email list, so nothing was sent.")
    email_cfg = config.channels.email
    if not email_cfg.enabled:
        return _refused("Email is switched off in your settings.")
    if await state.get_setting("sending_paused"):
        return _refused("Sending is paused. Resume it on Outbound first.")
    if await state.count_outbox_sent_today() >= email_cfg.max_daily_sends:
        return _refused(f"Today's limit of {email_cfg.max_daily_sends} emails is reached. "
                        "Raise it under Sending and keys, or send tomorrow.")
    problem = signature_problem(config)
    if problem:
        return _refused(f"Your email signature can't be used: {problem}")

    boxes = await mailboxes(state, config, env)
    if convo is not None:
        # A reply leaves from the inbox they wrote to.
        mailbox_id = await boxes.store.conversation_mailbox(convo.id) or thread.get("mailbox_id") or MAIN
    if mailbox_id is None:
        ready = sorted(boxes.sendable(), key=lambda b: (not b.main, b.address))
        inbox = ready[0] if ready else None
    else:
        inbox = boxes.get(mailbox_id)
    if inbox is None or not inbox.connected:
        return _refused(NO_MAILBOX)
    if inbox.paused_reason:
        return _refused(f"{inbox.address} is paused: {inbox.paused_reason}")

    footer = compliance_footer_lines(config) if add_footer else []
    if footer and not body.endswith("\n".join(footer)):
        body += "\n\n" + "\n".join(footer)
    if await _already_sent(state, to, subject, body):
        return _refused("You just sent this email to them.")

    # Orqad Reach must not write to them at the same moment: the marker stops
    # its cold email from here on, and one already leaving is waited for.
    marker = MANUAL_SEND_KEY + person.id if person else ""
    ours = False
    if person is not None and convo is None and not await state.get_setting(marker):
        await state.set_setting(marker, person.status or "new")
        ours = True

    async def let_go():
        if ours:
            await state.delete_setting(marker)

    if person is not None and await _sending_now(state, person.id):
        await let_go()
        return _refused("Orqad Reach is sending them an email right now. Try again in a minute.")

    item_id = await state.add_outbox_item(
        prospect_id=person.id if person else "", conversation_id=convo.id if convo else "",
        kind="reply" if convo else "manual", to_email=to, subject=subject, body=body,
        send_at=_now().isoformat(), status="sending", provider=inbox.provider.name,
        thread_ref=thread.get("thread_ref", ""), in_reply_to=thread.get("in_reply_to", ""),
        approved_by="you", mailbox_id=inbox.id)

    async def not_sent(why: str) -> Outcome:
        await state.update_outbox_item(item_id, status="failed", error=why[:300])
        await let_go()
        return _refused("It wasn't sent: " + why, 502)

    item = await state.get_outbox_item(item_id)
    hooks = extensions.registry()
    try:
        if hooks.send_rules:
            verdict = await first_verdict(hooks.send_rules, SendCheck(
                item=item, prospect=person, config=config, state=state))
            if verdict:
                return await not_sent(verdict[1])
        headers = extra_headers(hooks.send_headers, item)
    except SendHookError as e:
        return await not_sent(str(e))
    if headers and not getattr(inbox.provider, "carries_headers", False):
        return await not_sent("this mailbox can't add the headers an extension asks for")
    unsure = ""
    try:
        result = await inbox.provider.send_email(
            to, subject, body, thread_ref=item["thread_ref"], in_reply_to=item["in_reply_to"],
            **({"headers": headers} if headers else {}))
    except Exception as e:
        result, unsure = None, f"send error: {e}"
    if result is not None and not result.ok:
        if not getattr(result, "uncertain", False):
            return await not_sent(result.error or "the mailbox refused it")
        unsure = result.error

    # It left, or may have: either way Orqad Reach must not follow up on its own.
    if person is None:
        person_id = await state.add_prospect(Prospect(
            email=to, email_status="guess", source="manual", status="contacted"))
        await state.set_setting(MANUAL_SEND_KEY + person_id, "new")
    else:
        person_id = person.id
        if person.status in ("new", "queued"):
            await state.update_prospect_status(person_id, "contacted")
        await state.cancel_pending_outbox_for_prospect(person_id, reason=HAND_SENT_REASON)
    if unsure:
        await state.update_outbox_item(item_id, prospect_id=person_id, status="failed",
                                       error=f"{MAYBE_SENT_PREFIX}{unsure}"[:300])
        return _refused("The connection dropped, so it may have gone out. "
                        "Check your Sent folder before sending it again.", 502)
    await state.update_outbox_item(
        item_id, prospect_id=person_id, status="sent", sent_at=_now().isoformat(),
        message_id=result.message_id, thread_ref=result.thread_ref)
    if footer:
        await state.remember_footer_lines(footer)
    if convo is not None:
        convo = await state.get_conversation(convo.id)
        convo.thread.append(Message(sender="you", content=body))
        await state.update_conversation(convo.id, thread_json=convo.thread_json())
    await state.log_action("email_sent", "user", {
        "to": to, "kind": item["kind"], "step": 1, "provider": inbox.provider.name, "from": inbox.address})
    return Outcome(True, "Sent.", extra={"id": item_id, "prospect_id": person_id})
