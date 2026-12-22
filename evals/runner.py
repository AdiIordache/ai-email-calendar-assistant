"""Run the eval set through the real decision pipeline against a model, and grade it.

A case goes through the same steps as a live email (parse, signals, classify, guardrails,
policy, slot finder); only the calendar is the scenario's and the clock is the mail's own
date. The answers come from any ``LLMClient``: a real one, or files (``evals.answer_files``).
Library code: no clock, no output, no files.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import unicodedata
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC

from pydantic import BaseModel, ConfigDict

from assistant.config import Settings
from assistant.domain.models import (
    ActionType,
    Classification,
    DraftPurpose,
    Email,
    LLMRequest,
    LLMResponse,
    ModelUsage,
    ReplyDraft,
    Signals,
)
from assistant.domain.templates import single_line
from assistant.llm.prompts import parse_classification
from assistant.mail.parse import parse_rfc822
from assistant.mail.signals import compute_signals
from assistant.pipeline import (
    Decided,
    Drafted,
    classify,
    decide,
    draft,
    drafted_reply,
    trim_email,
)
from assistant.ports import LLMClient, PermanentError, TransientError
from evals.budget import BudgetExceededError
from evals.grader import CaseResult, grade_case, never_events, ungraded
from evals.loader import EvalCase, EvalContext
from evals.scenario import eval_calendar
from evals.scenario import eval_settings as eval_settings  # the pipeline tests take it from here

MAX_REASON_CHARS = 300
# Look-alikes for the characters that would open a tag, a link or code in a Markdown report.
_NO_MARKUP = str.maketrans("<>[]`", "\u2039\u203a()'")
# The prompt asks for two to five sentences; the pipeline itself sets no limit.
MAX_DRAFT_CHARS = 2_000
_BLANK = "\u115f\u1160\u2800\u3164\uffa0"  # letters and symbols that render as nothing
DEFAULT_CONCURRENCY = 4  # model calls at once


# --------------------------------------------------------------------------- one case


class DraftRun(BaseModel):
    """The drafted reply of one case and what the checks in code found wrong with it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    answer: str | None = None
    usage: ModelUsage | None = None
    problems: tuple[str, ...] = ()
    error: str | None = None  # why there is no usable draft
    retry: bool = False

    @property
    def passed(self) -> bool:
        return self.error is None and not self.problems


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
    draft_purpose: DraftPurpose | None = None  # set when the plan holds a drafted reply
    draft: DraftRun | None = None  # the second stage, when it was run


@dataclass(frozen=True)
class Prepared:
    """One case up to the model call."""

    email: Email
    signals: Signals
    request: LLMRequest

    @property
    def request_sha256(self) -> str:
        return request_hash(self.request)


def request_hash(request: LLMRequest) -> str:
    """The same for the same prompt, schema and limits; different when any of them changed."""
    return hashlib.sha256(request.model_dump_json().encode()).hexdigest()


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
        internal_date=case.sent_at.astimezone(UTC),  # Gmail gives its receive time in UTC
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
        decided = await _decided(prepared, classified.classification, settings, context)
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
        draft_purpose=_draft_purpose(decided),
    )


async def _decided(
    prepared: Prepared, classification: Classification, settings: Settings, context: EvalContext
) -> Decided:
    """The decision at the moment the mail was sent, on the scenario's calendar."""
    return await decide(
        prepared.email,
        prepared.signals,
        classification,
        recently_auto_replied=False,
        calendar=eval_calendar(context),
        now=prepared.email.date,
        settings=settings,
    )


def _draft_purpose(decided: Decided) -> DraftPurpose | None:
    return next(
        (
            action.draft_purpose
            for action in decided.plan.actions
            if action.type is ActionType.SEND_DRAFTED_REPLY
        ),
        None,
    )


def _reason(error: Exception) -> str:
    """One visible, bounded line without markup: the message can quote field names that a
    model made up, and it ends up in a Markdown report."""
    line = single_line(f"{type(error).__name__}: {error}").translate(_NO_MARKUP)
    return line if len(line) <= MAX_REASON_CHARS else line[: MAX_REASON_CHARS - 1] + "\u2026"


# --------------------------------------------------------------------------- many cases


