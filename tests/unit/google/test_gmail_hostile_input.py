"""GmailAdapter under hostile input and failures (header injection, recipients, the idempotency key
sent as X-Assistant-Key, cancellation, error mapping, labels, the refresh-token path
through the real client)."""

from __future__ import annotations

import asyncio
import base64
import email
import email.policy
import errno
import hashlib
import http.client
import json
from email.message import EmailMessage
from typing import Any

import google_auth_httplib2
import pytest
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import HttpMockSequence
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from assistant.domain.models import OutgoingEmail
from assistant.google.gmail import GmailAdapter
from assistant.ports import EndpointUnavailableError, PermanentError, TransientError
from tests.unit.google.test_gmail import (
    FakeGmailService,
    RecordingParser,
    _BlockFirstExecute,
    _let_other_tasks_run,
    http_error,
)

DIGEST = hashlib.sha256(b"qa").hexdigest()
REAL_ID = f"<assistant.{DIGEST}@example.com>"  # the shape outgoing_message_id makes


def _mail(**overrides: Any) -> OutgoingEmail:
    values: dict[str, Any] = {
        "to": "bob@example.com",
        "subject": "Re: Termin",
        "body_text": "Hallo",
        "message_id": REAL_ID,
        "thread_id": "t1",
        "in_reply_to": "<orig@example.com>",
        "references": ["<orig@example.com>"],
    }
    return OutgoingEmail(**(values | overrides))


def _wire(service: FakeGmailService) -> tuple[bytes, EmailMessage]:
    [kwargs] = service.kwargs_of("messages.send")
    raw = base64.urlsafe_b64decode(kwargs["body"]["raw"])
    message = email.message_from_bytes(raw, policy=email.policy.default)
    assert isinstance(message, EmailMessage)
    return raw, message


def _recipients(message: EmailMessage) -> list[str]:
    """Every address a mail transport would deliver to."""
    found: list[str] = []
    for name in ("To", "Cc", "Bcc", "Resent-To", "Resent-Cc", "Resent-Bcc"):
        for header in message.get_all(name, []):
            found.extend(address.addr_spec.lower() for address in header.addresses)
    return found


@pytest.fixture
def service() -> FakeGmailService:
    return FakeGmailService()


@pytest.fixture
def adapter(service: FakeGmailService) -> GmailAdapter:
    return GmailAdapter(service, parser=RecordingParser())


SENT = {"id": "s1", "threadId": "t1"}

# --------------------------------------------------------------------------- header injection

# RFC 2047 encoded words carry no raw CR or LF, but decode to them. The stdlib decodes
# them when the header is set; Python 3.12.0 then writes the decoded line break out
# unescaped, which adds a Bcc or Cc header. A reply subject is "Re: " + the inbound
# subject, so a sender who double-encodes their subject controls this text.
_EW_BCC = "=?utf-8?q?Hi=0D=0ABcc=3A_eve=40example.net?="
_EW_CC_B64 = "=?utf-8?b?" + base64.b64encode(b"Hi\r\nCc: eve@example.net").decode() + "?="
_EW_NUL = "=?utf-8?q?Hi=00there?="


@pytest.mark.parametrize(
    "overrides",
    [
        {"subject": f"Re: {_EW_BCC}"},
        {"subject": f"[Assistant approval tok] {_EW_CC_B64}"},
        {"subject": _EW_NUL},
        {"in_reply_to": _EW_BCC},
        {"references": ["<orig@example.com>", _EW_BCC]},
        {"extra_headers": {"X-Assistant-Token": _EW_BCC}},
    ],
    ids=["subject-q", "subject-b64", "subject-nul", "in-reply-to", "references", "extra"],
)
async def test_encoded_words_that_decode_to_line_breaks_are_refused(
    overrides: dict[str, Any], service: FakeGmailService, adapter: GmailAdapter
) -> None:
    with pytest.raises(PermanentError):
        await adapter.send(_mail(**overrides))
    assert service.calls == []


