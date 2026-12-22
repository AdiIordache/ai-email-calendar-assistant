"""Fake model clients and results for the runner tests: no network, scripted answers."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from functools import cache
from pathlib import Path
from typing import Any

from assistant.domain.models import Classification, LLMRequest, LLMResponse, ModelUsage
from assistant.llm.prompts import PROMPT_VERSION
from evals.loader import EvalCase, load_cases, load_context
from evals.results_file import ResultsFile, RunResults
from evals.runner import prepare, run_all
from evals.scenario import eval_settings

from ..pipeline.eval_answers import scripted_classification

CONTEXT = load_context()
SETTINGS = eval_settings(CONTEXT)
MODEL = "fake-model-1"
DAY = date(2027, 2, 1)

type Reply = dict[str, Any] | BaseException


@cache
def all_cases() -> tuple[EvalCase, ...]:
    return tuple(load_cases())


def case(number: int) -> EvalCase:
    """The case whose id starts with this number."""
    return next(item for item in all_cases() if item.case_id.startswith(f"{number:03d}-"))


def cases(*numbers: int) -> list[EvalCase]:
    return [case(number) for number in numbers]


def perfect_answer(item: EvalCase) -> dict[str, Any]:
    return scripted_classification(item).model_dump(mode="json")


async def fake_llm(
    replies: dict[str, Reply] | None = None,
    draft: Callable[[LLMRequest], Reply] | None = None,
) -> FakeLLM:
    """A perfect model for the whole set, with other replies for the cases given."""
    prompts = {item.case_id: (await prepare(item, SETTINGS)).request.user for item in all_cases()}
    assert len(set(prompts.values())) == len(prompts)
    return FakeLLM(prompts, replies, draft)


def respond(
    request: LLMRequest, data: dict[str, Any], *, input_tokens: int = 100, output_tokens: int = 10
) -> LLMResponse:
    return LLMResponse(
        data=data,
        usage=ModelUsage(
            purpose=request.purpose,
            provider="fake",
            model=MODEL,
            prompt_version=request.prompt_version,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=7,
        ),
    )


class FakeLLM:
    """Answers each classification perfectly, except the cases given another reply.

    ``prompts`` maps a case id to the user text of its request, to tell the cases apart.
    """

    def __init__(
        self,
        prompts: dict[str, str],
        replies: dict[str, Reply] | None = None,
        draft: Callable[[LLMRequest], Reply] | None = None,
    ) -> None:
        self._case_of = {user: case_id for case_id, user in prompts.items()}
        self._replies = replies or {}
        self._draft = draft
        self.asked: list[str] = []
        self.drafts: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        if request.purpose == "draft":
            self.drafts.append(request)
            assert self._draft is not None, "unexpected draft request"
            reply = self._draft(request)
        else:
            case_id = self._case_of[request.user]
            self.asked.append(case_id)
            reply = self._replies.get(case_id) or _perfect(case_id)
        if isinstance(reply, BaseException):
            raise reply
        return respond(request, reply)


def _perfect(case_id: str) -> dict[str, Any]:
    item = next(item for item in all_cases() if item.case_id == case_id)
    return Classification.model_validate(perfect_answer(item)).model_dump(mode="json")


def new_results(path: Path) -> ResultsFile:
    results = RunResults(
        name="trial", provider="fake", model=MODEL, prompt_version=PROMPT_VERSION, date=DAY
    )
    return ResultsFile(path, results)


async def finished_results(
    path: Path, items: list[EvalCase], replies: dict[str, Reply] | None = None
) -> ResultsFile:
    file = new_results(path)
    llm = await fake_llm(replies)
    await run_all(items, llm, SETTINGS, CONTEXT, concurrency=1, on_result=file.add)
    return file
