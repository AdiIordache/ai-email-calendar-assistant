"""LLMClient over OpenAI or Azure OpenAI Chat Completions with strict ``json_schema`` output.

Chat Completions is the common path: Azure supports it on the v1 endpoint and, with a dated
api-version, from 2024-10-21 (structured output and ``max_completion_tokens``, which is always
sent, are both in it). For Azure, ``model`` is the deployment name. No
sampling parameters are sent. Retries belong to Temporal, so the SDK client must be built with
``max_retries=0`` (the factory does this).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import openai
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletion

from assistant.domain.models import LLMRequest, LLMResponse, ModelUsage
from assistant.llm.adapter_rules import output_token_ceiling, parse_json_object
from assistant.llm.errors import provider_text, status_error
from assistant.ports import (
    ContentRefusedError,
    EndpointProblem,
    PermanentError,
    TransientError,
)

# 429 codes (or types) that mean the money or quota is used up, not a passing rate limit.
QUOTA_CODES = frozenset(
    {
        "insufficient_quota",
        "billing_hard_limit_reached",
        "credit_balance_exhausted",
        "organization_spend_limit_exceeded",
        "project_spend_limit_exceeded",
        "api_key_spend_limit_exceeded",
        "organization_usage_limit_exceeded",
    }
)
# Azure answers a prompt its content filter blocks with 400, code content_filter.
AZURE_FILTER_CODE = "content_filter"
AZURE_FILTER_INNER_CODE = "ResponsibleAIPolicyViolation"


class OpenAILLMClient:
    """One Chat Completions call per request; ``provider_name`` is reported in the usage."""

    def __init__(
        self,
        client: AsyncOpenAI,
        model: str,
        provider_name: str,
        *,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._client = client
        self._model = model
        self._provider = provider_name
        self._clock = clock

    async def complete(self, request: LLMRequest) -> LLMResponse:
        provider = self._provider
        started = self._clock()
        try:
            completion = await self._client.chat.completions.create(
                model=self._model,
                messages=[
                    {"role": "system", "content": request.system},
                    {"role": "user", "content": request.user},
                ],
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": request.schema_name,
                        "schema": request.json_schema,
                        "strict": True,
                    },
                },
                max_completion_tokens=output_token_ceiling(request.max_output_tokens),
            )
        except openai.APIConnectionError as exc:  # timeouts included
            raise TransientError(
                f"{provider}: {type(exc).__name__}: {provider_text(exc.message)}"
            ) from exc
        except openai.APIStatusError as exc:
            raise status_error(
                provider,
                exc.status_code,
                exc.message,
                exc.response.headers,
                problem=_problem(exc),
                refused=_filtered(exc),
            ) from exc
        except openai.OpenAIError as exc:
            raise PermanentError(f"{provider}: {type(exc).__name__}: {provider_text(exc)}") from exc
        latency_ms = round((self._clock() - started) * 1000)

        data = _answer(completion, provider)
        usage = completion.usage
        return LLMResponse(
            data=data,
            usage=ModelUsage(
                purpose=request.purpose,
                provider=provider,
                model=completion.model or self._model,
                prompt_version=request.prompt_version,
                input_tokens=usage.prompt_tokens if usage else 0,
                output_tokens=usage.completion_tokens if usage else 0,
                latency_ms=latency_ms,
            ),
        )


def _problem(exc: openai.APIStatusError) -> EndpointProblem | None:
    """An exhausted quota or spend limit, which only a person can lift."""
    if exc.status_code == 429 and (exc.code in QUOTA_CODES or exc.type in QUOTA_CODES):
        return EndpointProblem.QUOTA_EXHAUSTED
    return None


def _filtered(exc: openai.APIStatusError) -> bool:
    """Whether Azure's content filter blocked the prompt."""
    if exc.status_code != 400:
        return False
    inner = exc.body.get("innererror") if isinstance(exc.body, dict) else None
    inner_code = inner.get("code") if isinstance(inner, dict) else None
    return exc.code == AZURE_FILTER_CODE or inner_code == AZURE_FILTER_INNER_CODE


def _answer(completion: ChatCompletion, provider: str) -> dict[str, Any]:
    """The JSON answer; only a completion that stopped normally is parsed."""
    if not completion.choices:
        raise PermanentError(f"{provider}: the answer has no choices")
    choice = completion.choices[0]
    if choice.message.refusal:
        raise ContentRefusedError(f"{provider}: the model refused to answer")
    match choice.finish_reason:
        case "stop":
            pass
        case "length":
            raise PermanentError(f"{provider}: the answer was truncated at the output limit")
        case "content_filter":
            raise ContentRefusedError(f"{provider}: the answer was blocked by the content filter")
        case other:
            raise PermanentError(f"{provider}: unexpected finish reason {other!r}")
    if choice.message.content is None:
        raise PermanentError(f"{provider}: the answer has no content")
    return parse_json_object(choice.message.content, provider=provider)
