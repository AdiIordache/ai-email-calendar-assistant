"""What each mailbox change is: a new email, an answer to an approval request, or nothing."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from assistant.domain.approval import (
    approval_subject,
    is_authentic_manager_reply,
    token_line,
)
from assistant.domain.models import ApprovalRequest, ApprovalStatus, ApprovalVerdict, Email
from assistant.mail.signals import compute_signals
from assistant.workflows.routing import (
    ApprovalReply,
    ApprovalReplyLate,
    ApprovalReplyUnclear,
    Ignore,
    IgnoreReason,
    Manager,
    NewEmail,
    Route,
    route,
)
from tests.builders import RECEIVED_AT, make_email

OWN = "assistant@northwind.example"
MANAGER = "dana.weber@northwind.example"
STRANGER = "mallory@attacker.example"
TOKEN = "Zk3v9QpLxT7mWc2RbN8sYd4HfJ6aUe1G"
THREAD = "approval-thread"
REQUEST = "request-1"
VERIFIED = {"authentication-results": "mx.google.com; dmarc=pass header.from=northwind.example"}
KEY = {"x-assistant-key": "assistant.abc@northwind.example"}
SUBJECT = f"Re: {approval_subject(TOKEN, 'Pilot scope call')}"
ASKED = f"An email needs your approval.\n\nReply APPROVE to proceed.\n{token_line(TOKEN)}"
QUOTED = "\n\nOn Mon, 11 Jan 2027 at 09:00, <assistant@northwind.example> wrote:\n" + "\n".join(
    f"> {line}" for line in ASKED.splitlines()
)

APPROVE, REJECT = ApprovalVerdict.APPROVE, ApprovalVerdict.REJECT


def request(status: ApprovalStatus = ApprovalStatus.PENDING) -> ApprovalRequest:
    return ApprovalRequest(
        request_id=REQUEST,
        token=TOKEN,
        message_id="m-1",
        workflow_id="email-m-1",
        approval_thread_id=THREAD,
        summary="",
        actions=[],
        status=status,
        created_at=RECEIVED_AT,
        expires_at=RECEIVED_AT + timedelta(hours=72),
    )


def reply(**overrides: Any) -> Email:
    """The external manager's verified APPROVE in the approval thread."""
    values: dict[str, Any] = {
        "thread_id": THREAD,
        "from_address": MANAGER,
        "subject": SUBJECT,
        "body_text": f"APPROVE{QUOTED}",
        "headers": VERIFIED,
        "label_ids": ["INBOX", "UNREAD"],
    }
    return make_email(**(values | overrides))


def routed(
    email: Email, pending: ApprovalRequest | None = None, *, manager: str = MANAGER
) -> Route:
    signals = compute_signals(email, internal_domains=["northwind.example"], own_address=OWN)
    return route(
        email,
        signals,
        manager=Manager(manager, is_inbox=manager == OWN),
        pending=pending,
    )


# --------------------------------------------------------------------------- new mail


def test_inbox_mail_is_a_new_email() -> None:
    assert routed(make_email(label_ids=["INBOX", "UNREAD"])) == NewEmail()


def test_an_unrelated_mail_from_the_manager_is_a_new_email() -> None:
    email = reply(thread_id="another", subject="Lunch?", body_text="APPROVE")
    assert routed(email) == NewEmail()


@pytest.mark.parametrize(
    "headers",
    [
        {"list-unsubscribe": "<https://news.example/u>"},
        {"precedence": "bulk"},
        {"auto-submitted": "auto-generated"},
    ],
)
def test_bulk_and_automatic_mail_is_a_new_email(headers: dict[str, str]) -> None:
    assert routed(make_email(headers=headers, label_ids=["INBOX"])) == NewEmail()


def test_a_note_the_owner_mails_to_the_inbox_is_a_new_email() -> None:
    email = make_email(from_address=OWN, to=[OWN], label_ids=["INBOX", "SENT", "UNREAD"])
    assert routed(email, manager=OWN) == NewEmail()


def test_a_copied_key_header_does_not_hide_outside_mail() -> None:
    assert routed(make_email(headers=KEY, label_ids=["INBOX"])) == NewEmail()


# --------------------------------------------------------------------------- ignored


def test_a_verdict_sent_to_an_urgent_notice_is_ignored() -> None:
    """The notice asks for no answer. As a new email its subject would cause the next notice."""
    email = reply(
        thread_id="another", subject="Re: [Assistant] URGENT: outage", body_text="APPROVE"
    )
    assert routed(email) == Ignore(IgnoreReason.ANSWER_TO_NOTICE)


