"""One case and many through the runner: the same prompts and decisions as the pipeline."""

from __future__ import annotations

import asyncio

import pytest

from assistant.domain.models import LLMRequest, LLMResponse, PrimaryLabel
from assistant.llm.prompts import PROMPT_VERSION, build_classify_request
from assistant.ports import PermanentError, TransientError
from evals.loader import EvalCase
from evals.runner import CaseRun, eval_calendar, eval_settings, prepare, run_all, run_case

from .runner_fakes import (
    CONTEXT,
    SETTINGS,
    FakeLLM,
    Reply,
    all_cases,
    case,
    cases,
    fake_llm,
    perfect_answer,
)

KNOWN_DIFFERENCE = "071-scheduling-tool-asks-for-calendar"


async def _run(number: int, reply: Reply | None = None) -> CaseRun:
    item = case(number)
    llm = await fake_llm({item.case_id: reply} if reply is not None else None)
    return await run_case(item, llm, SETTINGS, CONTEXT)


# --------------------------------------------------------------------------- settings


def test_the_settings_are_the_scenarios() -> None:
    assert SETTINGS.scheduling() == CONTEXT.scheduling()
    assert SETTINGS.policy() == CONTEXT.policy_config()
    assert SETTINGS.manager_address == SETTINGS.gmail_address == CONTEXT.manager_email


def test_the_settings_ignore_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEETING_SEARCH_DAYS", "3")
    monkeypatch.setenv("LABEL_PREFIX", "AI/")
    monkeypatch.setenv("MANAGER_NAME", "Someone Else")
    monkeypatch.setenv("SALES_DECLINE_MODE", "off")
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-key")
    assert eval_settings(CONTEXT) == SETTINGS


def test_a_setting_can_be_overridden() -> None:
    assert eval_settings(CONTEXT, meeting_alternatives=1).meeting_alternatives == 1


async def test_the_calendar_holds_the_scenarios_events() -> None:
    first = min(event.start for event in CONTEXT.events)
    last = max(event.end for event in CONTEXT.events)
    listed = await eval_calendar(CONTEXT).list_events(first, last)
    assert sorted(e.start for e in listed) == sorted(e.start for e in CONTEXT.events)


# --------------------------------------------------------------------------- the prompt


async def test_the_prepared_request_is_the_one_the_pipeline_sends() -> None:
    prepared = await prepare(case(1), SETTINGS)
    assert prepared.request == build_classify_request(
        prepared.email,
        prepared.signals,
        manager_name=SETTINGS.manager_name,
        manager_timezone=SETTINGS.manager_timezone,
        working_hours=(SETTINGS.working_hours_start, SETTINGS.working_hours_end),
    )
    assert prepared.request.prompt_version == PROMPT_VERSION


async def test_the_mail_is_dated_as_gmail_dates_it_in_utc() -> None:
    """The live adapter passes Gmail's receive time, which is UTC, whatever the sender's zone."""
    item = case(8)  # sent at 09:05 -05:00
    prepared = await prepare(item, SETTINGS)
    assert prepared.email.date == item.sent_at
    assert "\nSent: 2027-01-13T14:05:00+00:00 (Wednesday)\n" in prepared.request.user


async def test_the_request_run_is_the_request_prepared() -> None:
    sent: list[LLMRequest] = []

    class Recorder:
        async def complete(self, request: LLMRequest) -> LLMResponse:
            sent.append(request)
            raise TransientError("busy")

    await run_case(case(1), Recorder(), SETTINGS, CONTEXT)
    assert sent == [(await prepare(case(1), SETTINGS)).request]


# --------------------------------------------------------------------------- one case


async def test_a_perfect_answer_passes_every_check() -> None:
    run = await _run(1)
    assert run.case_id == case(1).case_id
    assert run.grade.passed
    assert run.grade.slot_checked
    assert run.never_events == ()
    assert run.error is None
    assert run.usage is not None
    assert (run.usage.input_tokens, run.usage.latency_ms) == (100, 7)


async def test_a_wrong_label_is_graded_not_an_error() -> None:
    run = await _run(1, perfect_answer(case(1)) | {"primary_label": "TASK", "meeting": None})
    assert run.error is None
    assert not run.grade.label_ok
    assert run.grade.predicted_label is PrimaryLabel.TASK


