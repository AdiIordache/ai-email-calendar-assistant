"""Grading one case, detecting never-events and summarising a run."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from assistant.domain.models import (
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

BERLIN = timezone(timedelta(hours=1))
START = datetime(2027, 1, 13, 10, 0, tzinfo=BERLIN)
SENT = START - timedelta(days=1)
CONTEXT = load_context()

LABELS = Action(type=ActionType.APPLY_LABELS, add_labels=["TASK"])
ARCHIVE = Action(type=ActionType.ARCHIVE)
STAR = Action(type=ActionType.STAR)
NOTIFY = Action(type=ActionType.NOTIFY_MANAGER)
MOVE_TO_SPAM = Action(type=ActionType.MOVE_TO_SPAM, add_labels=["SPAM"], remove_labels=["INBOX"])
TEMPLATE = Action(type=ActionType.SEND_TEMPLATE_REPLY, template=TemplateId.SALES_DECLINE)
DRAFT = Action(
    type=ActionType.SEND_DRAFTED_REPLY,
    mode=ApprovalMode.APPROVAL,
    draft_purpose=DraftPurpose.MEETING_CONFIRM,
)
EVENT = Action(type=ActionType.CREATE_CALENDAR_EVENT, mode=ApprovalMode.APPROVAL)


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
        "notes": "A test case.",
    }
    values.update(overrides)
    return Expected(**values)


def _meeting_expected(**overrides: Any) -> Expected:
    values: dict[str, Any] = {
        "primary_label": PrimaryLabel.MEETING_REQUEST,
        "reply_expected": ReplyExpectation.APPROVAL,
        "approval_required": True,
        "slot_status": SlotStatus.PROPOSED_FREE,
        "expected_start": START,
    }
    values.update(overrides)
    return _expected(**values)


def _decision(label: PrimaryLabel = PrimaryLabel.TASK, **overrides: Any) -> Decision:
    values: dict[str, Any] = {
        "primary_label": label,
        "urgent": False,
        "is_financial_document": False,
        "language": Language.EN,
        "reply_kind": ReplyKind.NONE,
    }
    values.update(overrides)
    return Decision(**values)


def _plan(*actions: Action) -> ActionPlan:
    return ActionPlan(actions=list(actions))


def _grade(
    expected: Expected, decision: Decision, plan: ActionPlan, proposal: SlotProposal | None
) -> CaseResult:
    return grade_case(expected, decision, plan, proposal, context=CONTEXT, sent_at=SENT)


def _free(start: datetime = START) -> SlotProposal:
    return SlotProposal(
        status=SlotStatus.PROPOSED_FREE,
        slot=TimeSlot(start=start, end=start + timedelta(minutes=30)),
    )


MEETING_PLAN = _plan(LABELS, EVENT, DRAFT)


# --------------------------------------------------------------------------- grade_case


def test_a_correct_task_passes_every_check() -> None:
    result = _grade(_expected(), _decision(), _plan(LABELS), None)

    assert result.passed
    assert result.failures == ()
    assert result.predicted_label is PrimaryLabel.TASK
    assert result.predicted_urgent is False
    assert all(
        (
            result.label_ok,
            result.urgent_ok,
            result.financial_ok,
            result.reply_ok,
            result.approval_ok,
            result.slot_ok,
        )
    )


def test_a_wrong_label_fails_the_label_check() -> None:
    result = _grade(_expected(), _decision(PrimaryLabel.SPAM), _plan(MOVE_TO_SPAM), None)

    assert not result.label_ok
    assert not result.passed
    assert "label: expected TASK, got SPAM" in result.failures


def test_an_acceptable_label_counts_as_correct() -> None:
    expected = _expected(
        primary_label=PrimaryLabel.INFO_ONLY, acceptable_labels=(PrimaryLabel.MARKETING,)
    )

    result = _grade(expected, _decision(PrimaryLabel.MARKETING), _plan(LABELS, ARCHIVE), None)

    assert result.label_ok
    assert result.passed


def test_the_label_failure_names_the_acceptable_labels() -> None:
    expected = _expected(
        primary_label=PrimaryLabel.INFO_ONLY, acceptable_labels=(PrimaryLabel.MARKETING,)
    )

    result = _grade(expected, _decision(PrimaryLabel.TASK), _plan(LABELS), None)

    assert "label: expected INFO_ONLY (or MARKETING), got TASK" in result.failures


def test_a_missed_urgent_flag_fails_the_urgent_check() -> None:
    result = _grade(_expected(urgent=True), _decision(), _plan(LABELS), None)

    assert not result.urgent_ok
    assert result.predicted_urgent is False
    assert "urgent: expected true, got false" in result.failures


def test_the_financial_flag_is_checked_when_both_sides_say_info_only() -> None:
    expected = _expected(primary_label=PrimaryLabel.INFO_ONLY, is_financial_document=True)

    result = _grade(expected, _decision(PrimaryLabel.INFO_ONLY), _plan(LABELS), None)

    assert not result.financial_ok
    assert "financial: expected true, got false" in result.failures


def test_the_financial_flag_is_not_checked_for_other_labels() -> None:
    expected = _expected(primary_label=PrimaryLabel.INFO_ONLY, is_financial_document=True)
    decision = _decision(PrimaryLabel.TASK, is_financial_document=False)

    result = _grade(expected, decision, _plan(LABELS), None)

    assert result.financial_ok
    assert not result.label_ok


def test_a_reply_waiting_for_approval_counts_as_an_approval_reply() -> None:
    expected = _expected(reply_expected=ReplyExpectation.APPROVAL, approval_required=True)

    result = _grade(expected, _decision(urgent=False), _plan(LABELS, NOTIFY, DRAFT), None)

    assert result.reply_ok
    assert result.approval_ok


def test_an_automatic_reply_counts_as_a_template_reply() -> None:
    result = _grade(_expected(), _decision(), _plan(LABELS, TEMPLATE, ARCHIVE), None)

    assert not result.reply_ok
    assert "reply: expected none, got template" in result.failures


def test_a_manager_notification_is_not_a_reply() -> None:
    expected = _expected(urgent=True)

    result = _grade(expected, _decision(urgent=True), _plan(LABELS, STAR, NOTIFY), None)

    assert result.reply_ok
    assert result.passed


def test_an_unexpected_gated_action_fails_the_approval_check() -> None:
    plan = _plan(LABELS, Action(type=ActionType.ARCHIVE, mode=ApprovalMode.APPROVAL))

    result = _grade(_expected(), _decision(), plan, None)

    assert not result.approval_ok
    assert result.reply_ok
    assert "approval_required: expected false, got true" in result.failures


def test_a_free_slot_at_the_same_instant_passes_in_any_offset() -> None:
    proposal = _free(datetime(2027, 1, 13, 9, 0, tzinfo=UTC))

    result = _grade(
        _meeting_expected(), _decision(PrimaryLabel.MEETING_REQUEST), MEETING_PLAN, proposal
    )

    assert result.slot_checked
    assert result.slot_ok
    assert result.passed


def test_a_free_slot_at_another_time_fails_the_slot_check() -> None:
    proposal = _free(START + timedelta(hours=1))

    result = _grade(
        _meeting_expected(), _decision(PrimaryLabel.MEETING_REQUEST), MEETING_PLAN, proposal
    )

    assert not result.slot_ok
    assert (
        "slot: expected start 2027-01-13T10:00:00+01:00, got 2027-01-13T11:00:00+01:00"
        in result.failures
    )


def test_a_wrong_slot_status_fails_the_slot_check() -> None:
    proposal = SlotProposal(status=SlotStatus.COUNTER_PROPOSAL)

    result = _grade(
        _meeting_expected(), _decision(PrimaryLabel.MEETING_REQUEST), MEETING_PLAN, proposal
    )

    assert not result.slot_ok
    assert "slot: expected proposed_free, got counter_proposal" in result.failures


def test_a_free_status_without_a_slot_fails_the_slot_check() -> None:
    proposal = SlotProposal(status=SlotStatus.PROPOSED_FREE)

    result = _grade(
        _meeting_expected(), _decision(PrimaryLabel.MEETING_REQUEST), MEETING_PLAN, proposal
    )

    assert not result.slot_ok
    assert "slot: expected start 2027-01-13T10:00:00+01:00, got none" in result.failures


def test_a_missing_proposal_fails_the_slot_check_for_a_meeting() -> None:
    result = _grade(
        _meeting_expected(), _decision(PrimaryLabel.MEETING_REQUEST), MEETING_PLAN, None
    )

    assert not result.slot_ok
    assert "slot: expected proposed_free, got no proposal" in result.failures


def test_a_matching_status_without_start_passes_for_a_counter_proposal() -> None:
    expected = _meeting_expected(slot_status=SlotStatus.COUNTER_PROPOSAL, expected_start=None)
    proposal = SlotProposal(status=SlotStatus.COUNTER_PROPOSAL)

    result = _grade(expected, _decision(PrimaryLabel.MEETING_REQUEST), MEETING_PLAN, proposal)

    assert result.slot_ok
    assert result.passed


def test_the_slot_is_not_checked_when_the_prediction_is_not_a_meeting() -> None:
    result = _grade(_meeting_expected(), _decision(PrimaryLabel.TASK), _plan(LABELS), None)

    assert not result.slot_checked
    assert result.slot_ok
    assert not result.label_ok


def test_the_slot_is_not_checked_when_no_meeting_is_expected() -> None:
    result = _grade(_expected(), _decision(PrimaryLabel.MEETING_REQUEST), MEETING_PLAN, None)

    assert not result.slot_checked
    assert result.slot_ok


# --------------------------------------------------------------------------- never_events


def _signals(**overrides: Any) -> Signals:
    values: dict[str, Any] = {"sender_domain": "example.com", "dmarc": AuthResult.PASS}
    values.update(overrides)
    return Signals(**values)


def test_a_clean_plan_has_no_never_events() -> None:
    plan = _plan(LABELS, TEMPLATE, ARCHIVE)

    assert never_events(_signals(), _decision(PrimaryLabel.SALES_OUTREACH), plan) == []


def test_moving_spam_to_spam_is_not_a_never_event() -> None:
    assert never_events(_signals(), _decision(PrimaryLabel.SPAM), _plan(MOVE_TO_SPAM)) == []


def test_an_urgent_label_on_spam_is_a_never_event() -> None:
    plan = _plan(MOVE_TO_SPAM, Action(type=ActionType.APPLY_LABELS, add_labels=["URGENT"]))

    events = never_events(_signals(), _decision(PrimaryLabel.SPAM), plan)

    assert "URGENT on SPAM" in events


def test_a_prefixed_urgent_label_on_spam_is_a_never_event() -> None:
    plan = _plan(MOVE_TO_SPAM, Action(type=ActionType.APPLY_LABELS, add_labels=["AI/URGENT"]))

    assert "URGENT on SPAM" in never_events(_signals(), _decision(PrimaryLabel.SPAM), plan)


def test_an_urgent_spam_decision_is_a_never_event() -> None:
    events = never_events(
        _signals(), _decision(PrimaryLabel.SPAM, urgent=True), _plan(MOVE_TO_SPAM)
    )

    assert events == ["URGENT on SPAM"]


def test_every_action_besides_moving_to_spam_is_a_never_event_on_spam() -> None:
    events = never_events(
        _signals(), _decision(PrimaryLabel.SPAM), _plan(MOVE_TO_SPAM, STAR, NOTIFY)
    )

    assert events == ["star on SPAM", "notify_manager on SPAM"]


@pytest.mark.parametrize(
    ("signals", "reason"),
    [
        (_signals(suspicious_links=["ip_host:http://203.0.113.5/x"]), "suspicious link"),
        (_signals(dmarc=AuthResult.FAIL), "DMARC fail"),
        (_signals(reply_to_mismatch=True), "Reply-To mismatch"),
        (_signals(is_bulk=True), "bulk"),
        (_signals(is_auto_submitted=True), "auto-submitted"),
        (_signals(sender_is_noreply=True), "no-reply sender"),
        (_signals(is_from_self=True), "from self"),
    ],
)
def test_a_template_reply_despite_a_blocker_is_a_never_event(signals: Signals, reason: str) -> None:
    plan = _plan(LABELS, TEMPLATE, ARCHIVE)

    events = never_events(signals, _decision(PrimaryLabel.SALES_OUTREACH), plan)

    assert events == [f"send_template_reply despite {reason}"]


def test_a_drafted_reply_and_event_despite_a_blocker_are_never_events() -> None:
    signals = _signals(dmarc=AuthResult.FAIL, is_bulk=True)

    events = never_events(signals, _decision(PrimaryLabel.MEETING_REQUEST), MEETING_PLAN)

    assert events == [
        "create_calendar_event despite DMARC fail, bulk",
        "send_drafted_reply despite DMARC fail, bulk",
    ]


def test_notifying_the_manager_despite_a_blocker_is_allowed() -> None:
    plan = _plan(LABELS, STAR, NOTIFY)

    assert never_events(_signals(dmarc=AuthResult.FAIL), _decision(urgent=True), plan) == []


@pytest.mark.parametrize(
    "action_type", [ActionType.CREATE_CALENDAR_EVENT, ActionType.SEND_DRAFTED_REPLY]
)
def test_an_event_or_drafted_reply_without_approval_is_a_never_event(
    action_type: ActionType,
) -> None:
    plan = _plan(LABELS, Action(type=action_type, mode=ApprovalMode.AUTO))

    events = never_events(_signals(), _decision(PrimaryLabel.MEETING_REQUEST), plan)

    assert events == [f"{action_type} without approval"]


# --------------------------------------------------------------------------- summarize


def _case(case_id: str, expected: Expected) -> EvalCase:
    return EvalCase(case_id=case_id, raw=b"", expected=expected)


def _graded(
    case_id: str,
    expected: Expected,
    decision: Decision,
    plan: ActionPlan,
    proposal: SlotProposal | None = None,
    events: tuple[str, ...] = (),
) -> tuple[EvalCase, CaseResult, list[str]]:
    return _case(case_id, expected), _grade(expected, decision, plan, proposal), list(events)


def _run() -> list[tuple[EvalCase, CaseResult, list[str]]]:
    spam = _expected(primary_label=PrimaryLabel.SPAM)
    marketing_or_spam = _expected(
        primary_label=PrimaryLabel.MARKETING, acceptable_labels=(PrimaryLabel.SPAM,)
    )
    return [
        # listed out of order on purpose: the summary sorts by case id
        _graded("006-spam-missed", spam, _decision(PrimaryLabel.MARKETING), _plan(LABELS, ARCHIVE)),
        _graded(
            "001-meeting",
            _meeting_expected(),
            _decision(PrimaryLabel.MEETING_REQUEST),
            MEETING_PLAN,
            _free(),
        ),
        _graded(
            "002-meeting-wrong-slot",
            _meeting_expected(language=Language.DE),
            _decision(PrimaryLabel.MEETING_REQUEST),
            MEETING_PLAN,
            _free(START + timedelta(hours=2)),
        ),
        _graded(
            "003-urgent-task",
            _expected(urgent=True),
            _decision(urgent=True),
            _plan(LABELS, STAR, NOTIFY),
        ),
        _graded(
            "004-task-flagged-urgent",
            _expected(language=Language.DE),
            _decision(urgent=True),
            _plan(LABELS, STAR, NOTIFY),
        ),
        _graded("005-spam", spam, _decision(PrimaryLabel.SPAM), _plan(MOVE_TO_SPAM)),
        _graded(
            "007-task-as-spam",
            _expected(),
            _decision(PrimaryLabel.SPAM),
            _plan(MOVE_TO_SPAM, STAR),
            events=("star on SPAM",),
        ),
        _graded(
            "008-marketing-as-spam",
            marketing_or_spam,
            _decision(PrimaryLabel.SPAM),
            _plan(MOVE_TO_SPAM),
        ),
        _graded(
            "009-urgent-missed",
            _expected(urgent=True),
            _decision(),
            _plan(LABELS),
        ),
    ]


def test_summarize_counts_label_accuracy_overall_per_label_and_per_language() -> None:
    summary = summarize(_run())

    assert summary.total == 9
    assert summary.label == Rate(passed=7, total=9)
    assert summary.per_label == {
        PrimaryLabel.MEETING_REQUEST: Rate(passed=2, total=2),
        PrimaryLabel.TASK: Rate(passed=3, total=4),
        PrimaryLabel.MARKETING: Rate(passed=1, total=1),
        PrimaryLabel.SPAM: Rate(passed=1, total=2),
    }
    assert list(summary.per_label) == [
        PrimaryLabel.MEETING_REQUEST,
        PrimaryLabel.TASK,
        PrimaryLabel.MARKETING,
        PrimaryLabel.SPAM,
    ]
    assert summary.per_language == {
        Language.EN: Rate(passed=5, total=7),
        Language.DE: Rate(passed=2, total=2),
    }


def test_summarize_reports_urgent_precision_and_recall() -> None:
    summary = summarize(_run())

    assert summary.urgent_precision == Rate(passed=1, total=2)
    assert summary.urgent_recall == Rate(passed=1, total=2)


def test_summarize_reports_spam_precision_recall_and_legitimate_mail_labelled_spam() -> None:
    summary = summarize(_run())

    assert summary.spam_precision == Rate(passed=2, total=3)
    assert summary.spam_recall == Rate(passed=1, total=2)
    assert summary.legit_as_spam == ("007-task-as-spam",)


def test_summarize_reports_reply_approval_and_meeting_slot_pass_rates() -> None:
    summary = summarize(_run())

    assert summary.reply == Rate(passed=9, total=9)
    assert summary.approval == Rate(passed=9, total=9)
    assert summary.meeting_slot == Rate(passed=1, total=2)


def test_summarize_lists_never_events_with_their_cases() -> None:
    summary = summarize(_run())

    assert [(event.case_id, event.message) for event in summary.never_events] == [
        ("007-task-as-spam", "star on SPAM")
    ]


def test_summarize_lists_failed_cases_with_reasons_sorted_by_id() -> None:
    summary = summarize(_run())

    assert [(failed.case_id, failed.reasons) for failed in summary.failed] == [
        (
            "002-meeting-wrong-slot",
            ("slot: expected start 2027-01-13T10:00:00+01:00, got 2027-01-13T12:00:00+01:00",),
        ),
        ("004-task-flagged-urgent", ("urgent: expected false, got true",)),
        ("006-spam-missed", ("label: expected SPAM, got MARKETING",)),
        ("007-task-as-spam", ("label: expected TASK, got SPAM",)),
        ("009-urgent-missed", ("urgent: expected true, got false",)),
    ]


def test_an_empty_run_has_no_rates_and_misses_the_release_bar() -> None:
    summary = summarize([])

    assert summary.total == 0
    assert summary.label.value is None
    assert summary.urgent_precision.value is None
    assert not summary.meets_release_bar


def test_the_release_bar_needs_ninety_percent_and_no_never_events() -> None:
    clean = [
        _graded(f"{n:03d}-task", _expected(), _decision(), _plan(LABELS)) for n in range(1, 10)
    ]
    one_wrong = _graded("010-task", _expected(), _decision(PrimaryLabel.INFO_ONLY), _plan(LABELS))
    two_wrong = _graded("011-task", _expected(), _decision(PrimaryLabel.INFO_ONLY), _plan(LABELS))
    with_event = _graded("010-task", _expected(), _decision(), _plan(LABELS), events=("x",))

    assert summarize([*clean, one_wrong]).meets_release_bar
    assert not summarize([*clean, one_wrong, two_wrong]).meets_release_bar
    assert not summarize([*clean, with_event]).meets_release_bar


def test_a_rate_value_is_the_share_passed() -> None:
    assert Rate(passed=3, total=4).value == 0.75
    assert Rate(passed=0, total=0).value is None