@pytest.mark.parametrize("labels", [["SENT"], ["INBOX", "SENT", "UNREAD"]])
@pytest.mark.parametrize("manager", [OWN, MANAGER])
def test_mail_the_assistant_sent_is_ignored(labels: list[str], manager: str) -> None:
    email = make_email(from_address=OWN, headers=KEY, label_ids=labels)
    assert routed(email, manager=manager) == Ignore(IgnoreReason.OWN_MAIL)


@pytest.mark.parametrize("status", list(ApprovalStatus))
@pytest.mark.parametrize("subject", [approval_subject(TOKEN, "Call"), SUBJECT])
def test_the_request_and_its_notices_are_ignored_when_the_manager_is_the_inbox(
    status: ApprovalStatus, subject: str
) -> None:
    email = reply(
        from_address=OWN,
        subject=subject,
        body_text=ASKED,
        headers=KEY,
        label_ids=["INBOX", "SENT", "UNREAD"],
    )
    assert routed(email, request(status), manager=OWN) == Ignore(IgnoreReason.OWN_MAIL)


@pytest.mark.parametrize(
    ("labels", "reason"),
    [
        (["DRAFT"], IgnoreReason.DRAFT),
        (["DRAFT", "INBOX"], IgnoreReason.DRAFT),
        (["CHAT"], IgnoreReason.CHAT),
        (["SENT"], IgnoreReason.NOT_IN_INBOX),
        (["SPAM"], IgnoreReason.FILED_AS_SPAM),
        (["Receipts"], IgnoreReason.NOT_IN_INBOX),
        ([], IgnoreReason.NOT_IN_INBOX),
    ],
)
def test_what_is_not_inbox_mail_is_ignored(labels: list[str], reason: IgnoreReason) -> None:
    assert routed(make_email(label_ids=labels)) == Ignore(reason)


def test_an_unsent_draft_of_an_approval_is_no_approval() -> None:
    email = reply(from_address=OWN, label_ids=["DRAFT"])
    assert routed(email, request(), manager=OWN) == Ignore(IgnoreReason.DRAFT)


# --------------------------------------------------------------------------- answers


@pytest.mark.parametrize(
    ("body", "verdict"),
    [("APPROVE", APPROVE), ("approve.", APPROVE), ("Reject", REJECT), ("\n\nREJECT\nDana", REJECT)],
)
def test_the_managers_answer_is_an_approval_reply(body: str, verdict: ApprovalVerdict) -> None:
    assert routed(reply(body_text=body + QUOTED), request()) == ApprovalReply(REQUEST, verdict)


def test_the_inbox_owner_answers_with_mail_that_is_only_sent() -> None:
    email = reply(from_address=OWN, headers={}, label_ids=["SENT"])
    assert routed(email, request(), manager=OWN) == ApprovalReply(REQUEST, APPROVE)


def test_the_token_may_be_in_the_body_only() -> None:
    assert routed(reply(subject="Re: hello"), request()) == ApprovalReply(REQUEST, APPROVE)


def test_the_new_line_wins_over_the_quoted_request() -> None:
    body = f"REJECT{QUOTED}\n> APPROVE"
    assert routed(reply(body_text=body), request()) == ApprovalReply(REQUEST, REJECT)


@pytest.mark.parametrize("body", ["", "Sounds good, go ahead", "Yes, APPROVE", "> APPROVE"])
def test_an_answer_without_a_clear_verdict_is_unclear(body: str) -> None:
    assert routed(reply(body_text=body), request()) == ApprovalReplyUnclear(REQUEST)


def test_a_verdict_typed_below_the_quote_is_unclear() -> None:
    """Below the first quoted line nothing is read, so the manager is asked again."""
    quote_first = "\n".join(f"> {line}" for line in ASKED.splitlines()) + "\n\nAPPROVE"
    assert routed(reply(body_text=quote_first), request()) == ApprovalReplyUnclear(REQUEST)


def test_a_verdict_in_the_subject_only_is_unclear() -> None:
    email = reply(subject=f"APPROVE {SUBJECT}", body_text="see subject")
    assert routed(email, request()) == ApprovalReplyUnclear(REQUEST)


@pytest.mark.parametrize(
    "status", [ApprovalStatus.APPROVED, ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED]
)
@pytest.mark.parametrize("body", ["APPROVE", "REJECT", "what?"])
def test_an_answer_to_a_closed_request_is_late(status: ApprovalStatus, body: str) -> None:
    assert routed(reply(body_text=body), request(status)) == ApprovalReplyLate(REQUEST)


# --------------------------------------------------------------------------- forgeries


