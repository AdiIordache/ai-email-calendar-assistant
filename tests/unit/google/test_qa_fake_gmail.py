"""QA: FakeGmail must agree with GmailAdapter where workflow tests rely on it."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from assistant.domain.models import Email, OutgoingEmail
from assistant.google.fake_gmail import FakeGmail
from assistant.ports import PermanentError

OWN = "assistant@example.com"
NOW = datetime(2026, 12, 21, 9, 30, tzinfo=UTC)


def _inbound(**overrides: Any) -> Email:
    values: dict[str, Any] = {
        "message_id": "",
        "thread_id": "",
        "from_address": "bob@client.example.com",
        "subject": "Hello",
        "date": NOW,
    }
    return Email(**(values | overrides))


def _mail(**overrides: Any) -> OutgoingEmail:
    values: dict[str, Any] = {
        "to": "bob@client.example.com",
        "subject": "Re: Hello",
        "body_text": "Thanks.",
        "message_id": "<assistant.0a1b@example.com>",
    }
    return OutgoingEmail(**(values | overrides))


@pytest.fixture
def gmail() -> FakeGmail:
    return FakeGmail(OWN, clock=lambda: NOW)


async def test_system_label_names_in_another_case_are_the_system_labels(gmail: FakeGmail) -> None:
    # The adapter resolves "Spam" or "inbox" through labels.list, which lists the system
    # labels by their upper-case names; it never creates a user label called "inbox".
    message_id = gmail.deliver(_inbound())

    await gmail.modify_labels(message_id, ["Spam", "starred"], ["inbox"])

    assert gmail.labels_of(message_id) == {"SPAM", "STARRED"}


@pytest.mark.parametrize(
    "overrides",
    [
        {"subject": "Re: =?utf-8?q?Hi=0D=0ABcc=3A_eve=40example.net?="},
        {"to": "=?utf-8?q?eve=40example.net=2C?= <bob@client.example.com>"},
        {"message_id": "<a(b)@example.com>"},
    ],
)
async def test_the_fake_applies_the_adapter_guards_and_records_one_recipient(
    overrides: dict[str, Any], gmail: FakeGmail
) -> None:
    try:
        sent = await gmail.send(_mail(**overrides))
    except PermanentError:
        assert gmail.sent == []
        return
    assert gmail.messages[sent.message_id].to == ["bob@client.example.com"]


async def test_a_lost_send_response_is_found_by_the_retry_and_not_sent_again(
    gmail: FakeGmail,
) -> None:
    # The scenario the ledger exists for, end to end on the fake.
    gmail.fail_after_send(TimeoutError("response lost"))
    with pytest.raises(TimeoutError):
        await gmail.send(_mail())

    found = await gmail.find_sent("<assistant.0a1b@example.com>")

    assert found is not None
    assert gmail.labels_of(found.message_id) == {"SENT"}
    assert len(gmail.sent) == 1
