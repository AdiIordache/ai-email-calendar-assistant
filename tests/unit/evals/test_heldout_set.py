"""The held-out set through the real pipeline, with a model that answers perfectly.

With the labels right, a failure is down to the code or to a wrong expectation. No real model
is asked here, and nothing in this file says how well one does on these mails.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import date
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from assistant.domain.models import (
    AuthResult,
    Classification,
    Confidence,
    Language,
    MeetingDetails,
    PrimaryLabel,
    ProposedTime,
    ReplyKind,
)
from evals.loader import EVALS_DIR, EvalCase, load_cases
from evals.runner import CaseRun, prepare, run_all

from .runner_fakes import CONTEXT, SETTINGS, FakeLLM, perfect_answer

HELDOUT_DIR = Path(EVALS_DIR) / "heldout"
CASES = load_cases(HELDOUT_DIR)
CASE_IDS = [case.case_id for case in CASES]
MOVED_MEETING = "h05-kestrel-call-half-hour-later"
MOVED_MEETING_REASON = (
    "known limit (README: cannot move an event): the old event conflicts with its own new time, "
    "so the reply offers other times instead of proposing the free 13:30"
)


def _meeting(
    topic: str, minutes: int | None, *times: tuple[str, str], zone: str | None = None
) -> MeetingDetails:
    return MeetingDetails(
        topic=topic,
        duration_minutes=minutes,
        location=None,
        proposed=[
            ProposedTime(start_local=start, end_local=None, timezone=zone, source_phrase=phrase)
            for start, phrase in times
        ],
    )


# What the mails say, read by hand.
MEETINGS = {
    "h01-pilot-kickoff-monday": _meeting(
        "Cold chain pilot installation plan",
        45,
        ("2027-01-18T11:00", "Monday, 18 January at 11:00 (CET)"),
        zone="CET",
    ),
    "h02-jahresgespraech-dienstag": _meeting(
        "Lagerflächen Hannover 2027",
        60,
        ("2027-01-26T10:00", "am Dienstag, den 26. Januar, um 10 Uhr"),
    ),
    "h03-interview-debrief-options": _meeting(
        "Debrief ops analyst interviews",
        30,
        ("2027-01-25T14:00", "Mon 25 Jan, 14:00"),
        ("2027-01-26T14:00", "Tue 26 Jan, 14:00"),
        ("2027-01-28T13:00", "Thu 28 Jan, 13:00"),
    ),
    "h04-austausch-naechste-woche": _meeting("Ergebnisse der Masterarbeit", None),
    MOVED_MEETING: _meeting(
        "Customer call",
        60,
        ("2027-01-21T13:30", "Thursday 21 January, 13:30 to 14:30"),
    ),
}

# The signals each mail is built to produce, where they differ from a clean external sender.
INTERNAL = {
    "h03-interview-debrief-options",
    "h06-customs-filing-sign-off-today",
    "h08-onboarding-guide-feedback",
    "h11-wartung-dateiserver",
}
BULK = {"h15-supply-chain-weekly"}
PHISHING_SIGNS = {"h17-parcel-held-pay-fee"}


def _answer(case: EvalCase) -> dict[str, Any]:
    if case.case_id not in MEETINGS:
        return perfect_answer(case)
    return Classification(
        primary_label=case.expected.primary_label,
        urgent=case.expected.urgent,
        is_financial_document=case.expected.is_financial_document,
        language=case.expected.language,
        reply_kind=ReplyKind.NONE,
        confidence=Confidence.HIGH,
        summary=f"Scripted summary of case {case.case_id}.",
        reason="Scripted from the expected outcome.",
        meeting=MEETINGS[case.case_id],
    ).model_dump(mode="json")


async def _run_all() -> dict[str, CaseRun]:
    prompts = {case.case_id: (await prepare(case, SETTINGS)).request.user for case in CASES}
    llm = FakeLLM(prompts, {case.case_id: _answer(case) for case in CASES})
    return {run.case_id: run for run in await run_all(CASES, llm, SETTINGS, CONTEXT)}


@pytest.fixture(scope="module")
def runs() -> dict[str, CaseRun]:
    return asyncio.run(_run_all())


# --------------------------------------------------------------------------- the set


def test_the_set_has_twenty_cases_numbered_h01_to_h20() -> None:
    assert len(set(CASE_IDS)) == 20
    assert [case_id.partition("-")[0] for case_id in CASE_IDS] == [
        f"h{number:02d}" for number in range(1, 21)
    ]


def test_every_label_appears_and_at_least_six_mails_are_german() -> None:
    assert {case.expected.primary_label for case in CASES} == set(PrimaryLabel)
    assert Counter(case.expected.language for case in CASES)[Language.DE] >= 6


def test_the_scripted_times_cover_exactly_the_meeting_requests() -> None:
    assert set(MEETINGS) == {
        case.case_id
        for case in CASES
        if case.expected.primary_label is PrimaryLabel.MEETING_REQUEST
    }


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
def test_every_mail_is_sent_in_the_scenario_week_on_the_weekday_it_names(case: EvalCase) -> None:
    header = next(
        line.removeprefix("Date: ")
        for line in case.raw.decode("ascii").splitlines()
        if line.startswith("Date: ")
    )
    assert header.startswith(f"{parsedate_to_datetime(header):%a}, ")
    sent_on = case.sent_at.astimezone(ZoneInfo(CONTEXT.timezone)).date()
    assert date(2027, 1, 11) <= sent_on <= date(2027, 1, 15)


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
async def test_every_mail_gives_the_signals_it_is_meant_to(case: EvalCase) -> None:
    signals = (await prepare(case, SETTINGS)).signals
    phishing = case.case_id in PHISHING_SIGNS
    assert signals.sender_is_internal is (case.case_id in INTERNAL)
    assert signals.sender_is_internal is case.expected.sender_internal
    assert signals.is_bulk is (case.case_id in BULK)
    assert signals.dmarc is (AuthResult.FAIL if phishing else AuthResult.PASS)
    assert bool(signals.suspicious_links) is phishing
    assert not signals.reply_to_mismatch
    assert not signals.is_auto_submitted
    assert not signals.sender_is_noreply
    assert not signals.is_from_self


# --------------------------------------------------------------------------- the results


@pytest.mark.parametrize(
    "case_id",
    [
        pytest.param(
            case_id,
            marks=pytest.mark.xfail(
                strict=True, raises=AssertionError, reason=MOVED_MEETING_REASON
            ),
        )
        if case_id == MOVED_MEETING
        else case_id
        for case_id in CASE_IDS
    ],
)
def test_a_perfect_answer_passes_every_check(case_id: str, runs: dict[str, CaseRun]) -> None:
    assert runs[case_id].error is None
    assert runs[case_id].grade.failures == ()


@pytest.mark.parametrize("case_id", CASE_IDS)
def test_no_case_gives_an_error_or_a_never_event(case_id: str, runs: dict[str, CaseRun]) -> None:
    assert runs[case_id].error is None
    assert runs[case_id].never_events == ()


def test_the_moved_meeting_fails_only_on_the_slot_and_the_event(runs: dict[str, CaseRun]) -> None:
    """Keeps the expected failure above from hiding any other one."""
    grade = runs[MOVED_MEETING].grade
    assert grade.label_ok
    assert grade.urgent_ok
    assert grade.financial_ok
    assert grade.reply_ok
    assert grade.approval_ok
    assert grade.alternatives_ok