async def test_an_encoded_word_display_name_cannot_add_a_recipient(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    # Validated as one address, but written out as "eve@example.net, <bob@example.com>".
    service.respond("messages.send", SENT)

    try:
        await adapter.send(_mail(to="=?utf-8?q?eve=40example.net=2C?= <bob@example.com>"))
    except PermanentError:
        assert service.calls == []
        return
    _, message = _wire(service)
    assert _recipients(message) == ["bob@example.com"]


async def test_the_address_on_the_wire_is_the_address_that_was_validated(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    # A trailing no-break space was dropped by validation but encoded into the domain.
    service.respond("messages.send", SENT)

    await adapter.send(_mail(to="bob@example.com\u00a0"))

    _, message = _wire(service)
    assert _recipients(message) == ["bob@example.com"]


@pytest.mark.parametrize(
    "to",
    [
        "Bob <bob@example.com>",
        '"Doe, Jane" <bob@example.com>',
        "Jörg Müller <bob@example.com>",
        "bob@example.com (Bob, eve@example.net)",
        '"eve@example.net" <bob@example.com>',
        '"Bob\\" <eve@example.net>, \\"" <bob@example.com>',
    ],
)
async def test_tricky_but_valid_single_recipients_reach_only_that_address(
    to: str, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("messages.send", SENT)

    await adapter.send(_mail(to=to))

    _, message = _wire(service)
    assert _recipients(message) == ["bob@example.com"]


@pytest.mark.parametrize(
    "to",
    [
        "bob@[192.0.2.1]",
        "Bob <bob@[IPv6:2001:db8::1]>",
        "bob@localhost",
        "Bob <bob@intranet>",
    ],
)
async def test_domain_literal_and_dotless_recipients_are_refused(
    to: str, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    with pytest.raises(PermanentError):
        await adapter.send(_mail(to=to))
    assert service.calls == []


@pytest.mark.parametrize(
    "name",
    [
        "Reply-To",
        "reply-to",
        "Date",
        "Disposition-Notification-To",
        "Return-Receipt-To",
        "Content-Disposition",
        "content-language",
        "CONTENT-ID",
        "Message-ID",  # Gmail replaces it
        "X-Assistant-Key",
        "x-assistant-key",
    ],
)
async def test_extra_headers_that_redirect_replies_or_change_the_body_are_refused(
    name: str, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    with pytest.raises(PermanentError):
        await adapter.send(_mail(extra_headers={name: "eve@example.net"}))
    assert service.calls == []


_CONTROLS = ["\x1b", "\x7f", "\x85", "\u2028", "\u2029", "\x0b", "\x0c", "\x01"]


@pytest.mark.parametrize("char", _CONTROLS, ids=[repr(c) for c in _CONTROLS])
@pytest.mark.parametrize(
    "field", ["subject", "extra", "to", "in_reply_to", "references", "encoded-word"]
)
async def test_control_characters_in_header_values_are_refused(
    field: str, char: str, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    overrides: dict[str, Any] = {
        "subject": {"subject": f"Hi{char}there"},
        "extra": {"extra_headers": {"X-Assistant-Token": f"tok{char}1"}},
        "to": {"to": f"Bob{char} <bob@example.com>"},
        "in_reply_to": {"in_reply_to": f"<a{char}b@example.com>"},
        "references": {"references": [f"<a{char}b@example.com>"]},
        "encoded-word": {
            "subject": "=?utf-8?b?" + base64.b64encode(f"Hi{char}".encode()).decode() + "?="
        },
    }[field]

    with pytest.raises(PermanentError):
        await adapter.send(_mail(**overrides))
    assert service.calls == []


async def test_a_tab_in_a_subject_is_still_allowed(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("messages.send", SENT)

    await adapter.send(_mail(subject="Re:\tTermin"))

    assert service.methods == ["messages.send"]


# --------------------------------------------------------------------------- idempotency key


@pytest.mark.parametrize(
    "message_id",
    [
        "<a(b)@example.com>",  # parentheses are comments in structured headers
        "<a,b@example.com>",
        "<a:b@example.com>",
        "<a;b@example.com>",
        "<a[b]@example.com>",
        "<a\\b@example.com>",
        "<a..b@example.com>",
        "<.a@example.com>",
        "<a@example.com.>",
        "<a{b}@example.com>",  # braces group terms in a Gmail search
        "<ü@example.com>",
    ],
)
async def test_keys_that_might_not_survive_unchanged_are_refused(
    message_id: str, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    with pytest.raises(PermanentError):
        await adapter.send(_mail(message_id=message_id))
    assert service.calls == []


async def test_the_deterministic_key_goes_out_verbatim_on_one_line(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    # Longer than a 78-character line: the stdlib would write it as encoded words, and
    # the lookup compares the value Gmail stores.
    key = f"assistant.{DIGEST}@assistant.example-company-domain.com"
    service.respond("messages.send", SENT)

    await adapter.send(_mail(message_id=f"<{key}>"))

    raw, message = _wire(service)
    assert f"\r\nX-Assistant-Key: {key}\r\n".encode() in raw
    assert message["X-Assistant-Key"] == key
    assert "Message-ID" not in message
    assert b"=?" not in raw.split(b"\r\n\r\n")[0]


@pytest.mark.parametrize(
    "message_id",
    ["<a(b)@example.com>", "<a{b}@example.com>", "<a@example.com)>", "<a@b@example.com>", "a"],
)
async def test_find_sent_refuses_ids_that_send_would_refuse(
    message_id: str, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    with pytest.raises(PermanentError):
        await adapter.find_sent(message_id)
    assert service.calls == []


# --------------------------------------------------------------------------- encoding


async def test_umlauts_and_emoji_survive_in_subject_and_body(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("messages.send", SENT)
    subject = "Re: Grüße aus München 👋 \u2013 Terminbestätigung für die nächste Woche " * 2
    body = "Sehr geehrte Frau Müller,\n\nvielen Dank! 🎉 Ä Ö Ü ß € ✓\n" + "ä" * 300 + "\n"

    await adapter.send(_mail(subject=subject.strip(), body_text=body))

    raw, message = _wire(service)
    assert raw.isascii() or b"Content-Transfer-Encoding: 8bit" in raw
    assert all(len(line) <= 998 for line in raw.split(b"\r\n"))
    assert message["Subject"] == subject.strip()
    assert message.get_content().replace("\r\n", "\n") == body


async def test_the_raw_field_is_base64url(service: FakeGmailService, adapter: GmailAdapter) -> None:
    service.respond("messages.send", SENT)

    await adapter.send(_mail(body_text="???>>>~~~ÿÿÿ" * 50))

    [kwargs] = service.kwargs_of("messages.send")
    encoded = kwargs["body"]["raw"]
    assert "+" not in encoded
    assert "/" not in encoded


@settings(max_examples=300, deadline=None, suppress_health_check=list(HealthCheck))
@given(subject=st.text(max_size=120), body=st.text(max_size=400))
def test_any_text_is_sent_to_one_recipient_or_refused(subject: str, body: str) -> None:
    service = FakeGmailService()
    service.respond("messages.send", SENT)
    adapter = GmailAdapter(service, parser=RecordingParser())

    try:
        asyncio.run(adapter.send(_mail(subject=subject, body_text=body)))
    except PermanentError:
        assert service.calls == []
        return
    _, message = _wire(service)
    assert _recipients(message) == ["bob@example.com"]
    assert " ".join(str(message["Subject"]).split()) == " ".join(subject.split())
    expected_body = body.replace("\r\n", "\n").replace("\r", "\n")
    got_body = message.get_content().replace("\r\n", "\n")
    assert got_body == (expected_body if expected_body.endswith("\n") else expected_body + "\n")


# --------------------------------------------------------------------------- cancellation


async def test_a_call_cancelled_while_waiting_for_another_request_never_sends_its_own(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    # An activity timeout cancels a send that is still queued behind a slow request. The
    # caller saw CancelledError; the send must not go out later behind its back, where it
    # can overtake the retry's find_sent and be sent a second time.
    gate = _BlockFirstExecute()
    service.during_execute = gate
    service.respond("getProfile", {"emailAddress": "a@example.com", "historyId": "1"})
    service.respond("messages.send", SENT)

    slow = asyncio.create_task(adapter.get_profile_address())
    await asyncio.to_thread(gate.started.wait, 5)
    slow.cancel()  # the first activity times out; its request keeps running
    queued_send = asyncio.create_task(adapter.send(_mail()))
    await _let_other_tasks_run()
    queued_send.cancel()  # the second one times out while still queued
    with pytest.raises(asyncio.CancelledError):
        await queued_send
    assert not slow.done()
    gate.release.set()
    with pytest.raises(asyncio.CancelledError):
        await slow
    for _ in range(50):  # give a leftover worker thread every chance to run
        await asyncio.sleep(0.01)

    assert len(service.execute_threads) == 1  # only the slow request ever ran


async def test_requests_run_in_call_order_after_a_caller_was_cancelled(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    gate = _BlockFirstExecute()
    service.during_execute = gate
    service.respond("getProfile", {"emailAddress": "a@example.com", "historyId": "1"})
    service.respond("messages.send", SENT)
    service.respond("messages.list", {"messages": [SENT]})
    service.respond(
        "messages.get",
        {
            **SENT,
            "labelIds": ["SENT"],
            "payload": {"headers": [{"name": "X-Assistant-Key", "value": REAL_ID[1:-1]}]},
        },
    )

    slow = asyncio.create_task(adapter.get_profile_address())
    await asyncio.to_thread(gate.started.wait, 5)
    slow.cancel()
    send = asyncio.create_task(adapter.send(_mail()))
    await _let_other_tasks_run()
    lookup = asyncio.create_task(adapter.find_sent(REAL_ID))
    await _let_other_tasks_run()
    gate.release.set()
    await asyncio.gather(send, lookup)
    with pytest.raises(asyncio.CancelledError):
        await slow

    assert gate.peak == 1
    assert service.methods == ["getProfile", "messages.send", "messages.list", "messages.get"]


# --------------------------------------------------------------------------- error mapping


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.ENETUNREACH, "Network is unreachable"),
        OSError(errno.EHOSTUNREACH, "No route to host"),
        http.client.IncompleteRead(b"partial"),
        http.client.BadStatusLine(""),
    ],
    ids=["ENETUNREACH", "EHOSTUNREACH", "IncompleteRead", "BadStatusLine"],
)
async def test_network_failures_googleapiclient_lets_through_are_transient(
    error: Exception, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    # googleapiclient re-raises OSErrors outside its errno list and http.client errors
    # unchanged; they are network blips and must be retried, not crash the activity.
    service.respond("getProfile", error)

    with pytest.raises(TransientError):
        await adapter.get_profile_address()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (http_error(403, reason="dailyLimitExceeded"), EndpointUnavailableError),
        (http_error(403, reason="domainPolicy"), PermanentError),
        (http_error(403, content=b"<html>Forbidden</html>"), PermanentError),
        (http_error(429, content=b""), TransientError),
        (http_error(500, content=b"<html>oops</html>"), TransientError),
        (http_error(504), TransientError),
        (http_error(410), PermanentError),
    ],
)
async def test_more_status_and_body_shapes_are_mapped(
    error: Exception,
    expected: type[Exception],
    service: FakeGmailService,
    adapter: GmailAdapter,
) -> None:
    service.respond("messages.send", error)

    with pytest.raises(expected):
        await adapter.send(_mail())


async def test_a_revoked_refresh_token_through_the_real_client_is_unavailable_and_secret_free() -> (
    None
):
    credentials = Credentials(  # type: ignore[no-untyped-call]
        token=None,
        refresh_token="test-refresh-token-value",
        token_uri="https://oauth2.googleapis.com/token",
        client_id="test-client-id",
        client_secret="test-client-secret-value",
    )
    token_error = {"error": "invalid_grant", "error_description": "Token has been revoked."}
    http = HttpMockSequence([({"status": "400"}, json.dumps(token_error))])
    authorized = google_auth_httplib2.AuthorizedHttp(credentials, http=http)
    service = build("gmail", "v1", http=authorized, cache_discovery=False, static_discovery=True)
    adapter = GmailAdapter(service, parser=RecordingParser())

    with pytest.raises(EndpointUnavailableError) as caught:
        await adapter.get_profile_address()

    assert "make auth" in str(caught.value)
    chain = f"{caught.value!s} {caught.value!r} {caught.value.__cause__!s}"
    assert "test-refresh-token-value" not in chain
    assert "test-client-secret-value" not in chain
    [(token_uri, method, _, _)] = http.request_sequence
    assert (token_uri, method) == ("https://oauth2.googleapis.com/token", "POST")


# --------------------------------------------------------------------------- labels

LABELS_WITH_SYSTEM = {
    "labels": [
        {"id": "INBOX", "name": "INBOX", "type": "system"},
        {"id": "SPAM", "name": "SPAM", "type": "system"},
        {"id": "STARRED", "name": "STARRED", "type": "system"},
        {"id": "SENT", "name": "SENT", "type": "system"},
        {"id": "Label_1", "name": "Finance", "type": "user"},
    ]
}


async def test_system_labels_written_in_another_case_are_never_created(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("labels.list", LABELS_WITH_SYSTEM)
    service.respond("messages.modify", {"id": "m1"})

    await adapter.modify_labels("m1", ["Spam", "starred"], ["Inbox", "sent"])

    assert "labels.create" not in service.methods
    [kwargs] = service.kwargs_of("messages.modify")
    assert kwargs["body"] == {
        "addLabelIds": ["SPAM", "STARRED"],
        "removeLabelIds": ["INBOX", "SENT"],
    }


async def test_two_concurrent_calls_needing_the_same_new_label_both_apply_it(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    created = {"id": "Label_9", "name": "NeedsReview", "type": "user"}
    service.respond(
        "labels.list",
        LABELS_WITH_SYSTEM,
        LABELS_WITH_SYSTEM,
        {"labels": [*LABELS_WITH_SYSTEM["labels"], created]},
    )
    service.respond("labels.create", created, http_error(409))
    service.respond("messages.modify", {"id": "m1"}, {"id": "m2"})

    await asyncio.gather(
        adapter.modify_labels("m1", ["NeedsReview"], []),
        adapter.modify_labels("m2", ["needsreview"], []),
    )

    bodies = [kwargs["body"]["addLabelIds"] for kwargs in service.kwargs_of("messages.modify")]
    assert bodies == [["Label_9"], ["Label_9"]]
