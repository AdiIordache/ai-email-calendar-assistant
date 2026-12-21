"""Run the eval set through the real decision pipeline against a model, and grade it.

A case goes through the same steps as a live email (parse, signals, classify, guardrails,
policy, slot finder); only the calendar is the scenario's and the clock is the mail's own
date. The answers come from any ``LLMClient``, or from files written by other processes for
prompts exported here. Library code: no clock, no output, files only at the paths given.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict

from assistant.config import Settings
from assistant.domain.models import (
    Email,
    LLMRequest,
    LLMResponse,
    ModelUsage,
    PrimaryLabel,
    Signals,
)
from assistant.domain.templates import single_line
from assistant.google.fake_calendar import FakeCalendar
from assistant.mail.parse import parse_rfc822
from assistant.mail.signals import compute_signals
from assistant.pipeline import classify, decide, trim_email
from assistant.ports import LLMClient, PermanentError, TransientError
from evals.grader import CaseResult, grade_case, never_events
from evals.loader import EvalCase, EvalContext, Expected

MAX_REASON_CHARS = 300


class BudgetExceededError(Exception):
    """A cap on tokens or money was passed: no further call may be made."""


# --------------------------------------------------------------------------- scenario


def eval_settings(context: EvalContext, **overrides: Any) -> Settings:
    """Settings for the scenario: the manager's own address is the assistant's inbox.

    Every setting is given a value, so neither the environment nor a .env file can change
    a prompt or a grade.
    """
    defaults = {
        name: field.get_default(call_default_factory=True)
        for name, field in Settings.model_fields.items()
    }
    scenario: dict[str, Any] = {
        "gmail_address": context.manager_email,
        "manager_email": context.manager_email,
        "manager_name": context.manager_name,
        "manager_timezone": context.timezone,
        "working_hours_start": context.working_hours_start,
        "working_hours_end": context.working_hours_end,
        "working_days": ",".join(str(day) for day in context.working_days),
        "default_meeting_minutes": context.default_meeting_minutes,
        "internal_domains": ",".join(context.internal_domains),
        **context.policy.model_dump(),
    }
    return Settings(_env_file=None, **(defaults | scenario | overrides))


def eval_calendar(context: EvalContext) -> FakeCalendar:
    """An in-memory calendar holding the scenario's events."""
    calendar = FakeCalendar()
    for event in context.events:
        calendar.add_busy(event.start, event.end, event.summary, event.transparent, event.all_day)
    return calendar


# --------------------------------------------------------------------------- one case


