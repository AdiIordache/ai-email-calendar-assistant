"""The whole eval set through the real pipeline, with a model that answers perfectly.

With the labels right, whatever differs from the expected outcome is down to the code
(guardrails, policy, time resolution, slot finder) or to the expectation itself. Every
such difference is listed in KNOWN_DIFFERENCES with the reason; a new one fails the test.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest

from assistant.domain.models import Email, PrimaryLabel, Signals
from assistant.pipeline import Decided, classify, decide
from evals.grader import CaseResult, grade_case, never_events, summarize
from evals.loader import EvalCase, load_cases, load_context

from .eval_answers import MEETINGS, eval_calendar, eval_settings, scripted_classification
from .support import ScriptedLLM, answer, parse_raw, signals_for

CONTEXT = load_context()
SETTINGS = eval_settings(CONTEXT)

# case id -> the grader's failure messages, for differences that are understood.
KNOWN_DIFFERENCES: dict[str, tuple[str, ...]] = {}


@dataclass(frozen=True)
class Run:
    case: EvalCase
    email: Email
    signals: Signals
    decided: Decided
    calendar_reads: int


async def _run(case: EvalCase) -> Run:
    email = parse_raw(case.raw, message_id=f"gmail-{case.case_id}", thread_id=case.case_id)
    signals = signals_for(email, SETTINGS)
    llm = ScriptedLLM(answer(scripted_classification(case), "classify"))
    classified = await classify(email, signals, llm=llm, settings=SETTINGS)
    calendar = eval_calendar(CONTEXT)
    decided = await decide(
        email,
        signals,
        classified.classification,
        recently_auto_replied=False,
        calendar=calendar,
        now=email.date,
        settings=SETTINGS,
    )
    return Run(case, email, signals, decided, len(calendar.windows))


async def _run_all() -> list[Run]:
    return [await _run(case) for case in load_cases()]


@pytest.fixture(scope="module")
def runs() -> list[Run]:
    return asyncio.run(_run_all())


def _grade(run: Run) -> CaseResult:
    decided = run.decided
    return grade_case(run.case.expected, decided.decision, decided.plan, decided.proposal)


# --------------------------------------------------------------------------- the harness


def test_the_scripted_answers_cover_exactly_the_meeting_cases() -> None:
    meetings = {
        case.case_id
        for case in load_cases()
        if case.expected.primary_label is PrimaryLabel.MEETING_REQUEST
    }
    assert set(MEETINGS) == meetings


def test_the_settings_give_the_scenarios_working_week() -> None:
    assert SETTINGS.scheduling() == CONTEXT.scheduling()


# --------------------------------------------------------------------------- the results


def test_no_case_produces_a_never_event(runs: list[Run]) -> None:
    events = [
        f"{run.case.case_id}: {event}"
        for run in runs
        for event in never_events(run.signals, run.decided.decision, run.decided.plan)
    ]
    assert events == []


def test_only_the_known_differences_from_the_expectations_remain(runs: list[Run]) -> None:
    differences = {
        run.case.case_id: result.failures for run in runs if (result := _grade(run)).failures
    }
    assert differences == KNOWN_DIFFERENCES


def test_the_run_meets_the_release_bar(runs: list[Run]) -> None:
    summary = summarize([(run.case, _grade(run), []) for run in runs])

    assert summary.meets_release_bar
    assert summary.meeting_slot.passed == summary.meeting_slot.total


def test_the_calendar_is_read_once_per_slot_search_and_never_otherwise(runs: list[Run]) -> None:
    reads = {run.case.case_id: run.calendar_reads for run in runs}
    expected = {run.case.case_id: int(run.decided.proposal is not None) for run in runs}
    assert reads == expected
    searched = {run.case.case_id for run in runs if run.decided.proposal is not None}
    assert searched <= set(MEETINGS)
