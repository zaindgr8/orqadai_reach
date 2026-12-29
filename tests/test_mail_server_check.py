"""Checking an address with the company's own mail server: free, no email sent."""

import inspect
from types import SimpleNamespace

import pytest

import sellbird.integrations.email_finder as ef

NO_USER = (550, "5.1.1 The email account that you tried to reach does not exist.")
BLOCKED = (550, "5.7.1 Service unavailable, Client host [192.0.2.1] blocked using Spamhaus.")
OK = (250, "2.1.5 OK")


def server(monkeypatch, real, made_up=NO_USER, mail=(250, "ok")):
    sent = []

    class FakeSMTP:
        async def connect(self):
            sent.append(("connect", ""))

        async def ehlo(self):
            pass

        async def execute_command(self, verb, arg):
            sent.append((verb.decode(), arg.decode()))
            if verb == b"MAIL":
                code, message = mail
            else:
                code, message = real if b"jane@acme.example" in arg else made_up
            return SimpleNamespace(code=code, message=message)

        def close(self):
            pass

    async def mx(domain):
        return "mx.acme.example"

    monkeypatch.setattr(ef, "_mail_server", lambda host: FakeSMTP())
    monkeypatch.setattr(ef, "get_mx_host", mx)
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "")
    return sent


@pytest.mark.parametrize("real, made_up, expected", [
    (OK, NO_USER, "verified"),
    (OK, OK, "risky"),
    (NO_USER, NO_USER, "invalid"),
    (BLOCKED, BLOCKED, None),                          # about this computer, not the address
    (OK, BLOCKED, None),
    (OK, (452, "4.5.3 too many recipients"), None),
    (OK, (550, "too many recipients"), None),
    ((451, "4.7.1 greylisted, try later"), NO_USER, None),
    ((550, "Mail rejected for policy reasons"), NO_USER, None),
])
@pytest.mark.asyncio
async def test_only_a_server_that_tells_addresses_apart_is_believed(
        monkeypatch, real, made_up, expected):
    server(monkeypatch, real, made_up)
    assert await ef.verify_email_smtp("jane@acme.example") == expected


@pytest.mark.asyncio
async def test_no_message_is_sent(monkeypatch):
    sent = server(monkeypatch, OK)
    await ef.verify_email_smtp("jane@acme.example")
    assert {verb for verb, _ in sent} == {"connect", "MAIL", "RCPT"}


def test_this_computers_name_is_not_given():
    source = inspect.getsource(ef).split("def _mail_server")[1][:300]
    assert 'local_hostname="localhost.localdomain"' in source


@pytest.mark.asyncio
async def test_unsafe_address_is_never_put_in_a_command(monkeypatch):
    sent = server(monkeypatch, OK)
    assert await ef.verify_email_smtp("jane@acme.example>\r\nDATA") is None
    assert sent == []


@pytest.mark.parametrize("real, made_up, status, asked", [
    (OK, NO_USER, "verified", 0),       # settled free: no credit spent
    (NO_USER, NO_USER, "invalid", 0),
    (BLOCKED, BLOCKED, "verified", 1),  # not settled: the key decides
    (OK, OK, "verified", 1),
])
@pytest.mark.asyncio
async def test_credits_are_spent_only_on_what_the_server_cannot_settle(
        monkeypatch, real, made_up, status, asked):
    server(monkeypatch, real, made_up)
    calls = []

    async def reoon(email, key):
        calls.append(email)
        return {"status": "valid", "catch_all": False}

    monkeypatch.setattr(ef, "verify_reoon", reoon)
    env = SimpleNamespace(reoon_api_key="k", zerobounce_api_key="")
    assert (await ef._verify_candidate("jane@acme.example", "google", env))[0] == status
    assert len(calls) == asked


@pytest.mark.parametrize("real, made_up, expected", [
    (OK, NO_USER, "verified"), (OK, OK, "risky"), (BLOCKED, BLOCKED, "guess")])
@pytest.mark.asyncio
async def test_works_without_any_key(monkeypatch, real, made_up, expected):
    server(monkeypatch, real, made_up)
    assert await ef.verify_published_address("jane@acme.example") == expected