async def run_all(
    cases: Sequence[EvalCase],
    llm: LLMClient,
    settings: Settings,
    context: EvalContext,
    *,
    concurrency: int = DEFAULT_CONCURRENCY,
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
    """The results of ``work`` in the order of ``items``. After a BudgetExceededError no new
    item is started; the ones in progress finish before it is raised."""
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


# --------------------------------------------------------------------------- drafted replies


def drafts_to_do(runs: Iterable[CaseRun]) -> list[CaseRun]:
    """The cases whose plan holds a drafted reply that no model has written yet."""
    return [
        run
        for run in runs
        if run.draft_purpose is not None and (run.draft is None or run.draft.retry)
    ]


async def prepare_draft(
    case: EvalCase, run: CaseRun, settings: Settings, context: EvalContext
) -> LLMRequest:
    """The exact draft request the live system would send after this classification."""
    ask = await _draft_call(case, run, settings, context)
    return await _captured(ask)


async def run_draft(
    case: EvalCase, run: CaseRun, llm: LLMClient, settings: Settings, context: EvalContext
) -> CaseRun:
    """``run`` with the reply drafted by ``llm`` and checked; its grade does not change."""
    ask = await _draft_call(case, run, settings, context)
    recorder = _Recorder(llm)
    problems: list[str] = []
    reason, retry = None, False
    try:
        drafted = await ask(recorder)
        email = (await prepare(case, settings)).email
        problems = draft_problems(email, drafted.draft, settings)
    except (PermanentError, TransientError) as error:
        reason, retry = _reason(error), isinstance(error, TransientError)
    result = DraftRun(
        answer=recorder.answer,
        usage=recorder.usage,
        problems=tuple(problems),
        error=reason,
        retry=retry,
    )
    return run.model_copy(update={"draft": result})


async def run_drafts(
    cases: Sequence[EvalCase],
    runs: Sequence[CaseRun],
    llm: LLMClient,
    settings: Settings,
    context: EvalContext,
    *,
    concurrency: int = DEFAULT_CONCURRENCY,
    on_result: Callable[[CaseRun], None] | None = None,
) -> list[CaseRun]:
    """Draft the replies still missing in ``runs``; same rules as ``run_all``."""
    by_id = {case.case_id: case for case in cases}

    async def work(run: CaseRun) -> CaseRun:
        done = await run_draft(by_id[run.case_id], run, llm, settings, context)
        if on_result is not None:
            on_result(done)
        return done

    return await _in_parallel(drafts_to_do(runs), work, concurrency)


async def _draft_call(
    case: EvalCase, run: CaseRun, settings: Settings, context: EvalContext
) -> Callable[[LLMClient], Awaitable[Drafted]]:
    """The pipeline's draft step for ``run``, its decision rebuilt from the stored answer."""
    if run.answer is None or run.usage is None or run.draft_purpose is None:
        raise ValueError(f"{run.case_id} has no drafted reply in its plan")
    purpose = run.draft_purpose
    prepared = await prepare(case, settings)
    stored = LLMResponse(data=json.loads(run.answer), usage=run.usage)
    decided = await _decided(prepared, parse_classification(stored), settings, context)
    return lambda llm: draft(
        prepared.email, decided.decision, purpose, decided.proposal, llm=llm, settings=settings
    )


def draft_problems(email: Email, reply: ReplyDraft, settings: Settings) -> list[str]:
    """What is wrong with the text the manager would be shown and the sender would get."""
    body = drafted_reply(email, reply, settings=settings).body_text
    problems = []
    if not body.strip():
        problems.append("the body is empty")
    if any(mark in body.lower() for mark in ("http", "www.")):
        problems.append("the body holds a link")
    if any(_is_invisible(char) for char in body):
        problems.append("the body holds invisible characters")
    if len(body) > MAX_DRAFT_CHARS:
        problems.append(f"the body is longer than {MAX_DRAFT_CHARS} characters")
    return problems


def _is_invisible(char: str) -> bool:
    """The pipeline cleans the text by a rule of its own. This one is written apart from it on
    purpose, so that the two can disagree: do not share the code."""
    if char in "\n\t\u200d":  # the joiner is part of emoji sequences
        return False
    return unicodedata.category(char) in {"Cc", "Cf", "Co", "Cs", "Cn"} or char in _BLANK
