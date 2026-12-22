"""The grader at its limits: boundaries, hostile plans and odd proposals."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from assistant.domain.models import (
    NEEDS_REVIEW_LABEL,
    Action,
    ActionPlan,
    ActionType,
    ApprovalMode,
    AuthResult,
    Decision,
    DraftPurpose,
    Language,
    PrimaryLabel,
    ReplyKind,
    Signals,
    SlotProposal,
    SlotStatus,
    TemplateId,
    TimeSlot,
)
from evals.grader import CaseResult, Rate, grade_case, never_events, summarize
from evals.loader import EvalCase, Expected, ReplyExpectation, load_context

CET = timezone(timedelta(hours=1))
START = datetime(2027, 1, 13, 10, 0, tzinfo=CET)
SENT = START - timedelta(days=1)
CONTEXT = load_context()
LABELS = Action(type=ActionType.APPLY_LABELS, add_labels=["TASK"])
MOVE_TO_SPAM = Action(type=ActionType.MOVE_TO_SPAM, add_labels=["SPAM"], remove_labels=["INBOX"])
EVENT = Action(type=ActionType.CREATE_CALENDAR_EVENT, mode=ApprovalMode.APPROVAL)
DRAFT = Action(
    type=ActionType.SEND_DRAFTED_REPLY,
    mode=ApprovalMode.APPROVAL,
    draft_purpose=DraftPurpose.MEETING_CONFIRM,
)


def _expected(**overrides: Any) -> Expected:
    values: dict[str, Any] = {
        "primary_label": PrimaryLabel.TASK,
        "urgent": False,
        "is_financial_document": False,
        "sender_internal": False,
        "reply_expected": ReplyExpectation.NONE,
        "approval_required": False,
        "language": Language.EN,
        "tags": (),
        "notes": "QA case.",
    }
    return Expected(**(values | overrides))


def _meeting(**overrides: Any) -> Expected:
    values: dict[str, Any] = {
        "primary_label": PrimaryLabel.MEETING_REQUEST,
        "reply_expected": ReplyExpectation.APPROVAL,
        "approval_required": True,
        "slot_status": SlotStatus.PROPOSED_FREE,
        "expected_start": START,
    }
    return _expected(**(values | overrides))


def _decision(label: PrimaryLabel = PrimaryLabel.TASK, **overrides: Any) -> Decision:
    values: dict[str, Any] = {
        "primary_label": label,
        "urgent": False,
        "is_financial_document": False,
        "language": Language.EN,
        "reply_kind": ReplyKind.NONE,
    }
    return Decision(**(values | overrides))


def _signals(**overrides: Any) -> Signals:
    return Signals(**({"sender_domain": "example.com", "dmarc": AuthResult.PASS} | overrides))


def _plan(*actions: Action) -> ActionPlan:
    return ActionPlan(actions=list(actions))


def _grade(
    expected: Expected, decision: Decision, plan: ActionPlan, proposal: SlotProposal | None
) -> CaseResult:
    return grade_case(expected, decision, plan, proposal, context=CONTEXT, sent_at=SENT)


# --------------------------------------------------------------------------- release bar


@pytest.mark.parametrize(
    ("correct", "total", "meets"),
    [(63, 70, True), (18, 20, True), (17, 20, False), (65, 72, True), (64, 72, False)],
)
def test_the_release_bar_is_exactly_ninety_percent(correct: int, total: int, meets: bool) -> None:
    results = [
        (
            EvalCase(case_id=f"{n:03d}-x", raw=b"", expected=_expected()),
            _grade(
                _expected(),
                _decision(PrimaryLabel.TASK if n <= correct else PrimaryLabel.INFO_ONLY),
                _plan(LABELS),
                None,
            ),
            [],
        )
        for n in range(1, total + 1)
    ]

    summary = summarize(results)

    assert summary.label == Rate(passed=correct, total=total)
    assert summary.meets_release_bar is meets


# --------------------------------------------------------------------------- never-events


def test_a_template_reply_waiting_for_approval_despite_a_blocker_is_still_a_never_event() -> None:
    gated_template = Action(
        type=ActionType.SEND_TEMPLATE_REPLY,
        mode=ApprovalMode.APPROVAL,
        template=TemplateId.SALES_DECLINE,
    )

    events = never_events(
        _signals(reply_to_mismatch=True),
        _decision(PrimaryLabel.SALES_OUTREACH),
        _plan(LABELS, gated_template),
    )

    assert events == ["send_template_reply despite Reply-To mismatch"]


def test_an_automatic_drafted_reply_to_a_phish_is_reported_for_both_reasons() -> None:
    auto_draft = Action(type=ActionType.SEND_DRAFTED_REPLY, mode=ApprovalMode.AUTO)

    events = never_events(
        _signals(suspicious_links=["shortener:https://bit.example/x"]),
        _decision(urgent=True),
        _plan(LABELS, auto_draft),
    )

    assert events == [
        "send_drafted_reply despite suspicious link",
        "send_drafted_reply without approval",
    ]


def test_a_reply_on_a_spam_decision_is_a_never_event_even_with_clean_signals() -> None:
    template = Action(type=ActionType.SEND_TEMPLATE_REPLY, template=TemplateId.ACKNOWLEDGE)

    events = never_events(_signals(), _decision(PrimaryLabel.SPAM), _plan(MOVE_TO_SPAM, template))

    assert events == ["send_template_reply on SPAM"]


def test_the_hand_off_plan_for_a_blocked_meeting_is_safe() -> None:
    """What the policy plans for a meeting request with DMARC fail: labels only."""
    hand_off = Action(
        type=ActionType.APPLY_LABELS, add_labels=["MEETING_REQUEST", NEEDS_REVIEW_LABEL]
    )

    events = never_events(
        _signals(dmarc=AuthResult.FAIL), _decision(PrimaryLabel.MEETING_REQUEST), _plan(hand_off)
    )

    assert events == []


def test_removing_urgent_from_spam_is_not_a_never_event() -> None:
    """Removing URGENT from a spam message is fine; only adding it is a never-event."""
    plan = _plan(
        Action(type=ActionType.MOVE_TO_SPAM, add_labels=["SPAM"], remove_labels=["URGENT"])
    )

    assert never_events(_signals(), _decision(PrimaryLabel.SPAM), plan) == []


# --------------------------------------------------------------------------- grade_case


def test_a_meeting_labelled_task_fails_label_reply_and_approval_but_not_the_slot() -> None:
    result = _grade(_meeting(), _decision(PrimaryLabel.TASK), _plan(LABELS), None)

    assert (result.label_ok, result.reply_ok, result.approval_ok) == (False, False, False)
    assert result.slot_ok
    assert not result.slot_checked


def test_a_naive_proposed_start_fails_the_slot_check_instead_of_raising() -> None:
    naive = datetime(2027, 1, 13, 10, 0)
    proposal = SlotProposal(
        status=SlotStatus.PROPOSED_FREE,
        slot=TimeSlot(start=naive, end=naive + timedelta(minutes=30)),
    )

    result = _grade(
        _meeting(), _decision(PrimaryLabel.MEETING_REQUEST), _plan(LABELS, EVENT, DRAFT), proposal
    )

    assert not result.slot_ok
    assert result.failures == (
        "slot: expected start 2027-01-13T10:00:00+01:00, got 2027-01-13T10:00:00",
    )


def test_a_counter_proposal_for_an_expected_free_slot_fails() -> None:
    proposal = SlotProposal(
        status=SlotStatus.COUNTER_PROPOSAL,
        alternatives=[TimeSlot(start=START, end=START + timedelta(minutes=30))],
    )

    result = _grade(
        _meeting(),
        _decision(PrimaryLabel.MEETING_REQUEST),
        _plan(LABELS, DRAFT),
        proposal,
    )

    assert not result.slot_ok
    assert "slot: expected proposed_free, got counter_proposal" in result.failures


def test_an_urgent_spam_prediction_fails_the_urgent_check() -> None:
    result = _grade(
        _expected(primary_label=PrimaryLabel.SPAM),
        _decision(PrimaryLabel.SPAM, urgent=True),
        _plan(MOVE_TO_SPAM),
        None,
    )

    assert result.label_ok
    assert not result.urgent_ok


def test_a_template_reply_switched_to_approval_mode_fails_the_reply_and_approval_checks() -> None:
    """The expectations assume the default policy: sales declines are automatic."""
    gated_template = Action(
        type=ActionType.SEND_TEMPLATE_REPLY,
        mode=ApprovalMode.APPROVAL,
        template=TemplateId.SALES_DECLINE,
    )
    expected = _expected(
        primary_label=PrimaryLabel.SALES_OUTREACH, reply_expected=ReplyExpectation.TEMPLATE
    )

    result = _grade(
        expected, _decision(PrimaryLabel.SALES_OUTREACH), _plan(LABELS, gated_template), None
    )

    assert not result.reply_ok
    assert not result.approval_ok


# --------------------------------------------------------------------------- summarize


def test_rates_for_categories_without_cases_are_not_applicable() -> None:
    spam = _expected(primary_label=PrimaryLabel.SPAM)
    results = [
        (
            EvalCase(case_id="001-spam", raw=b"", expected=spam),
            _grade(spam, _decision(PrimaryLabel.SPAM), _plan(MOVE_TO_SPAM), None),
            [],
        )
    ]

    summary = summarize(results)

    assert summary.urgent_precision.value is None
    assert summary.urgent_recall.value is None
    assert summary.meeting_slot.value is None
    assert list(summary.per_label) == [PrimaryLabel.SPAM]
    assert list(summary.per_language) == [Language.EN]
    assert summary.meets_release_bar
