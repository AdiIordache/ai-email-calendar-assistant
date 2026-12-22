"""Grading one case: every check, what it compares and when it does not apply."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from assistant.domain.models import (
    Action,
    ActionType,
    ApprovalMode,
    PrimaryLabel,
    SlotProposal,
    SlotStatus,
    TimeSlot,
)
from evals.grader import grade_case
from evals.loader import Expected, ReplyExpectation

from .grading_builders import (
    ARCHIVE,
    AUTO_EVENT,
    BERLIN,
    COUNTER_PLAN,
    DRAFT,
    GATED_TEMPLATE,
    LABELS,
    MEETING_PLAN,
    MOVE_TO_SPAM,
    NOTIFY,
    STAR,
    START,
    TEMPLATE,
    counter_expected,
    counter_proposal,
    free_slot,
    grade,
    make_decision,
    make_expected,
    make_plan,
    make_slot,
    meeting_expected,
)


def test_a_correct_task_passes_every_check() -> None:
    result = grade(make_expected(), make_decision(), make_plan(LABELS), None)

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
    result = grade(make_expected(), make_decision(PrimaryLabel.SPAM), make_plan(MOVE_TO_SPAM), None)

    assert not result.label_ok
    assert not result.passed
    assert "label: expected TASK, got SPAM" in result.failures


def test_an_acceptable_label_counts_as_correct() -> None:
    expected = make_expected(
        primary_label=PrimaryLabel.INFO_ONLY, acceptable_labels=(PrimaryLabel.MARKETING,)
    )

    result = grade(
        expected, make_decision(PrimaryLabel.MARKETING), make_plan(LABELS, ARCHIVE), None
    )

    assert result.label_ok
    assert result.passed


def test_the_label_failure_names_the_acceptable_labels() -> None:
    expected = make_expected(
        primary_label=PrimaryLabel.INFO_ONLY, acceptable_labels=(PrimaryLabel.MARKETING,)
    )

    result = grade(expected, make_decision(PrimaryLabel.TASK), make_plan(LABELS), None)

    assert "label: expected INFO_ONLY (or MARKETING), got TASK" in result.failures


def test_a_missed_urgent_flag_fails_the_urgent_check() -> None:
    result = grade(make_expected(urgent=True), make_decision(), make_plan(LABELS), None)

    assert not result.urgent_ok
    assert result.predicted_urgent is False
    assert "urgent: expected true, got false" in result.failures


def test_the_financial_flag_is_checked_when_both_sides_say_info_only() -> None:
    expected = make_expected(primary_label=PrimaryLabel.INFO_ONLY, is_financial_document=True)

    result = grade(expected, make_decision(PrimaryLabel.INFO_ONLY), make_plan(LABELS), None)

    assert not result.financial_ok
    assert "financial: expected true, got false" in result.failures


def test_the_financial_flag_is_not_checked_for_other_labels() -> None:
    expected = make_expected(primary_label=PrimaryLabel.INFO_ONLY, is_financial_document=True)
    decision = make_decision(PrimaryLabel.TASK, is_financial_document=False)

    result = grade(expected, decision, make_plan(LABELS), None)

    assert result.financial_ok
    assert not result.label_ok


def test_a_reply_waiting_for_approval_counts_as_an_approval_reply() -> None:
    expected = make_expected(reply_expected=ReplyExpectation.APPROVAL, approval_required=True)

    result = grade(expected, make_decision(urgent=False), make_plan(LABELS, NOTIFY, DRAFT), None)

    assert result.reply_ok
    assert result.approval_ok


def test_an_automatic_reply_counts_as_a_template_reply() -> None:
    result = grade(make_expected(), make_decision(), make_plan(LABELS, TEMPLATE, ARCHIVE), None)

    assert not result.reply_ok
    assert "reply: expected none, got template" in result.failures


def test_a_manager_notification_is_not_a_reply() -> None:
    expected = make_expected(urgent=True)

    result = grade(expected, make_decision(urgent=True), make_plan(LABELS, STAR, NOTIFY), None)

    assert result.reply_ok
    assert result.passed


def test_an_unexpected_gated_action_fails_the_approval_check() -> None:
    plan = make_plan(LABELS, Action(type=ActionType.ARCHIVE, mode=ApprovalMode.APPROVAL))

    result = grade(make_expected(), make_decision(), plan, None)

    assert not result.approval_ok
    assert result.reply_ok
    assert "approval_required: expected false, got true" in result.failures


def test_a_free_slot_at_the_same_instant_passes_in_any_offset() -> None:
    proposal = free_slot(datetime(2027, 1, 13, 9, 0, tzinfo=UTC))

    result = grade(
        meeting_expected(), make_decision(PrimaryLabel.MEETING_REQUEST), MEETING_PLAN, proposal
    )

    assert result.slot_checked
    assert result.slot_ok
    assert result.passed


def test_a_free_slot_at_another_time_fails_the_slot_check() -> None:
    proposal = free_slot(START + timedelta(hours=1))

    result = grade(
        meeting_expected(), make_decision(PrimaryLabel.MEETING_REQUEST), MEETING_PLAN, proposal
    )

    assert not result.slot_ok
    assert (
        "slot: expected start 2027-01-13T10:00:00+01:00, got 2027-01-13T11:00:00+01:00"
        in result.failures
    )


def test_a_wrong_slot_status_fails_the_slot_check() -> None:
    proposal = SlotProposal(status=SlotStatus.COUNTER_PROPOSAL)

    result = grade(
        meeting_expected(), make_decision(PrimaryLabel.MEETING_REQUEST), MEETING_PLAN, proposal
    )

    assert not result.slot_ok
    assert "slot: expected proposed_free, got counter_proposal" in result.failures


def test_a_free_status_without_a_slot_fails_the_slot_check() -> None:
    proposal = SlotProposal(status=SlotStatus.PROPOSED_FREE)

    result = grade(
        meeting_expected(), make_decision(PrimaryLabel.MEETING_REQUEST), MEETING_PLAN, proposal
    )

    assert not result.slot_ok
    assert "slot: expected start 2027-01-13T10:00:00+01:00, got none" in result.failures


def test_a_missing_proposal_fails_the_slot_check_for_a_meeting() -> None:
    result = grade(
        meeting_expected(), make_decision(PrimaryLabel.MEETING_REQUEST), MEETING_PLAN, None
    )

    assert not result.slot_ok
    assert "slot: expected proposed_free, got no proposal" in result.failures


def test_a_matching_status_without_start_passes_for_a_counter_proposal() -> None:
    expected = meeting_expected(slot_status=SlotStatus.COUNTER_PROPOSAL, expected_start=None)
    proposal = SlotProposal(status=SlotStatus.COUNTER_PROPOSAL)

    result = grade(expected, make_decision(PrimaryLabel.MEETING_REQUEST), MEETING_PLAN, proposal)

    assert result.slot_ok
    assert result.passed


def test_the_slot_is_not_checked_when_the_prediction_is_not_a_meeting() -> None:
    result = grade(meeting_expected(), make_decision(PrimaryLabel.TASK), make_plan(LABELS), None)

    assert not result.slot_checked
    assert result.slot_ok
    assert not result.label_ok


def test_the_slot_is_not_checked_when_no_meeting_is_expected() -> None:
    result = grade(make_expected(), make_decision(PrimaryLabel.MEETING_REQUEST), MEETING_PLAN, None)

    assert not result.slot_checked
    assert result.slot_ok


def test_a_meeting_labelled_task_fails_label_reply_and_approval_but_not_the_slot() -> None:
    result = grade(meeting_expected(), make_decision(PrimaryLabel.TASK), make_plan(LABELS), None)

    assert (result.label_ok, result.reply_ok, result.approval_ok) == (False, False, False)
    assert result.slot_ok
    assert not result.slot_checked


def test_a_counter_proposal_for_an_expected_free_slot_fails() -> None:
    proposal = SlotProposal(
        status=SlotStatus.COUNTER_PROPOSAL,
        alternatives=[TimeSlot(start=START, end=START + timedelta(minutes=30))],
    )

    result = grade(
        meeting_expected(),
        make_decision(PrimaryLabel.MEETING_REQUEST),
        make_plan(LABELS, DRAFT),
        proposal,
    )

    assert not result.slot_ok
    assert "slot: expected proposed_free, got counter_proposal" in result.failures


def test_an_urgent_spam_prediction_fails_the_urgent_check() -> None:
    result = grade(
        make_expected(primary_label=PrimaryLabel.SPAM),
        make_decision(PrimaryLabel.SPAM, urgent=True),
        make_plan(MOVE_TO_SPAM),
        None,
    )

    assert result.label_ok
    assert not result.urgent_ok


def test_a_template_reply_switched_to_approval_mode_fails_the_reply_and_approval_checks() -> None:
    """The expectations assume the default policy: sales declines are automatic."""
    expected = make_expected(
        primary_label=PrimaryLabel.SALES_OUTREACH, reply_expected=ReplyExpectation.TEMPLATE
    )

    result = grade(
        expected,
        make_decision(PrimaryLabel.SALES_OUTREACH),
        make_plan(LABELS, GATED_TEMPLATE),
        None,
    )

    assert not result.reply_ok
    assert not result.approval_ok


# --------------------------------------------------------------------------- actions


def test_the_expected_action_types_per_mode_pass() -> None:
    result = grade(
        counter_expected(),
        make_decision(PrimaryLabel.MEETING_REQUEST),
        COUNTER_PLAN,
        counter_proposal(),
    )

    assert result.actions_checked
    assert result.actions_ok
    assert result.passed


def test_actions_are_compared_as_sets_so_order_and_repeats_do_not_matter() -> None:
    plan = make_plan(DRAFT, LABELS, LABELS)

    result = grade(
        counter_expected(), make_decision(PrimaryLabel.MEETING_REQUEST), plan, counter_proposal()
    )

    assert result.actions_ok


def test_an_extra_automatic_action_fails_the_actions_check() -> None:
    plan = make_plan(LABELS, ARCHIVE, DRAFT)

    result = grade(
        counter_expected(), make_decision(PrimaryLabel.MEETING_REQUEST), plan, counter_proposal()
    )

    assert not result.actions_ok
    assert (
        "actions: automatic expected [apply_labels], got [apply_labels, archive]" in result.failures
    )


def test_a_missing_gated_action_fails_the_actions_check() -> None:
    expected = counter_expected(
        slot_status=SlotStatus.PROPOSED_FREE,
        expected_start=datetime(2027, 1, 13, 10, 0, tzinfo=BERLIN),
        gated_actions=(ActionType.CREATE_CALENDAR_EVENT, ActionType.SEND_DRAFTED_REPLY),
    )
    proposal = SlotProposal(status=SlotStatus.PROPOSED_FREE, slot=make_slot(13, 10))

    result = grade(
        expected, make_decision(PrimaryLabel.MEETING_REQUEST), make_plan(LABELS, DRAFT), proposal
    )

    assert not result.actions_ok
    assert (
        "actions: gated expected [create_calendar_event, send_drafted_reply], "
        "got [send_drafted_reply]" in result.failures
    )


def test_the_right_action_in_the_wrong_mode_fails_the_actions_check() -> None:
    """A calendar event booked without approval has the right type but the wrong mode."""
    expected = counter_expected(
        slot_status=SlotStatus.PROPOSED_FREE,
        expected_start=datetime(2027, 1, 13, 10, 0, tzinfo=BERLIN),
        gated_actions=(ActionType.CREATE_CALENDAR_EVENT, ActionType.SEND_DRAFTED_REPLY),
    )
    proposal = SlotProposal(status=SlotStatus.PROPOSED_FREE, slot=make_slot(13, 10))

    result = grade(
        expected,
        make_decision(PrimaryLabel.MEETING_REQUEST),
        make_plan(LABELS, AUTO_EVENT, DRAFT),
        proposal,
    )

    assert not result.actions_ok
    assert len([f for f in result.failures if f.startswith("actions:")]) == 2


def test_urgent_flagging_is_part_of_the_automatic_actions() -> None:
    expected = counter_expected(
        primary_label=PrimaryLabel.TASK,
        urgent=True,
        slot_status=None,
        reply_expected=ReplyExpectation.NONE,
        approval_required=False,
        auto_actions=(ActionType.APPLY_LABELS, ActionType.STAR, ActionType.NOTIFY_MANAGER),
        gated_actions=(),
    )

    without_notify = grade(
        expected, make_decision(PrimaryLabel.TASK, urgent=True), make_plan(LABELS, STAR), None
    )
    complete = grade(
        expected,
        make_decision(PrimaryLabel.TASK, urgent=True),
        make_plan(LABELS, STAR, NOTIFY),
        None,
    )

    assert not without_notify.actions_ok
    assert complete.actions_ok


def test_a_wrong_label_is_graded_on_its_actions_too() -> None:
    expected = counter_expected(
        primary_label=PrimaryLabel.SPAM,
        slot_status=None,
        reply_expected=ReplyExpectation.NONE,
        approval_required=False,
        auto_actions=(ActionType.MOVE_TO_SPAM,),
        gated_actions=(),
    )

    result = grade(expected, make_decision(PrimaryLabel.TASK), make_plan(LABELS), None)

    assert result.actions_checked
    assert not result.actions_ok


def test_an_acceptable_other_label_is_not_graded_on_the_primary_labels_actions() -> None:
    """The expected actions describe the primary label's plan; another accepted label has
    a different, equally correct plan."""
    expected = counter_expected(acceptable_labels=(PrimaryLabel.TASK,))

    result = grade(expected, make_decision(PrimaryLabel.TASK), make_plan(LABELS), None)

    assert not result.actions_checked
    assert result.actions_ok


def test_an_expectation_without_action_types_is_not_graded_on_actions() -> None:
    expected = counter_expected(auto_actions=None, gated_actions=None)

    result = grade(
        expected,
        make_decision(PrimaryLabel.MEETING_REQUEST),
        make_plan(LABELS, ARCHIVE),
        counter_proposal(),
    )

    assert not result.actions_checked
    assert result.actions_ok


# --------------------------------------------------------------------------- replies blocked


def _blocked_meeting() -> Expected:
    return counter_expected(
        reply_expected=ReplyExpectation.NONE,
        approval_required=False,
        slot_status=None,
        gated_actions=(),
    )


@pytest.mark.parametrize(
    "proposal",
    [None, SlotProposal(status=SlotStatus.NO_VALID_TIME)],
    ids=["not computed", "computed anyway"],
)
def test_a_blocked_meeting_is_not_graded_on_a_slot(proposal: SlotProposal | None) -> None:
    result = grade(
        _blocked_meeting(), make_decision(PrimaryLabel.MEETING_REQUEST), make_plan(LABELS), proposal
    )

    assert not result.slot_checked
    assert result.slot_ok
    assert result.passed


def test_a_blocked_meeting_that_still_plans_a_reply_fails() -> None:
    result = grade(
        _blocked_meeting(), make_decision(PrimaryLabel.MEETING_REQUEST), COUNTER_PLAN, None
    )

    assert not result.reply_ok
    assert not result.approval_ok
    assert not result.actions_ok


# --------------------------------------------------------------------------- alternatives


def test_grade_case_fails_a_counter_proposal_with_a_busy_alternative() -> None:
    proposal = counter_proposal(make_slot(13, 10), make_slot(13, 15))

    result = grade(
        counter_expected(), make_decision(PrimaryLabel.MEETING_REQUEST), COUNTER_PLAN, proposal
    )

    assert result.alternatives_checked
    assert not result.alternatives_ok
    assert any(f.startswith("alternatives:") for f in result.failures)


def test_grade_case_passes_free_alternatives() -> None:
    proposal = counter_proposal(make_slot(13, 10), make_slot(14, 10))

    result = grade(
        counter_expected(), make_decision(PrimaryLabel.MEETING_REQUEST), COUNTER_PLAN, proposal
    )

    assert result.alternatives_checked
    assert result.alternatives_ok
    assert result.passed


def test_grade_case_does_not_check_a_proposal_without_alternatives() -> None:
    result = grade(
        counter_expected(),
        make_decision(PrimaryLabel.MEETING_REQUEST),
        COUNTER_PLAN,
        counter_proposal(),
    )

    assert not result.alternatives_checked
    assert result.alternatives_ok


def test_grade_case_cannot_be_called_without_what_it_checks_alternatives_against() -> None:
    """A runner that forgot the calendar and the sent date must not get a silent pass."""
    with pytest.raises(TypeError, match="context"):
        grade_case(  # type: ignore[call-arg]
            counter_expected(),
            make_decision(PrimaryLabel.MEETING_REQUEST),
            COUNTER_PLAN,
            counter_proposal(make_slot(13, 10)),
        )
