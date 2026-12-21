"""LLMClient over the Anthropic Messages API with native strict structured output.

The JSON schema goes in ``output_config.format``; the system prompt is marked for prompt
caching. No sampling parameters are sent. Retries belong to Temporal, so the SDK client must be
built with ``max_retries=0`` (the factory does this).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import anthropic
from anthropic import AsyncAnthropic
from anthropic.types import Message, TextBlock

from assistant.domain.models import LLMRequest, LLMResponse, ModelUsage
from assistant.llm.schema import (
    is_transient_status,
    output_token_ceiling,
    parse_json_object,
    provider_text,
)
from assistant.ports import PermanentError, TransientError

PROVIDER = "anthropic"


class AnthropicLLMClient:
    """One Messages API call per request."""

    def __init__(
        self,
        client: AsyncAnthropic,
        model: str,
        *,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._client = client
        self._model = model
        self._clock = clock

    async def complete(self, request: LLMRequest) -> LLMResponse:
        started = self._clock()
        try:
            message = await self._client.messages.create(
                model=self._model,
                max_tokens=output_token_ceiling(request.max_output_tokens),
                system=[
                    {
                        "type": "text",
                        "text": request.system,
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
                messages=[{"role": "user", "content": request.user}],
                output_config={"format": {"type": "json_schema", "schema": request.json_schema}},
            )
        except anthropic.APIConnectionError as exc:  # timeouts included
            raise TransientError(
                f"{PROVIDER}: {type(exc).__name__}: {provider_text(exc.message)}"
            ) from exc
        except anthropic.APIStatusError as exc:
            error = TransientError if is_transient_status(exc.status_code) else PermanentError
            raise error(
                f"{PROVIDER}: HTTP {exc.status_code}: {provider_text(exc.message)}"
            ) from exc
        except anthropic.AnthropicError as exc:
            raise PermanentError(f"{PROVIDER}: {type(exc).__name__}: {provider_text(exc)}") from exc
        latency_ms = round((self._clock() - started) * 1000)

        data = _answer(message)
        usage = message.usage
        input_tokens = (
            usage.input_tokens
            + (usage.cache_creation_input_tokens or 0)
            + (usage.cache_read_input_tokens or 0)
        )
        return LLMResponse(
            data=data,
            usage=ModelUsage(
                purpose=request.purpose,
                provider=PROVIDER,
                model=message.model or self._model,
                prompt_version=request.prompt_version,
                input_tokens=input_tokens,
                output_tokens=usage.output_tokens,
                latency_ms=latency_ms,
            ),
        )


def _answer(message: Message) -> dict[str, Any]:
    """The JSON answer; only a turn that ended normally is parsed."""
    match message.stop_reason:
        case "end_turn":
            pass
        case "refusal":
            category = message.stop_details.category if message.stop_details else None
            raise PermanentError(f"{PROVIDER}: the model refused to answer ({category or 'n/a'})")
        case "max_tokens":
            raise PermanentError(f"{PROVIDER}: the answer was truncated at the output limit")
        case "model_context_window_exceeded":
            raise PermanentError(f"{PROVIDER}: the request exceeds the model's context window")
        case other:
            raise PermanentError(f"{PROVIDER}: unexpected stop reason {other!r}")
    texts = [block.text for block in message.content if isinstance(block, TextBlock)]
    if not texts:
        raise PermanentError(f"{PROVIDER}: the answer has no text block")
    return parse_json_object("".join(texts), provider=PROVIDER)
