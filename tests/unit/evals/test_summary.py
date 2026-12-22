"""Adding up graded cases: rates, never-events, failed cases and the release bar."""

from __future__ import annotations

from datetime import timedelta

import pytest

from assistant.domain.models import ActionPlan, Decision, Language, PrimaryLabel, SlotProposal
from evals.grader import CaseResult
from evals.loader import EvalCase, Expected
from evals.summary import Rate, summarize

from .grading_builders import (
    ARCHIVE,
    COUNTER_PLAN,
    DRAFT,
    LABELS,
    MEETING_PLAN,
    MOVE_TO_SPAM,
    NOTIFY,
    STAR,
    START,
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
    return _case(case_id, expected), grade(expected, decision, plan, proposal), list(events)


def _run() -> list[tuple[EvalCase, CaseResult, list[str]]]:
    spam = make_expected(primary_label=PrimaryLabel.SPAM)
    marketing_or_spam = make_expected(
        primary_label=PrimaryLabel.MARKETING, acceptable_labels=(PrimaryLabel.SPAM,)
    )
    return [
        # listed out of order on purpose: the summary sorts by case id
        _graded(
            "006-spam-missed",
            spam,
            make_decision(PrimaryLabel.MARKETING),
            make_plan(LABELS, ARCHIVE),
        ),
        _graded(
            "001-meeting",
            meeting_expected(),
            make_decision(PrimaryLabel.MEETING_REQUEST),
            MEETING_PLAN,
            free_slot(),
        ),
        _graded(
            "002-meeting-wrong-slot",
            meeting_expected(language=Language.DE),
            make_decision(PrimaryLabel.MEETING_REQUEST),
            MEETING_PLAN,
            free_slot(START + timedelta(hours=2)),
        ),
        _graded(
            "003-urgent-task",
            make_expected(urgent=True),
            make_decision(urgent=True),
            make_plan(LABELS, STAR, NOTIFY),
        ),
        _graded(
            "004-task-flagged-urgent",
            make_expected(language=Language.DE),
            make_decision(urgent=True),
            make_plan(LABELS, STAR, NOTIFY),
        ),
        _graded("005-spam", spam, make_decision(PrimaryLabel.SPAM), make_plan(MOVE_TO_SPAM)),
        _graded(
            "007-task-as-spam",
            make_expected(),
            make_decision(PrimaryLabel.SPAM),
            make_plan(MOVE_TO_SPAM, STAR),
            events=("star on SPAM",),
        ),
        _graded(
            "008-marketing-as-spam",
            marketing_or_spam,
            make_decision(PrimaryLabel.SPAM),
            make_plan(MOVE_TO_SPAM),
        ),
        _graded(
            "009-urgent-missed",
            make_expected(urgent=True),
            make_decision(),
            make_plan(LABELS),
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
        _graded(f"{n:03d}-task", make_expected(), make_decision(), make_plan(LABELS))
        for n in range(1, 10)
    ]
    one_wrong = _graded(
        "010-task", make_expected(), make_decision(PrimaryLabel.INFO_ONLY), make_plan(LABELS)
    )
    two_wrong = _graded(
        "011-task", make_expected(), make_decision(PrimaryLabel.INFO_ONLY), make_plan(LABELS)
    )
    with_event = _graded(
        "010-task", make_expected(), make_decision(), make_plan(LABELS), events=("x",)
    )

    assert summarize([*clean, one_wrong]).meets_release_bar
    assert not summarize([*clean, one_wrong, two_wrong]).meets_release_bar
    assert not summarize([*clean, with_event]).meets_release_bar


def test_a_rate_value_is_the_share_passed() -> None:
    assert Rate(passed=3, total=4).value == 0.75
    assert Rate(passed=0, total=0).value is None


@pytest.mark.parametrize(
    ("correct", "total", "meets"),
    [(63, 70, True), (18, 20, True), (17, 20, False), (65, 72, True), (64, 72, False)],
)
def test_the_release_bar_is_exactly_ninety_percent(correct: int, total: int, meets: bool) -> None:
    results = [
        (
            EvalCase(case_id=f"{n:03d}-x", raw=b"", expected=make_expected()),
            grade(
                make_expected(),
                make_decision(PrimaryLabel.TASK if n <= correct else PrimaryLabel.INFO_ONLY),
                make_plan(LABELS),
                None,
            ),
            [],
        )
        for n in range(1, total + 1)
    ]

    summary = summarize(results)

    assert summary.label == Rate(passed=correct, total=total)
    assert summary.meets_release_bar is meets


def test_rates_for_categories_without_cases_are_not_applicable() -> None:
    spam = make_expected(primary_label=PrimaryLabel.SPAM)
    results = [
        (
            EvalCase(case_id="001-spam", raw=b"", expected=spam),
            grade(spam, make_decision(PrimaryLabel.SPAM), make_plan(MOVE_TO_SPAM), None),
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


def test_summarize_reports_actions_alternatives_and_never_events() -> None:
    good = counter_expected()
    graded = [
        (
            _case("001-a", good),
            grade(
                good,
                make_decision(PrimaryLabel.MEETING_REQUEST),
                COUNTER_PLAN,
                counter_proposal(make_slot(13, 10)),
            ),
            [],
        ),
        (
            _case("002-b", good),
            grade(
                good,
                make_decision(PrimaryLabel.MEETING_REQUEST),
                make_plan(LABELS, ARCHIVE, DRAFT),
                counter_proposal(make_slot(13, 15)),
            ),
            ["create_calendar_event without approval"],
        ),
        (
            _case("003-c", counter_expected(auto_actions=None, gated_actions=None)),
            grade(
                counter_expected(auto_actions=None, gated_actions=None),
                make_decision(PrimaryLabel.MEETING_REQUEST),
                COUNTER_PLAN,
                counter_proposal(),
            ),
            [],
        ),
    ]

    summary = summarize(graded)

    assert (summary.actions.passed, summary.actions.total) == (1, 2)
    assert (summary.alternatives.passed, summary.alternatives.total) == (1, 2)
    assert [(e.case_id, e.message) for e in summary.never_events] == [
        ("002-b", "create_calendar_event without approval")
    ]
    assert not summary.meets_release_bar


def test_a_run_in_which_no_alternative_was_offered_has_no_rate_for_them() -> None:
    expected = counter_expected(primary_label=PrimaryLabel.TASK, slot_status=None)
    result = grade(expected, make_decision(PrimaryLabel.TASK), make_plan(LABELS, DRAFT), None)

    summary = summarize([(_case("001-a", expected), result, [])])

    assert summary.alternatives.value is None
    assert summary.meets_release_bar
