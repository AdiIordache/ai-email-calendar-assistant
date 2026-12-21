"""Fakes of the Anthropic and OpenAI SDK clients at their boundary.

The fakes record the keyword arguments of each ``create`` call and return real SDK response
objects (or raise real SDK exceptions), so the adapters are tested against the true shapes.
No network is touched.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import openai
from anthropic.types import Message, TextBlock, ThinkingBlock, Usage
from openai.types import CompletionUsage
from openai.types.chat import ChatCompletion, ChatCompletionMessage
from openai.types.chat.chat_completion import Choice

_REQUEST = httpx2.Request("POST", "https://llm.example/v1/endpoint")


class FakeCreate:
    """An async ``create`` that records its arguments and returns or raises the outcome."""

    def __init__(self, outcome: object) -> None:
        self.outcome = outcome
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> object:
        self.calls.append(kwargs)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def fake_anthropic(outcome: object) -> tuple[Any, FakeCreate]:
    create = FakeCreate(outcome)
    return SimpleNamespace(messages=create), create


def fake_openai(outcome: object) -> tuple[Any, FakeCreate]:
    create = FakeCreate(outcome)
    return SimpleNamespace(chat=SimpleNamespace(completions=create)), create


def ticking_clock(*readings: float) -> Any:
    """A clock returning the given readings in order (seconds), starting over at the end."""
    values: Iterator[float] = itertools.cycle(readings)
    return lambda: next(values)


# --------------------------------------------------------------------------- anthropic


def anthropic_message(
    text: str | None,
    *,
    stop_reason: str = "end_turn",
    input_tokens: int = 100,
    output_tokens: int = 20,
    cache_read: int | None = None,
    cache_creation: int | None = None,
    model: str = "claude-test-1",
    thinking: bool = False,
) -> Message:
    content: list[Any] = []
    if thinking:
        content.append(ThinkingBlock(type="thinking", thinking="", signature="sig"))
    if text is not None:
        content.append(TextBlock(type="text", text=text))
    return Message(
        id="msg_test",
        type="message",
        role="assistant",
        model=model,
        content=content,
        stop_reason=stop_reason,
        stop_sequence=None,
        usage=Usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=cache_read,
            cache_creation_input_tokens=cache_creation,
        ),
    )


def anthropic_status_error(status: int) -> anthropic.APIStatusError:
    response = httpx2.Response(status, request=_REQUEST)
    return anthropic.APIStatusError(f"Error code: {status}", response=response, body=None)


def anthropic_timeout() -> anthropic.APITimeoutError:
    return anthropic.APITimeoutError(request=_REQUEST)


def anthropic_connection_error() -> anthropic.APIConnectionError:
    return anthropic.APIConnectionError(request=_REQUEST)


# --------------------------------------------------------------------------- openai


def openai_completion(
    text: str | None,
    *,
    finish_reason: str = "stop",
    refusal: str | None = None,
    prompt_tokens: int = 100,
    completion_tokens: int = 20,
    model: str = "gpt-test-1",
    with_usage: bool = True,
) -> ChatCompletion:
    message = ChatCompletionMessage(role="assistant", content=text, refusal=refusal)
    usage = CompletionUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
    )
    return ChatCompletion(
        id="chatcmpl-test",
        object="chat.completion",
        created=0,
        model=model,
        choices=[Choice(index=0, finish_reason=finish_reason, message=message)],
        usage=usage if with_usage else None,
    )


def openai_status_error(status: int) -> openai.APIStatusError:
    response = httpx2.Response(status, request=_REQUEST)
    return openai.APIStatusError(f"Error code: {status}", response=response, body=None)


def openai_timeout() -> openai.APITimeoutError:
    return openai.APITimeoutError(request=_REQUEST)


def openai_connection_error() -> openai.APIConnectionError:
    return openai.APIConnectionError(request=_REQUEST)
