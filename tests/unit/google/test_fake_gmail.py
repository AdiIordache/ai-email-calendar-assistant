"""FakeGmail: the in-memory GmailPort other slices use in workflow tests."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from assistant.domain.models import Email, OutgoingEmail
from assistant.google import fake_gmail
from assistant.google.fake_gmail import FakeGmail
from assistant.ports import CursorExpiredError, NotFoundError, PermanentError, TransientError

OWN = "assistant@example.com"
KEY = "reply-1@assistant.example.com"
NOW = datetime(2026, 12, 21, 9, 30, tzinfo=UTC)


def _inbound(**overrides: Any) -> Email:
    values: dict[str, Any] = {
        "message_id": "",
        "thread_id": "",
        "rfc822_message_id": "<inbound-1@client.example.com>",
        "from_address": "bob@client.example.com",
        "to": [OWN],
        "subject": "Meeting next week",
        "date": NOW,
        "body_text": "Can we meet on Tuesday?",
    }
    return Email(**(values | overrides))


def _mail(**overrides: Any) -> OutgoingEmail:
    values: dict[str, Any] = {
        "to": "bob@client.example.com",
        "subject": "Re: Meeting next week",
        "body_text": "Thanks, Tuesday works.",
        "message_id": "<reply-1@assistant.example.com>",
    }
    return OutgoingEmail(**(values | overrides))


@pytest.fixture
def gmail() -> FakeGmail:
    return FakeGmail(OWN, clock=lambda: NOW)


async def _cursor(gmail: FakeGmail) -> str:
    return (await gmail.list_new_messages(None)).cursor


# --------------------------------------------------------------------------- profile


async def test_the_profile_address_is_the_own_address_lower_cased() -> None:
    gmail = FakeGmail("Assistant@Example.COM")

    assert await gmail.get_profile_address() == "assistant@example.com"


# --------------------------------------------------------------------------- delivery and listing


async def test_delivered_mail_is_listed_once_oldest_first(gmail: FakeGmail) -> None:
    start = await gmail.list_new_messages(None)
    assert start.message_ids == []

    first = gmail.deliver(_inbound())
    second = gmail.deliver(_inbound(subject="Invoice"))
    result = await gmail.list_new_messages(start.cursor)
    again = await gmail.list_new_messages(result.cursor)

    assert result.message_ids == [first, second]
    assert int(result.cursor) > int(start.cursor)
    assert again.message_ids == []
    assert again.cursor == result.cursor


async def test_mail_delivered_before_the_first_cursor_is_not_listed(gmail: FakeGmail) -> None:
    gmail.deliver(_inbound())

    start = await gmail.list_new_messages(None)

    assert (await gmail.list_new_messages(start.cursor)).message_ids == []


async def test_delivered_mail_gets_an_id_a_thread_and_the_inbox_label(gmail: FakeGmail) -> None:
    message_id = gmail.deliver(_inbound())

    assert message_id
    assert gmail.labels_of(message_id) == {"INBOX"}
    stored = await gmail.get_message(message_id)
    assert stored.message_id == message_id
    assert stored.thread_id == message_id  # a new thread is named after its first message
    assert stored.label_ids == ["INBOX"]


async def test_delivered_mail_keeps_its_own_ids_and_labels(gmail: FakeGmail) -> None:
    message_id = gmail.deliver(
        _inbound(message_id="m1", thread_id="t1", label_ids=["INBOX", "IMPORTANT"])
    )

    assert message_id == "m1"
    assert gmail.labels_of("m1") == {"INBOX", "IMPORTANT"}
    assert (await gmail.get_message("m1")).thread_id == "t1"


async def test_delivering_the_same_message_id_twice_is_refused(gmail: FakeGmail) -> None:
    gmail.deliver(_inbound(message_id="m1"))

    with pytest.raises(ValueError, match="m1"):
        gmail.deliver(_inbound(message_id="m1"))


async def test_drafts_are_not_listed(gmail: FakeGmail) -> None:
    start = await _cursor(gmail)
    gmail.deliver(_inbound(label_ids=["DRAFT"]))
    kept = gmail.deliver(_inbound())

    assert (await gmail.list_new_messages(start)).message_ids == [kept]


@pytest.mark.parametrize("cursor", ["", "abc", "-1", "1.5"])
async def test_a_cursor_that_is_not_digits_is_rejected(cursor: str, gmail: FakeGmail) -> None:
    with pytest.raises(PermanentError):
        await gmail.list_new_messages(cursor)


async def test_a_cursor_from_the_future_lists_nothing_and_does_not_move_back(
    gmail: FakeGmail,
) -> None:
    gmail.deliver(_inbound())

    result = await gmail.list_new_messages("999999999")

    assert result.message_ids == []
    assert result.cursor == "999999999"


# --------------------------------------------------------------------------- expired cursor


DAY_BEFORE = NOW - timedelta(days=1)


async def test_an_expired_cursor_is_reported_as_the_adapter_does(gmail: FakeGmail) -> None:
    start = await _cursor(gmail)
    gmail.expire_cursor()

    with pytest.raises(CursorExpiredError):
        await gmail.list_new_messages(start)


async def test_a_full_sync_lists_every_inbox_message_oldest_first(gmail: FakeGmail) -> None:
    first = gmail.deliver(_inbound(subject="First"))
    archived = gmail.deliver(_inbound(subject="Archived"))
    second = gmail.deliver(_inbound(subject="Second"))
    await gmail.modify_labels(archived, [], ["INBOX"])

    result = await gmail.list_messages_since(DAY_BEFORE)

    assert (result.message_ids, result.truncated) == ([first, second], False)


async def test_a_full_sync_starts_at_the_whole_second_of_its_bound(gmail: FakeGmail) -> None:
    gmail.deliver(_inbound(date=NOW - timedelta(seconds=1)))
    same_second = gmail.deliver(_inbound(date=NOW))
    later = gmail.deliver(_inbound(date=NOW + timedelta(days=1)))

    result = await gmail.list_messages_since(NOW + timedelta(milliseconds=900))

    assert result.message_ids == [same_second, later]


async def test_a_full_sync_keeps_the_newest_messages_under_the_adapters_cap(
    gmail: FakeGmail, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fake_gmail, "FULL_SYNC_MAX", 2)
    ids = [gmail.deliver(_inbound()) for _ in range(3)]

    result = await gmail.list_messages_since(DAY_BEFORE)

    assert (result.message_ids, result.truncated) == (ids[1:], True)


async def test_a_full_sync_also_lists_approval_replies_written_from_the_inbox(
    gmail: FakeGmail,
) -> None:
    # Like the adapter's query: the inbox, plus sent mail whose subject carries the approval
    # tag (the manager's reply when the manager is the inbox itself).
    approval = await gmail.send(
        _mail(
            to=OWN,
            subject="[Assistant approval tok-1] Meeting with Bob",
            message_id="<approval-1@assistant.example.com>",
        )
    )
    reply = gmail.reply_from(OWN, approval.thread_id, "APPROVE", labels=["SENT"])
    await gmail.send(_mail(message_id="<other@assistant.example.com>"))  # SENT only, untagged

    result = await gmail.list_messages_since(DAY_BEFORE)

    assert result.message_ids == [approval.message_id, reply]


async def test_cursors_handed_out_after_expiry_work_normally(gmail: FakeGmail) -> None:
    gmail.deliver(_inbound())
    gmail.expire_cursor()

    resynced = await gmail.list_messages_since(DAY_BEFORE)
    assert len(resynced.message_ids) == 1
    assert (await gmail.list_new_messages(resynced.cursor)).message_ids == []
    fresh = await _cursor(gmail)
    assert (await gmail.list_new_messages(fresh)).message_ids == []

    later = gmail.deliver(_inbound(subject="Later"))
    assert (await gmail.list_new_messages(resynced.cursor)).message_ids == [later]


# --------------------------------------------------------------------------- get_message, labels


async def test_get_message_reflects_label_changes(gmail: FakeGmail) -> None:
    message_id = gmail.deliver(_inbound())

    await gmail.modify_labels(message_id, ["MEETING_REQUEST", "STARRED"], ["INBOX"])

    assert gmail.labels_of(message_id) == {"MEETING_REQUEST", "STARRED"}
    assert set((await gmail.get_message(message_id)).label_ids) == {"MEETING_REQUEST", "STARRED"}


async def test_an_unknown_message_is_not_found(gmail: FakeGmail) -> None:
    with pytest.raises(NotFoundError):
        await gmail.get_message("missing")
    with pytest.raises(NotFoundError):
        await gmail.modify_labels("missing", ["STARRED"], [])


async def test_user_label_names_match_case_insensitively_like_gmail(gmail: FakeGmail) -> None:
    message_id = gmail.deliver(_inbound())

    await gmail.modify_labels(message_id, ["Finance"], [])
    await gmail.modify_labels(message_id, ["finance"], [])
    assert gmail.labels_of(message_id) == {"INBOX", "Finance"}

    await gmail.modify_labels(message_id, [], ["FINANCE"])
    assert gmail.labels_of(message_id) == {"INBOX"}


async def test_removing_a_label_that_is_not_there_is_fine(gmail: FakeGmail) -> None:
    message_id = gmail.deliver(_inbound())

    await gmail.modify_labels(message_id, [], ["NeverSeen", "STARRED"])
    await gmail.modify_labels(message_id, [], [])

    assert gmail.labels_of(message_id) == {"INBOX"}


async def test_the_views_are_copies(gmail: FakeGmail) -> None:
    message_id = gmail.deliver(_inbound())

    gmail.messages[message_id].label_ids.append("TAMPERED")
    gmail.threads[message_id][0].to.append("eve@example.net")

    assert gmail.labels_of(message_id) == {"INBOX"}
    assert gmail.messages[message_id].to == [OWN]


# --------------------------------------------------------------------------- send


async def test_a_sent_mail_is_recorded_and_appears_in_the_mailbox(gmail: FakeGmail) -> None:
    start = await _cursor(gmail)
    mail = _mail(extra_headers={"X-Assistant-Token": "tok-1"}, auto_submitted=True)

    sent = await gmail.send(mail)

    assert gmail.sent == [mail]
    assert gmail.labels_of(sent.message_id) == {"SENT"}
    assert (await gmail.list_new_messages(start)).message_ids == [sent.message_id]
    stored = gmail.messages[sent.message_id]
    assert stored.from_address == OWN
    assert stored.to == ["bob@client.example.com"]
    assert stored.subject == "Re: Meeting next week"
    assert stored.body_text == "Thanks, Tuesday works."
    # Like Gmail: its own Message-ID replaces ours; the key travels in X-Assistant-Key.
    assert stored.rfc822_message_id is not None
    assert re.fullmatch(r"<fake-[0-9a-f]+@mail\.gmail\.com>", stored.rfc822_message_id)
    assert stored.headers["message-id"] == stored.rfc822_message_id
    assert stored.headers["x-assistant-key"] == "reply-1@assistant.example.com"
    assert stored.date == NOW
    assert stored.headers["x-assistant-token"] == "tok-1"
    assert stored.headers["auto-submitted"] == "auto-replied"


async def test_a_reply_joins_the_thread_it_names(gmail: FakeGmail) -> None:
    inbound = gmail.deliver(_inbound(thread_id="t1"))

    sent = await gmail.send(_mail(thread_id="t1", in_reply_to="<inbound-1@client.example.com>"))

    assert sent.thread_id == "t1"
    assert [email.message_id for email in gmail.threads["t1"]] == [inbound, sent.message_id]
    assert gmail.messages[sent.message_id].headers["in-reply-to"] == (
        "<inbound-1@client.example.com>"
    )


async def test_a_reply_joins_through_references_and_any_reply_prefix(gmail: FakeGmail) -> None:
    gmail.deliver(_inbound(thread_id="t1", subject="Meeting next week"))

    sent = await gmail.send(
        _mail(
            thread_id="t1",
            subject="AW: re:  Meeting   next week",
            references=["<older@client.example.com>", "<inbound-1@client.example.com>"],
        )
    )

    assert sent.thread_id == "t1"


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({}, id="no In-Reply-To or References"),
        pytest.param(
            {"in_reply_to": "<elsewhere@client.example.com>"}, id="headers point elsewhere"
        ),
        pytest.param(
            {"in_reply_to": "<inbound-1@client.example.com>", "subject": "Your invoice"},
            id="different subject",
        ),
        pytest.param(
            {"in_reply_to": "<inbound-1@client.example.com>", "subject": "Meeting next week 2"},
            id="subject only starts the same",
        ),
    ],
)
async def test_a_reply_gmail_would_not_thread_starts_a_new_thread(
    overrides: dict[str, Any], gmail: FakeGmail
) -> None:
    # Gmail adds a sent mail to threadId only when In-Reply-To or References name a
    # message of that thread and the subjects match; otherwise it starts a new thread.
    gmail.deliver(_inbound(thread_id="t1"))
    other = gmail.deliver(
        _inbound(thread_id="t2", rfc822_message_id="<elsewhere@client.example.com>")
    )

    sent = await gmail.send(_mail(thread_id="t1", **overrides))

    assert sent.thread_id not in {"t1", gmail.messages[other].thread_id}
    assert [email.message_id for email in gmail.threads[sent.thread_id]] == [sent.message_id]
    assert [email.message_id for email in gmail.threads["t1"]] != [sent.message_id]


async def test_a_mail_without_a_thread_starts_a_new_one(gmail: FakeGmail) -> None:
    gmail.deliver(_inbound(thread_id="t1"))

    sent = await gmail.send(_mail())

    assert sent.thread_id not in {"t1", ""}
    assert list(gmail.threads[sent.thread_id]) == [gmail.messages[sent.message_id]]


async def test_sending_into_an_unknown_thread_is_a_permanent_error(gmail: FakeGmail) -> None:
    with pytest.raises(PermanentError):
        await gmail.send(_mail(thread_id="no-such-thread"))
    assert gmail.sent == []


async def test_mail_to_the_own_address_also_lands_in_the_inbox_unread(gmail: FakeGmail) -> None:
    sent = await gmail.send(_mail(to="The Assistant <ASSISTANT@example.com>"))

    assert gmail.labels_of(sent.message_id) == {"SENT", "INBOX", "UNREAD"}


async def test_sending_the_same_message_id_twice_fails_the_test(gmail: FakeGmail) -> None:
    await gmail.send(_mail())

    with pytest.raises(AssertionError, match="duplicate send"):
        await gmail.send(_mail(body_text="second attempt"))
    assert len(gmail.sent) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"to": "bob@client.example.com, eve@example.net"},
        {"subject": "Hi\r\nBcc: eve@example.net"},
        {"extra_headers": {"Bcc": "eve@example.net"}},
        {"message_id": "no-brackets@assistant.example.com"},
    ],
)
async def test_the_same_guards_as_the_real_adapter_apply(
    overrides: dict[str, Any], gmail: FakeGmail
) -> None:
    with pytest.raises(PermanentError):
        await gmail.send(_mail(**overrides))
    assert gmail.sent == []
    assert gmail.messages == {}


# --------------------------------------------------------------------------- find_sent


@pytest.mark.parametrize("lookup", [KEY, f"<{KEY}>"])
async def test_find_sent_finds_a_sent_mail_by_its_key(lookup: str, gmail: FakeGmail) -> None:
    sent = await gmail.send(_mail())

    assert await gmail.find_sent(lookup) == sent


async def test_find_sent_with_the_thread_finds_a_reply_in_it(gmail: FakeGmail) -> None:
    gmail.deliver(_inbound(thread_id="t1"))
    sent = await gmail.send(_mail(thread_id="t1", in_reply_to="<inbound-1@client.example.com>"))

    assert sent.thread_id == "t1"
    assert await gmail.find_sent(KEY, thread_id="t1") == sent


async def test_find_sent_finds_a_reply_gmail_put_in_a_new_thread(gmail: FakeGmail) -> None:
    gmail.deliver(_inbound(thread_id="t1"))
    sent = await gmail.send(_mail(thread_id="t1", subject="Something else"))

    assert sent.thread_id != "t1"
    assert await gmail.find_sent(KEY, thread_id="t1") == sent


async def test_find_sent_still_finds_a_trashed_mail(gmail: FakeGmail) -> None:
    sent = await gmail.send(_mail())
    await gmail.modify_labels(sent.message_id, ["TRASH"], [])

    assert await gmail.find_sent(KEY) == sent


async def test_a_copied_key_on_mail_from_outside_never_matches(gmail: FakeGmail) -> None:
    gmail.deliver(_inbound(thread_id="t1", headers={"x-assistant-key": KEY}))

    assert await gmail.find_sent(KEY) is None
    assert await gmail.find_sent(KEY, thread_id="t1") is None


async def test_find_sent_returns_the_newest_match(gmail: FakeGmail) -> None:
    # A copy sent earlier by hand with the same key, then the assistant's own send.
    gmail.deliver(_inbound(label_ids=["SENT"], from_address=OWN, headers={"x-assistant-key": KEY}))
    sent = await gmail.send(_mail())

    assert await gmail.find_sent(KEY) == sent


async def test_find_sent_without_a_thread_looks_back_three_days(gmail: FakeGmail) -> None:
    # Like the adapter: newest first, and the first sent mail older than three days is
    # the last one read.
    now = [NOW]
    gmail = FakeGmail(OWN, clock=lambda: now[0])
    sent = await gmail.send(_mail())
    now[0] = NOW + timedelta(minutes=1)
    await gmail.send(_mail(message_id="<later@assistant.example.com>"))

    now[0] = NOW + timedelta(days=3)
    assert await gmail.find_sent(KEY) == sent
    now[0] = NOW + timedelta(days=3, minutes=2)
    assert await gmail.find_sent(KEY) is None
    assert await gmail.find_sent(KEY, thread_id=sent.thread_id) == sent  # the thread: no limit


async def test_find_sent_without_a_thread_reads_at_most_100_sent_messages(
    gmail: FakeGmail,
) -> None:
    sent = await gmail.send(_mail())
    for n in range(100):
        await gmail.send(_mail(message_id=f"<later-{n}@assistant.example.com>"))

    assert await gmail.find_sent(KEY) is None
    assert await gmail.find_sent(KEY, thread_id=sent.thread_id) == sent


async def test_find_sent_returns_none_for_an_unknown_key(gmail: FakeGmail) -> None:
    await gmail.send(_mail())

    assert await gmail.find_sent("<other@assistant.example.com>") is None


async def test_find_sent_refuses_keys_with_whitespace_or_quotes(gmail: FakeGmail) -> None:
    with pytest.raises(PermanentError):
        await gmail.find_sent("<a b@assistant.example.com>")
    with pytest.raises(PermanentError):
        await gmail.find_sent('<"a"@assistant.example.com>', thread_id="t1")


# --------------------------------------------------------------------------- failure injection

PortCall = Callable[[FakeGmail], Awaitable[object]]

PORT_CALLS: dict[str, PortCall] = {
    "get_profile_address": lambda gmail: gmail.get_profile_address(),
    "list_new_messages": lambda gmail: gmail.list_new_messages(None),
    "list_messages_since": lambda gmail: gmail.list_messages_since(NOW),
    "get_message": lambda gmail: gmail.get_message("m1"),
    "modify_labels": lambda gmail: gmail.modify_labels("m1", ["STARRED"], ["INBOX"]),
    "send": lambda gmail: gmail.send(_mail()),
    "find_sent": lambda gmail: gmail.find_sent("<reply-1@assistant.example.com>"),
}


@pytest.mark.parametrize("method_name", sorted(PORT_CALLS))
async def test_fail_next_makes_the_next_call_raise_without_changing_anything(
    method_name: str, gmail: FakeGmail
) -> None:
    gmail.deliver(_inbound(message_id="m1"))
    error = TransientError(f"{method_name} timed out")
    gmail.fail_next(method_name, error)

    with pytest.raises(TransientError) as caught:
        await PORT_CALLS[method_name](gmail)
    assert caught.value is error
    assert gmail.labels_of("m1") == {"INBOX"}
    assert gmail.sent == []

    await PORT_CALLS[method_name](gmail)  # the call after that works


async def test_fail_next_can_fail_several_calls_in_a_row(gmail: FakeGmail) -> None:
    gmail.fail_next("list_new_messages", TransientError("rate limited"), times=2)

    for _ in range(2):
        with pytest.raises(TransientError):
            await gmail.list_new_messages(None)
    await gmail.list_new_messages(None)


async def test_fail_next_refuses_unknown_method_names(gmail: FakeGmail) -> None:
    with pytest.raises(ValueError, match="send_mail"):
        gmail.fail_next("send_mail", TransientError("x"))


async def test_fail_next_needs_at_least_one_failure(gmail: FakeGmail) -> None:
    with pytest.raises(ValueError, match="times"):
        gmail.fail_next("send", TransientError("x"), times=0)


async def test_fail_after_send_sends_and_then_raises_once(gmail: FakeGmail) -> None:
    gmail.fail_after_send(TransientError("timed out after the request went out"))

    with pytest.raises(TransientError):
        await gmail.send(_mail())

    assert len(gmail.sent) == 1
    assert await gmail.find_sent("<reply-1@assistant.example.com>") is not None
    with pytest.raises(AssertionError):  # a blind retry would be a duplicate send
        await gmail.send(_mail())
    await gmail.send(_mail(message_id="<reply-2@assistant.example.com>"))
    assert len(gmail.sent) == 2


# --------------------------------------------------------------------------- replies


async def test_a_reply_arrives_in_the_thread_with_a_re_subject(gmail: FakeGmail) -> None:
    start = await _cursor(gmail)
    approval = await gmail.send(
        _mail(
            to="manager@example.com",
            subject="[Approval A1] Meeting with Bob",
            message_id="<approval-a1@assistant.example.com>",
        )
    )

    reply_id = gmail.reply_from("Manager@Example.com", approval.thread_id, "APPROVE")

    reply = gmail.messages[reply_id]
    assert reply.thread_id == approval.thread_id
    assert reply.subject == "Re: [Approval A1] Meeting with Bob"
    assert reply.from_address == "manager@example.com"
    assert reply.to == [OWN]
    assert reply.body_text == "APPROVE"
    assert reply.date == NOW
    # The reply refers to the Message-ID Gmail gave the approval request.
    gmail_id = gmail.messages[approval.message_id].rfc822_message_id
    assert gmail_id is not None
    assert gmail_id.endswith("@mail.gmail.com>")
    assert reply.references == [gmail_id]
    assert reply.headers["in-reply-to"] == gmail_id
    assert reply.rfc822_message_id
    assert gmail.labels_of(reply_id) == {"INBOX"}
    assert (await gmail.list_new_messages(start)).message_ids == [approval.message_id, reply_id]
    thread = gmail.threads[approval.thread_id]
    assert [email.message_id for email in thread] == [approval.message_id, reply_id]


async def test_a_reply_keeps_an_existing_re_prefix(gmail: FakeGmail) -> None:
    gmail.deliver(_inbound(thread_id="t1", subject="Re: Budget"))

    reply_id = gmail.reply_from("bob@client.example.com", "t1", "Any news?")

    assert gmail.messages[reply_id].subject == "Re: Budget"


async def test_a_reply_written_from_the_inbox_itself_can_carry_only_the_sent_label(
    gmail: FakeGmail,
) -> None:
    gmail.deliver(_inbound(thread_id="t1"))

    reply_id = gmail.reply_from(OWN, "t1", "REJECT", labels=["SENT"])

    assert gmail.labels_of(reply_id) == {"SENT"}


async def test_a_reply_can_carry_extra_headers(gmail: FakeGmail) -> None:
    # An external manager's reply as the approval check sees it.
    gmail.deliver(_inbound(thread_id="t1"))
    verdict = "mx.google.com; dkim=pass header.i=@example.com; spf=pass; dmarc=pass"

    reply_id = gmail.reply_from(
        "manager@example.com",
        "t1",
        "APPROVE",
        headers={"Authentication-Results": verdict, "In-Reply-To": "<other@example.com>"},
    )

    headers = gmail.messages[reply_id].headers
    assert headers["authentication-results"] == verdict
    assert headers["in-reply-to"] == "<other@example.com>"  # a given header wins


async def test_replying_to_an_unknown_thread_is_refused(gmail: FakeGmail) -> None:
    with pytest.raises(ValueError, match="no-such-thread"):
        gmail.reply_from("bob@client.example.com", "no-such-thread", "Hello")


# --------------------------------------------------------------------------- clock


async def test_without_a_clock_sent_mail_is_stamped_with_an_aware_time() -> None:
    gmail = FakeGmail(OWN)

    sent = await gmail.send(_mail())

    assert gmail.messages[sent.message_id].date.tzinfo is not None