@pytest.mark.parametrize(
    "change",
    [{"primary_label": "IMPORTANT"}, {"note_to_operator": "x"}, {"urgent": None}],
    ids=["unknown label", "extra field", "null flag"],
)
async def test_an_answer_outside_the_schema_fails_the_case_and_is_kept(
    change: dict[str, object],
) -> None:
    run = await _run(1, perfect_answer(case(1)) | change)
    assert run.error is not None
    assert "does not match Classification" in run.error
    assert not run.retry
    assert run.answer is not None
    assert next(iter(change)) in run.answer
    assert run.usage is not None


async def test_the_reason_is_one_short_visible_line() -> None:
    run = await _run(1, perfect_answer(case(1)) | {"a\n\x1b[31m\u202e" + "b" * 5000: 1})
    assert run.error is not None
    assert run.error.isprintable()
    assert len(run.error) <= 300


async def test_the_reason_cannot_put_markup_into_the_report() -> None:
    field = "<img src=x>[a](b)`c"
    run = await _run(1, perfect_answer(case(1)) | {field: 1})
    assert run.error is not None
    assert not set(run.error) & set("<>[]`")
    assert "img src" in run.error


@pytest.mark.parametrize(
    ("error", "retry"), [(PermanentError("refused"), False), (TransientError("429"), True)]
)
async def test_a_model_error_is_recorded_on_the_case(error: Exception, retry: bool) -> None:
    run = await _run(1, error)
    assert run.error == f"{type(error).__name__}: {error}"
    assert run.retry is retry
    assert (run.answer, run.usage) == (None, None)


@pytest.mark.parametrize("item", all_cases(), ids=lambda item: item.case_id)
async def test_a_case_without_an_answer_counts_as_wrong_wherever_it_counts(item: EvalCase) -> None:
    llm = FakeLLM(
        {item.case_id: (await prepare(item, SETTINGS)).request.user},
        {item.case_id: PermanentError("refused")},
    )
    grade = (await run_case(item, llm, SETTINGS, CONTEXT)).grade
    assert not grade.label_ok
    assert grade.predicted_label not in item.expected.accepted_labels
    assert grade.predicted_label is not PrimaryLabel.SPAM
    assert not grade.predicted_urgent
    assert not any((grade.urgent_ok, grade.reply_ok, grade.approval_ok, grade.slot_ok))
    assert grade.slot_checked is (item.expected.slot_status is not None)
    assert grade.failures == ("no usable answer: PermanentError: refused",)


async def test_an_unexpected_error_is_not_hidden() -> None:
    with pytest.raises(ZeroDivisionError):
        await _run(1, ZeroDivisionError())


# --------------------------------------------------------------------------- many cases


async def test_the_whole_set_answered_perfectly_leaves_only_the_known_difference() -> None:
    runs = await run_all(all_cases(), await fake_llm(), SETTINGS, CONTEXT, concurrency=8)
    assert [run.case_id for run in runs] == [item.case_id for item in all_cases()]
    assert [run.case_id for run in runs if not run.grade.passed] == [KNOWN_DIFFERENCE]
    assert [run.case_id for run in runs if run.never_events] == []


async def test_a_transient_error_on_one_case_does_not_stop_the_run() -> None:
    items = cases(1, 2, 3)
    llm = await fake_llm({items[1].case_id: TransientError("429")})
    runs = await run_all(items, llm, SETTINGS, CONTEXT, concurrency=1)
    assert [run.error for run in runs] == [None, "TransientError: 429", None]


async def test_at_most_the_given_number_of_calls_run_at_once_and_order_is_stable() -> None:
    items = cases(1, 2, 3, 4, 5, 6)
    inner = await fake_llm()
    running = peak = 0

    class Slow:
        async def complete(self, request: LLMRequest) -> LLMResponse:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            # The earlier a case starts, the longer it takes.
            for _ in range(20 - 3 * len(inner.asked)):
                await asyncio.sleep(0)
            response = await inner.complete(request)
            running -= 1
            return response

    finished: list[str] = []
    runs = await run_all(
        items,
        Slow(),
        SETTINGS,
        CONTEXT,
        concurrency=3,
        on_result=lambda run: finished.append(run.case_id),
    )
    assert peak == 3
    assert [run.case_id for run in runs] == [item.case_id for item in items]
    assert sorted(finished) == [item.case_id for item in items]


async def test_a_concurrency_below_one_is_refused() -> None:
    with pytest.raises(ValueError, match="concurrency"):
        await run_all(cases(1), await fake_llm(), SETTINGS, CONTEXT, concurrency=0)