@pytest.mark.parametrize("status", list(ApprovalStatus))
def test_another_sender_cannot_approve(status: ApprovalStatus) -> None:
    headers = {"authentication-results": "mx.google.com; dmarc=pass header.from=attacker.example"}
    email = reply(from_address=STRANGER, headers=headers)
    assert routed(email, request(status)) == Ignore(IgnoreReason.WRONG_SENDER)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"authentication-results": "mx.google.com; dmarc=fail header.from=northwind.example"},
        {"authentication-results": "mx.google.com; dmarc=none header.from=northwind.example"},
        {"authentication-results": "mx.google.com; spf=pass smtp.mailfrom=northwind.example"},
        {"authentication-results": "mx.google.com; dmarc=pass header.from=attacker.example"},
        {"authentication-results": "attacker.example; dmarc=pass header.from=northwind.example"},
    ],
)
def test_an_unverified_manager_address_cannot_approve(headers: dict[str, str]) -> None:
    assert routed(reply(headers=headers), request()) == Ignore(IgnoreReason.UNVERIFIED_SENDER)


def test_the_inbox_address_without_the_sent_label_cannot_approve() -> None:
    email = reply(from_address=OWN, label_ids=["INBOX"])
    assert routed(email, request(), manager=OWN) == Ignore(IgnoreReason.UNVERIFIED_SENDER)


@pytest.mark.parametrize(
    "found", ["", "[Assistant approval AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA]", TOKEN[:-1], f"{TOKEN}x"]
)
def test_a_missing_or_wrong_token_cannot_approve(found: str) -> None:
    email = reply(subject=f"Re: {found}", body_text="APPROVE")
    assert routed(email, request()) == Ignore(IgnoreReason.MISSING_TOKEN)


def test_a_stranger_quoting_the_token_cannot_approve() -> None:
    email = reply(from_address=STRANGER, subject="Re: hello", body_text=f"APPROVE{QUOTED}")
    assert routed(email, request()) == Ignore(IgnoreReason.WRONG_SENDER)


# --------------------------------------------------------------------------- answering machines

AWAY = VERIFIED | {"auto-submitted": "auto-replied"}


@pytest.mark.parametrize("status", [ApprovalStatus.PENDING, ApprovalStatus.APPROVED])
def test_an_out_of_office_reply_gets_no_answer(status: ApprovalStatus) -> None:
    """Answering it could start a loop between two machines."""
    email = reply(headers=AWAY, body_text=f"I am away until Monday.{QUOTED}")
    assert routed(email, request(status)) == Ignore(IgnoreReason.AUTOMATIC_REPLY)


def test_a_clear_verdict_counts_whatever_headers_the_mail_system_adds() -> None:
    headers = VERIFIED | {"x-auto-response-suppress": "All"}
    assert routed(reply(headers=headers), request()) == ApprovalReply(REQUEST, APPROVE)


# --------------------------------------------------------------------------- properties

emails = st.builds(
    reply,
    thread_id=st.just(THREAD),
    from_address=st.sampled_from([OWN, MANAGER, STRANGER, "", "dana.weber@northwind.example.evil"]),
    subject=st.sampled_from([SUBJECT, "Re: hello", "APPROVE"]),
    body_text=st.sampled_from(["APPROVE", f"APPROVE{QUOTED}", "REJECT", "maybe", ""]) | st.text(),
    headers=st.sampled_from([{}, KEY, VERIFIED, AWAY, VERIFIED | KEY]),
    label_ids=st.lists(st.sampled_from(["INBOX", "SENT", "DRAFT", "CHAT", "SPAM", "UNREAD"])),
)


@given(
    email=emails, status=st.sampled_from(ApprovalStatus), manager=st.sampled_from([OWN, MANAGER])
)
def test_only_an_authentic_manager_reply_is_ever_an_answer(
    email: Email, status: ApprovalStatus, manager: str
) -> None:
    signals = compute_signals(email, internal_domains=[], own_address=OWN)
    authentic = is_authentic_manager_reply(
        email, signals, manager_address=manager, manager_is_inbox=manager == OWN
    )

    result = routed(email, request(status), manager=manager)

    assert not isinstance(result, NewEmail)  # never classified, whatever it is
    if not authentic:
        assert isinstance(result, Ignore)
    if isinstance(result, ApprovalReply):
        assert status is ApprovalStatus.PENDING


@given(email=emails, manager=st.sampled_from([OWN, MANAGER]))
def test_without_a_request_only_inbox_mail_is_handled(email: Email, manager: str) -> None:
    result = routed(email, manager=manager)

    assert isinstance(result, NewEmail | Ignore)
    if isinstance(result, NewEmail):
        assert "INBOX" in email.label_ids
