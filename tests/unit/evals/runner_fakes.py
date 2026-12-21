"""Fake model clients for the runner tests: no network, answers scripted from the eval set."""

from __future__ import annotations

from collections.abc import Callable
from functools import cache
from typing import Any

from assistant.domain.models import Classification, LLMRequest, LLMResponse, ModelUsage
from evals.loader import EvalCase, load_cases, load_context
from evals.runner import eval_settings, prepare

from ..pipeline.eval_answers import scripted_classification

CONTEXT = load_context()
SETTINGS = eval_settings(CONTEXT)
MODEL = "fake-model-1"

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