class CaseRun(BaseModel):
    """What one case produced: the raw answer, what it cost and how it was graded."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str
    request_sha256: str  # of the exact request, to notice a changed prompt or case
    answer: str | None = None  # the model's JSON as text, also when it was not usable
    usage: ModelUsage | None = None
    grade: CaseResult
    never_events: tuple[str, ...] = ()
    error: str | None = None  # why there is no usable answer
    retry: bool = False  # the error was a passing one: a resumed run asks again


@dataclass(frozen=True)
class Prepared:
    """One case up to the model call."""

    email: Email
    signals: Signals
    request: LLMRequest

    @property
    def request_sha256(self) -> str:
        return hashlib.sha256(self.request.model_dump_json().encode()).hexdigest()


class _RequestCaptured(Exception):
    """Raised instead of answering, once the request has been recorded."""


class _Capture:
    """An ``LLMClient`` that keeps the request and never answers.

    The pipeline builds and sends a request in one function. Going through it, rather than
    calling the prompt builder here, keeps an exported prompt identical to a live one.
    """

    request: LLMRequest | None = None

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.request = request
        raise _RequestCaptured


async def _captured(call: Callable[[LLMClient], Awaitable[object]]) -> LLMRequest:
    capture = _Capture()
    with contextlib.suppress(_RequestCaptured):
        await call(capture)
    if capture.request is None:
        raise RuntimeError("the pipeline made no model call")
    return capture.request


class _Recorder:
    """Passes calls on and keeps the last response, so an unusable answer is not lost."""

    def __init__(self, llm: LLMClient) -> None:
        self._llm = llm
        self.response: LLMResponse | None = None

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.response = await self._llm.complete(request)
        return self.response

    @property
    def answer(self) -> str | None:
        return None if self.response is None else json.dumps(self.response.data)

    @property
    def usage(self) -> ModelUsage | None:
        return None if self.response is None else self.response.usage


async def prepare(case: EvalCase, settings: Settings) -> Prepared:
    """Parse the mail, check it, and build the exact request the live system would send."""
    full = parse_rfc822(
        case.raw,
        message_id=f"gmail-{case.case_id}",
        thread_id=case.case_id,
        label_ids=["INBOX"],
        internal_date=case.sent_at,
    )
    signals = compute_signals(
        full, internal_domains=settings.internal_domain_list, own_address=settings.gmail_address
    )
    email = trim_email(full)  # the copy that travels through the workflow
    request = await _captured(lambda llm: classify(email, signals, llm=llm, settings=settings))
    return Prepared(email=email, signals=signals, request=request)


async def run_case(
    case: EvalCase, llm: LLMClient, settings: Settings, context: EvalContext
) -> CaseRun:
    """Classify with ``llm``, decide against the scenario's calendar, grade.

    A model error or an unusable answer is recorded on the case; any other exception is a
    bug and propagates.
    """
    prepared = await prepare(case, settings)
    email, signals = prepared.email, prepared.signals
    recorder = _Recorder(llm)
    try:
        classified = await classify(email, signals, llm=recorder, settings=settings)
        decided = await decide(
            email,
            signals,
            classified.classification,
            recently_auto_replied=False,
            calendar=eval_calendar(context),
            now=email.date,
            settings=settings,
        )
    except (PermanentError, TransientError) as error:
        reason = _reason(error)
        return CaseRun(
            case_id=case.case_id,
            request_sha256=prepared.request_sha256,
            answer=recorder.answer,
            usage=recorder.usage,
            grade=ungraded(case.expected, f"no usable answer: {reason}"),
            error=reason,
            retry=isinstance(error, TransientError),
        )
    return CaseRun(
        case_id=case.case_id,
        request_sha256=prepared.request_sha256,
        answer=recorder.answer,
        usage=recorder.usage,
        grade=grade_case(
            case.expected,
            decided.decision,
            decided.plan,
            decided.proposal,
            context=context,
            sent_at=case.sent_at,
        ),
        never_events=tuple(never_events(signals, decided.decision, decided.plan)),
    )


def ungraded(expected: Expected, reason: str) -> CaseResult:
    """The result of a case without a decision: wrong in every check that applies to it.

    Leaving such cases out would let a model that fails to answer look better. The
    predicted label is a stand-in that is wrong for the case and never SPAM, so the case
    is a miss for its own label and no false alarm for another.
    """
    stand_in = next(
        label
        for label in PrimaryLabel
        if label not in expected.accepted_labels and label is not PrimaryLabel.SPAM
    )
    return CaseResult(
        predicted_label=stand_in,
        predicted_urgent=False,
        label_ok=False,
        urgent_ok=False,
        financial_ok=False,
        reply_ok=False,
        approval_ok=False,
        slot_ok=False,
        slot_checked=expected.slot_status is not None,
        actions_ok=False,
        actions_checked=expected.auto_actions is not None,
        failures=(reason,),
    )


def _reason(error: Exception) -> str:
    """One visible, bounded line: the message can quote field names a model made up."""
    line = single_line(f"{type(error).__name__}: {error}")
    return line if len(line) <= MAX_REASON_CHARS else line[: MAX_REASON_CHARS - 1] + "\u2026"


# --------------------------------------------------------------------------- many cases


async def run_all(
    cases: Sequence[EvalCase],
    llm: LLMClient,
    settings: Settings,
    context: EvalContext,
    *,
    concurrency: int = 4,
    on_result: Callable[[CaseRun], None] | None = None,
) -> list[CaseRun]:
    """Run ``cases`` with at most ``concurrency`` at once; the result keeps their order.

    ``on_result`` is called as each case finishes. When the budget runs out, the cases
    already being answered finish first, then BudgetExceededError is raised.
    """

    async def work(case: EvalCase) -> CaseRun:
        run = await run_case(case, llm, settings, context)
        if on_result is not None:
            on_result(run)
        return run

    return await _in_parallel(cases, work, concurrency)


async def _in_parallel[T, R](
    items: Sequence[T], work: Callable[[T], Awaitable[R]], concurrency: int
) -> list[R]:
    if concurrency < 1:
        raise ValueError(f"concurrency must be at least 1, got {concurrency}")
    results: dict[int, R] = {}
    stopped: list[BudgetExceededError] = []
    queue = iter(enumerate(items))

    async def worker() -> None:
        for index, item in queue:
            try:
                results[index] = await work(item)
            except BudgetExceededError as error:
                stopped.append(error)
            if stopped:
                return

    await asyncio.gather(*(worker() for _ in range(concurrency)))
    if stopped:
        raise stopped[0]
    return [results[index] for index in sorted(results)]
