"""Approval or autopilot, picked up while Orqad Reach runs.

The dashboard switch (or a hand edit) changes channels.email.require_approval
in the config file. Whatever part of Orqad Reach notices first, the loop, the
sender, the writer or the handler, calls sync_sending_mode, so going back to
approval always brings what autopilot approved (and hasn't sent) back to the
Outbox, whoever noticed.
"""

import logging

from sellbird.config import refresh_sending_mode

logger = logging.getLogger("orqad_reach.sending_mode")


async def sync_sending_mode(config, state) -> bool:
    """Bring ``config`` in line with its file. True when the mode changed."""
    if not refresh_sending_mode(config):
        return False
    if config.channels.email.require_approval:
        back = await state.requeue_autopilot_approved()
        logger.warning("Sending mode is now APPROVAL: every email waits in the Outbox for you."
                       + (f" {back} queued by autopilot came back to the Outbox." if back else ""))
    else:
        logger.warning("Sending mode is now AUTOPILOT: Orqad Reach sends on its own "
                       "(emails it holds still wait for you).")
    return True


SIGNATURE_HOLD_PREFIX = "email signature: "


def held_message(hold: dict, waiting: int) -> tuple[str, str]:
    """What Today and `sellbird status` say while sending is held because
    replies couldn't all be read or handled: (title, detail)."""
    reason = str(hold.get("reason") or "replies couldn't all be read").strip().rstrip(".")
    low = reason.lower()
    emails = "1 email is waiting" if waiting == 1 else f"{waiting} emails are waiting"
    if low.startswith(SIGNATURE_HOLD_PREFIX):
        return ("Orqad Reach isn't sending: your email logo can't be used",
                f"{reason[len(SIGNATURE_HOLD_PREFIX):]}. Fix the file, or clear "
                f"channels.email.signature.logo to send plain text. {emails}.")
    if low.startswith("a reply from"):
        # The inbox was read; handling one reply failed. Its text and the
        # sender's address are no guide to a fix, so match nothing in it.
        title = "Orqad Reach isn't sending: it couldn't handle a reply"
        fix = "Orqad Reach tries again every cycle; if this lasts, check the log."
    else:
        title = "Orqad Reach isn't sending: it couldn't read your inbox"
        # Only the providers' own messages name a fix. A network failure
        # reaching Google is NOT an expired/revoked sign-in: say so, so
        # nobody reconnects an inbox that only lost connectivity. Only a
        # rejection from Google itself means re-authentication is needed.
        if "couldn't reach google" in low or "connecterror" in low:
            fix = ("This is a network problem reaching Google, not an expired "
                   "sign-in — no reconnect needed. Orqad Reach retries with "
                   "backoff and clears this hold on the first successful read; "
                   "if it lasts, check the Mac's internet/VPN/proxy.")
        elif "rejected the saved" in low or "connect this inbox again" in low:
            fix = ("Google rejected the saved sign-in, so re-authentication "
                   "is genuinely needed: open Set up, Inboxes, choose this inbox "
                   "and sign in with Google again. Sending then carries on by itself.")
        elif "sellbird gmail auth" in low:
            fix = "Run `sellbird gmail auth` to sign in again."
        elif "sellbird microsoft auth" in low:
            fix = "Run `sellbird microsoft auth` to sign in again."
        elif "imap login" in low and ("app password" in low or "invalid credentials" in low):
            fix = ("Make an app password for that inbox and connect it again "
                   "(`sellbird inboxes connect`), or remove the inbox if Orqad Reach shouldn't read it.")
        elif "refusing a partial read" in low:
            fix = ("The mailbox got more mail in the last week than Orqad Reach reads, so it can't "
                   "be sure it saw every reply. Send from a dedicated mailbox, or archive old mail.")
        else:
            fix = "Orqad Reach tries again every cycle; if this lasts, check the log."
    return (title,
            f"{reason}. {fix} {emails}: replies are read first, so an opt-out "
            f"stops its follow-up before anything goes. Held since "
            f"{str(hold.get('since', '?'))[:16].replace('T', ' ')} UTC.")
