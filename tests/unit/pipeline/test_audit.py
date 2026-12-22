"""audit_entry: one structured record per message, never holding the email's body."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from assistant.domain.models import (
    NEEDS_REVIEW_LABEL,
    ActionRecord,
    ActionStatus,
    ActionType,
    ApprovalMode,
    AuditEntry,
    Classification,
    Email,
    Outcome,
)
from assistant.pipeline import AuditInput, Decided, audit_entry, decide
from assistant.ports import PermanentError
from tests.builders import (
    make_classification,
    make_email,
    make_meeting,
    make_settings,
    make_signals,
    proposed,
    usage,
)

from .support import CountingCalendar

BERLIN = ZoneInfo("Europe/Berlin")
NOW = datetime(2027, 1, 11, 9, 7, tzinfo=BERLIN)
BODY_SECRET = "IBAN DE00 1234 5678 9012 3456 78, password hunter2"
ACTIONS = [
    ActionRecord(type=ActionType.APPLY_LABELS, mode=ApprovalMode.AUTO, status=ActionStatus.DONE),
    ActionRecord(
        type=ActionType.SEND_DRAFTED_REPLY,
        mode=ApprovalMode.APPROVAL,
        status=ActionStatus.PENDING_APPROVAL,
    ),
]


async def _decided(classification: Classification, **signals: Any) -> Decided:
    return await decide(
        make_email(),
        make_signals(**signals),
        classification,
        recently_auto_replied=False,
        calendar=CountingCalendar(),
        now=NOW,
        settings=make_settings(label_prefix="AI/"),
    )


def _entry(
    email: Email | None, decided: Decided | None, *, now: datetime = NOW, **overrides: Any
) -> AuditEntry:
    values: dict[str, Any] = {
        "message_id": email.message_id if email else "gone",
        "email": email,
        "decided": decided,
        "actions": ACTIONS,
        "usage": [usage("classify"), usage("draft")],
        "outcome": Outcome.AWAITING_APPROVAL,
    }
    return audit_entry(AuditInput(**(values | overrides)), now=now)


async def test_the_entry_records_the_message_the_decision_and_what_was_done() -> None:
    email = make_email(body_text=BODY_SECRET)
    decided = await _decided(
        make_classification(primary_label="TASK", urgent=True, summary="Asks for sign-off."),
        sender_is_internal=True,
    )

    entry = _entry(email, decided)

    assert entry == AuditEntry(
        message_id=email.message_id,
        thread_id=email.thread_id,
        workflow_id="email-18c2f0a1b2c3",
        from_address=email.from_address,
        subject=email.subject,
        received_at=email.date,
        labels=["TASK", "URGENT"],
        urgent=True,
        actions=ACTIONS,
        outcome=Outcome.AWAITING_APPROVAL,
        model_usage=[usage("classify"), usage("draft")],
        summary="Asks for sign-off.",
        error=None,
        updated_at=NOW,
    )


@pytest.mark.parametrize(
    ("classification", "labels"),
    [
        (make_classification(primary_label="SPAM", urgent=True), ["SPAM"]),
        (
            make_classification(primary_label="INFO_ONLY", is_financial_document=True),
            ["INFO_ONLY", "Finance"],
        ),
        (
            make_classification(primary_label="MARKETING", confidence="low"),
            ["MARKETING", "NeedsReview"],
        ),
    ],
    ids=["spam", "invoice", "low-confidence"],
)
async def test_labels_are_the_label_names_without_the_prefix(
    classification: Classification, labels: list[str]
) -> None:
    entry = _entry(make_email(), await _decided(classification))

    assert entry.labels == labels


async def test_a_meeting_handed_to_the_manager_records_the_needs_review_label() -> None:
    meeting = make_meeting(proposed("2027-01-13T10:00", "Wed at 10", timezone="Europe/Berlin"))
    decided = await _decided(
        make_classification(primary_label="MEETING_REQUEST", meeting=meeting),
        reply_to_mismatch=True,
    )

    entry = _entry(make_email(), decided, outcome=Outcome.COMPLETED)

    assert entry.labels == ["MEETING_REQUEST", NEEDS_REVIEW_LABEL]
    assert f"AI/{NEEDS_REVIEW_LABEL}" in decided.plan.actions[0].add_labels


def test_without_a_decision_the_entry_still_records_the_message_and_the_error() -> None:
    email = make_email(body_text=BODY_SECRET)

    entry = _entry(
        email,
        None,
        actions=[],
        usage=[],
        outcome=Outcome.FAILED,
        error="PermanentError: answer does not match Classification",
    )

    assert entry.labels == []
    assert entry.urgent is False
    assert entry.summary == ""
    assert entry.outcome is Outcome.FAILED
    assert entry.error == "PermanentError: answer does not match Classification"
    assert entry.received_at == email.date


def test_the_error_is_one_line_of_at_most_500_characters() -> None:
    error = "Traceback (most recent call last):\n  File x\r\n" + "boom " * 300

    entry = _entry(make_email(), None, outcome=Outcome.FAILED, error=error)

    assert entry.error is not None
    assert entry.error.startswith("Traceback (most recent call last): File x boom boom")
    assert "\n" not in entry.error
    assert "\r" not in entry.error
    assert len(entry.error) <= 500


async def test_the_summary_is_one_line_of_at_most_500_characters() -> None:
    decided = await _decided(make_classification(summary="Line one\nline two " + "z" * 900))

    entry = _entry(make_email(), decided)

    assert entry.summary.startswith("Line one line two zzz")
    assert len(entry.summary) <= 500


async def test_the_entry_never_holds_the_body_text() -> None:
    email = make_email(body_text=BODY_SECRET)
    decided = await _decided(make_classification())

    serialised = _entry(email, decided).model_dump_json()

    assert "hunter2" not in serialised
    assert "IBAN" not in serialised


def test_a_naive_now_is_refused() -> None:
    with pytest.raises(PermanentError, match="now"):
        _entry(make_email(), None, outcome=Outcome.FAILED, now=datetime(2027, 1, 11, 9, 7))


def test_an_unread_message_gets_an_entry_with_the_note_and_the_label() -> None:
    entry = _entry(None, None, note="It was deleted.", marked=True)

    assert (entry.message_id, entry.from_address, entry.received_at) == ("gone", "", NOW)
    assert (entry.summary, entry.labels) == ("It was deleted.", ["NeedsReview"])


async def test_the_review_label_is_listed_once() -> None:
    decided = await _decided(make_classification(primary_label="TASK", confidence="low"))

    assert _entry(make_email(), decided, marked=True).labels == ["TASK", "NeedsReview"]


SPAM_BY_CODE = "primary_label TASK -> SPAM: DMARC fail with a suspicious link"


async def _overridden(*records: ActionRecord, **classification: Any) -> list[ActionRecord]:
    """The actions in the entry of a forged mail the model took for a task."""
    decided = await _decided(
        make_classification(primary_label="TASK", **classification),
        dmarc="fail",
        suspicious_links=["ip_host:http://198.51.100.7/login"],
    )
    assert [action.type for action in decided.plan.actions] == [ActionType.MOVE_TO_SPAM]
    return _entry(make_email(), decided, actions=list(records)).actions


def _moved(status: ActionStatus, detail: str | None = None) -> ActionRecord:
    return ActionRecord(
        type=ActionType.MOVE_TO_SPAM, mode=ApprovalMode.AUTO, status=status, detail=detail
    )


async def test_the_entry_says_why_the_guardrails_overrode_the_model() -> None:
    [once] = await _overridden(_moved(ActionStatus.DONE))
    [twice] = await _overridden(_moved(ActionStatus.DONE), urgent=True)

    assert once == _moved(ActionStatus.DONE, SPAM_BY_CODE)
    assert twice.detail == f"{SPAM_BY_CODE}; urgent cleared: SPAM is never urgent"


async def test_the_reason_of_an_override_does_not_replace_the_error_of_the_action() -> None:
    [record] = await _overridden(_moved(ActionStatus.FAILED, "change_labels failed: HTTP 400"))

    assert record.detail == f"change_labels failed: HTTP 400; {SPAM_BY_CODE}"


async def test_an_override_without_a_recorded_action_is_no_error() -> None:
    assert await _overridden() == []
