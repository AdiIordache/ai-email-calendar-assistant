"""FakeGmail must agree with GmailAdapter where workflow tests rely on it."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from assistant.domain.models import Email, OutgoingEmail
from assistant.google.fake_gmail import FakeGmail
from assistant.google.gmail import GmailAdapter
from assistant.ports import NotFoundError, PermanentError
from tests.unit.google.test_gmail import FakeGmailService, RecordingParser, http_error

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
    ("add", "remove"), [([], []), ([], ["NeverSeen"])], ids=["no labels", "an unknown label"]
)
async def test_a_change_that_changes_nothing_does_not_notice_a_missing_message(
    add: list[str], remove: list[str], gmail: FakeGmail
) -> None:
    service = FakeGmailService()
    service.respond("labels.list", {"labels": []})
    adapter = GmailAdapter(service, parser=RecordingParser())

    for port in (adapter, gmail):
        await port.modify_labels("missing", add, remove)

    assert "messages.modify" not in service.methods


@pytest.mark.parametrize(("add", "remove"), [(["STARRED"], []), ([], ["INBOX"]), ([], ["Known"])])
async def test_a_change_to_a_missing_message_is_not_found(
    add: list[str], remove: list[str], gmail: FakeGmail
) -> None:
    await gmail.modify_labels(gmail.deliver(_inbound()), ["Known"], [])
    service = FakeGmailService()
    service.respond("labels.list", *[{"labels": [{"name": "Known", "id": "Label_1"}]}] * 2)
    service.respond("messages.modify", *[http_error(404, reason="notFound")] * 2)
    adapter = GmailAdapter(service, parser=RecordingParser())

    for port in (adapter, gmail):
        with pytest.raises(NotFoundError):
            await port.modify_labels("missing", add, remove)


@pytest.mark.parametrize(
    ("overrides", "refusal"),
    [
        (
            {"subject": "Re: =?utf-8?q?Hi=0D=0ABcc=3A_eve=40example.net?="},
            "the Subject header contains a line break",
        ),
        ({"message_id": "<a(b)@example.com>"}, "the idempotency key"),
    ],
    ids=["a header hidden in the subject", "a key with a comment"],
)
async def test_the_fake_refuses_what_the_adapter_refuses(
    overrides: dict[str, Any], refusal: str, gmail: FakeGmail
) -> None:
    with pytest.raises(PermanentError, match=refusal):
        await gmail.send(_mail(**overrides))

    assert gmail.sent == []
    assert gmail.messages == {}


async def test_an_address_hidden_in_the_display_name_is_not_a_second_recipient(
    gmail: FakeGmail,
) -> None:
    # Not refused: the hidden text stays a display name, and the one address gets the mail.
    sent = await gmail.send(_mail(to="=?utf-8?q?eve=40example.net=2C?= <bob@client.example.com>"))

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
