"""QA: the adapters as the factory builds them, with the real SDKs, over a mock HTTP transport.

Only the socket is replaced (httpx2.MockTransport): the SDKs build the real HTTP requests,
parse real JSON bodies and raise their own exception classes. This checks what the fakes in
the other tests cannot: the request on the wire, the error classes the SDKs really raise, and
that a factory-built client makes exactly one attempt (Temporal owns retries).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

import anthropic
import httpx2
import openai
import pytest
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI

from assistant.config import LLMProvider, Settings
from assistant.domain.models import LLMRequest
from assistant.llm.anthropic_client import AnthropicLLMClient
from assistant.llm.factory import build_llm_client
from assistant.llm.openai_client import OpenAILLMClient
from assistant.llm.prompts import build_classify_request, parse_classification
from assistant.ports import LLMClient, PermanentError, TransientError
from tests.unit.llm import sdk_fakes as f
from tests.unit.llm.builders import make_email, make_signals

API_KEY = "qa-test-key-0123456789abcdef"  # fake key; the transport is mocked
SECRET_BODY = "QA-SECRET-EMAIL-TEXT the board meets on Tuesday"
CLASSIFICATION = {
    "primary_label": "TASK",
    "urgent": False,
    "is_financial_document": False,
    "language": "en",
    "reply_kind": "none",
    "confidence": "high",
    "summary": "Priya asks for a budget review.",
    "reason": "asks the manager to review",
    "meeting": None,
}
SAMPLING = {"temperature", "top_p", "top_k", "seed", "frequency_penalty", "presence_penalty"}


@pytest.fixture(autouse=True)
def _no_provider_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("ANTHROPIC_", "OPENAI_", "AZURE_", "LLM_")):
            monkeypatch.delenv(name)


@dataclass
class Wire:
    """Answers every HTTP request with ``reply`` and records the requests."""

    reply: Callable[[httpx2.Request], httpx2.Response]
    requests: list[httpx2.Request] = field(default_factory=list)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.reply(request)

    def body(self, index: int = 0) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.requests[index].content)
        return data


SETTINGS: dict[str, dict[str, Any]] = {
    "anthropic": {"llm_provider": LLMProvider.ANTHROPIC, "anthropic_api_key": API_KEY},
    "openai": {"llm_provider": LLMProvider.OPENAI, "openai_api_key": API_KEY},
    "azure_v1": {
        "llm_provider": LLMProvider.AZURE_OPENAI,
        "azure_openai_endpoint": "https://res.openai.azure.com/",
        "azure_openai_api_key": API_KEY,
    },
    "azure_dated": {
        "llm_provider": LLMProvider.AZURE_OPENAI,
        "azure_openai_endpoint": "https://res.openai.azure.com/",
        "azure_openai_api_key": API_KEY,
        "azure_openai_api_version": "2024-10-21",
    },
}
PROVIDERS = pytest.mark.parametrize("name", list(SETTINGS))


def _client(name: str, wire: Wire) -> LLMClient:
    settings = Settings(
        _env_file=None, llm_model="model-or-deployment-1", llm_timeout_seconds=7, **SETTINGS[name]
    )
    client = build_llm_client(settings)
    sdk: Any = client._client  # type: ignore[attr-defined]
    sdk._client = httpx2.AsyncClient(transport=httpx2.MockTransport(wire.handle))
    return client


def _request() -> LLMRequest:
    return build_classify_request(
        make_email(body_text=SECRET_BODY, subject="QA-SECRET-SUBJECT"),
        make_signals(),
        manager_name="Dana Weber",
        manager_timezone="Europe/Berlin",
    )


def _ok(name: str, text: str, **extra: Any) -> httpx2.Response:
    if name == "anthropic":
        body: dict[str, Any] = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-answering-1",
            "content": [{"type": "text", "text": text}],
            "stop_reason": extra.get("stop_reason", "end_turn"),
            "stop_sequence": None,
            "usage": extra.get("usage", {"input_tokens": 10, "output_tokens": 5}),
        }
    else:
        body = {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 0,
            "model": "gpt-answering-1",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": extra.get("finish_reason", "stop"),
                    "message": {
                        "role": "assistant",
                        "content": text,
                        "refusal": extra.get("refusal"),
                    },
                }
            ],
            "usage": extra.get(
                "usage", {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
            ),
        }
    return httpx2.Response(200, json=body)


def _error(name: str, status: int, message: str) -> httpx2.Response:
    headers = {"x-should-retry": "true", "retry-after": "0"}
    if name == "anthropic":
        body: dict[str, Any] = {"type": "error", "error": {"type": "api_error", "message": message}}
    else:
        body = {"error": {"code": "SomeCode", "message": message}}
    return httpx2.Response(status, json=body, headers=headers)


# --------------------------------------------------------------------------- request shape


@PROVIDERS
async def test_success_parses_and_validates_end_to_end(name: str) -> None:
    wire = Wire(lambda _: _ok(name, json.dumps(CLASSIFICATION)))

    response = await _client(name, wire).complete(_request())

    assert parse_classification(response).summary == CLASSIFICATION["summary"]
    assert len(wire.requests) == 1


@PROVIDERS
async def test_wire_request_has_strict_schema_and_no_sampling_parameters(name: str) -> None:
    wire = Wire(lambda _: _ok(name, json.dumps(CLASSIFICATION)))
    request = _request()

    await _client(name, wire).complete(request)

    sent = wire.requests[0]
    body = wire.body()
    assert not SAMPLING & set(body)
    assert "tools" not in body
    assert body.get("stream") in (None, False)
    if name == "anthropic":
        assert sent.url.path == "/v1/messages"
        assert API_KEY in (sent.headers.get("x-api-key", "") + sent.headers["authorization"])
        assert body["output_config"] == {
            "format": {"type": "json_schema", "schema": request.json_schema}
        }
        assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
        assert body["max_tokens"] == 4096
    else:
        assert body["response_format"]["json_schema"]["strict"] is True
        assert body["response_format"]["json_schema"]["schema"] == request.json_schema
        assert body["max_completion_tokens"] == 4096
        assert "max_tokens" not in body


async def test_azure_v1_and_dated_clients_reach_the_deployment() -> None:
    v1 = Wire(lambda _: _ok("azure_v1", json.dumps(CLASSIFICATION)))
    dated = Wire(lambda _: _ok("azure_dated", json.dumps(CLASSIFICATION)))

    await _client("azure_v1", v1).complete(_request())
    await _client("azure_dated", dated).complete(_request())

    assert str(v1.requests[0].url) == "https://res.openai.azure.com/openai/v1/chat/completions"
    assert v1.body()["model"] == "model-or-deployment-1"
    assert dated.requests[0].url.path == (
        "/openai/deployments/model-or-deployment-1/chat/completions"
    )
    assert dated.requests[0].url.params["api-version"] == "2024-10-21"
    assert dated.requests[0].headers["api-key"] == API_KEY


# --------------------------------------------------------------------------- errors


@PROVIDERS
@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504, 529])
async def test_retryable_statuses_are_transient_after_exactly_one_attempt(
    name: str, status: int
) -> None:
    wire = Wire(lambda _: _error(name, status, "try again later"))

    with pytest.raises(TransientError) as caught:
        await _client(name, wire).complete(_request())

    assert len(wire.requests) == 1
    assert str(status) in str(caught.value)


@PROVIDERS
@pytest.mark.parametrize(
    ("status", "message"),
    [
        (400, "Invalid schema for response_format"),
        (401, "Incorrect API key provided: qa-t****cdef"),
        (403, "Permission denied"),
        (404, "The API deployment for this resource does not exist."),
    ],
)
async def test_client_errors_are_permanent_after_exactly_one_attempt(
    name: str, status: int, message: str
) -> None:
    wire = Wire(lambda _: _error(name, status, message))

    with pytest.raises(PermanentError) as caught:
        await _client(name, wire).complete(_request())

    assert len(wire.requests) == 1
    text = str(caught.value)
    assert str(status) in text
    assert API_KEY not in text
    assert "QA-SECRET" not in text


@PROVIDERS
@pytest.mark.parametrize(
    "exception",
    [
        httpx2.ReadTimeout("timed out"),
        httpx2.ConnectError("refused"),
        httpx2.RemoteProtocolError("x"),
    ],
    ids=["timeout", "connect", "protocol"],
)
async def test_network_failures_are_transient_after_exactly_one_attempt(
    name: str, exception: Exception
) -> None:
    def fail(_: httpx2.Request) -> httpx2.Response:
        raise exception

    wire = Wire(fail)

    with pytest.raises(TransientError) as caught:
        await _client(name, wire).complete(_request())

    assert len(wire.requests) == 1
    assert "QA-SECRET" not in str(caught.value)


LONG_TEXT = "first line\r\nsecond\tline\n" + "x" * 3000


def _assert_short_single_line(message: str, provider: str) -> None:
    assert "\n" not in message
    assert "\r" not in message
    assert "\t" not in message
    detail = message.split(": ", 2)[-1]
    assert len(detail) <= 300, len(detail)
    assert message.startswith(provider)


@PROVIDERS
@pytest.mark.parametrize("status", [429, 400])
@pytest.mark.parametrize("as_json", [True, False], ids=["json", "html"])
async def test_provider_error_text_is_one_line_of_at_most_300_characters(
    name: str, status: int, as_json: bool
) -> None:
    def reply(_: httpx2.Request) -> httpx2.Response:
        if as_json:
            return _error(name, status, LONG_TEXT)
        return httpx2.Response(status, text=f"<html><body>{LONG_TEXT}</body></html>")

    with pytest.raises((TransientError, PermanentError)) as caught:
        await _client(name, Wire(reply)).complete(_request())

    provider = {"anthropic": "anthropic", "openai": "openai"}.get(name, "azure_openai")
    _assert_short_single_line(str(caught.value), provider)
    assert str(status) in str(caught.value)


async def test_other_anthropic_sdk_errors_are_also_one_short_line() -> None:
    sdk, _ = f.fake_anthropic(anthropic.AnthropicError(LONG_TEXT))

    with pytest.raises(PermanentError) as caught:
        await AnthropicLLMClient(cast(AsyncAnthropic, sdk), "m").complete(_request())

    _assert_short_single_line(str(caught.value), "anthropic")


async def test_other_openai_sdk_errors_are_also_one_short_line() -> None:
    sdk, _ = f.fake_openai(openai.OpenAIError(LONG_TEXT))

    with pytest.raises(PermanentError) as caught:
        await OpenAILLMClient(cast(AsyncOpenAI, sdk), "m", "openai").complete(_request())

    _assert_short_single_line(str(caught.value), "openai")


# --------------------------------------------------------------------------- answers


@pytest.mark.parametrize(
    ("name", "extra", "message"),
    [
        ("anthropic", {"stop_reason": "max_tokens"}, "truncated"),
        ("anthropic", {"stop_reason": "refusal"}, "refused"),
        ("openai", {"finish_reason": "length"}, "truncated"),
        ("openai", {"finish_reason": "content_filter"}, "content filter"),
        ("azure_v1", {"refusal": "I can't help with that."}, "refused"),
    ],
)
async def test_unusable_answers_are_permanent(
    name: str, extra: dict[str, Any], message: str
) -> None:
    wire = Wire(lambda _: _ok(name, '{"primary_label": "TA', **extra))

    with pytest.raises(PermanentError, match=message) as caught:
        await _client(name, wire).complete(_request())

    assert "QA-SECRET" not in str(caught.value)


@PROVIDERS
@pytest.mark.parametrize("text", ["", "Sure! Here is the JSON:", '{"a": 1', "[1, 2]", "null"])
async def test_text_that_is_not_a_json_object_is_permanent(name: str, text: str) -> None:
    wire = Wire(lambda _: _ok(name, text))

    with pytest.raises(PermanentError, match="JSON"):
        await _client(name, wire).complete(_request())


@PROVIDERS
async def test_json_failing_validation_is_permanent_and_names_no_content(name: str) -> None:
    answer = CLASSIFICATION | {"primary_label": "FORWARD_TO_QA-SECRET", "send_to": "x@y.example"}
    wire = Wire(lambda _: _ok(name, json.dumps(answer)))

    response = await _client(name, wire).complete(_request())
    with pytest.raises(PermanentError) as caught:
        parse_classification(response)

    assert "primary_label" in str(caught.value)
    assert "QA-SECRET" not in str(caught.value)


@PROVIDERS
async def test_wrong_enum_case_is_accepted(name: str) -> None:
    answer = CLASSIFICATION | {"primary_label": "task", "language": "EN", "confidence": "High"}
    wire = Wire(lambda _: _ok(name, json.dumps(answer)))

    parsed = parse_classification(await _client(name, wire).complete(_request()))

    assert (parsed.primary_label.value, parsed.language.value, parsed.confidence.value) == (
        "TASK",
        "en",
        "high",
    )


# --------------------------------------------------------------------------- usage


async def test_anthropic_usage_counts_cache_reads_and_writes_as_input() -> None:
    usage = {
        "input_tokens": 12,
        "output_tokens": 340,
        "cache_read_input_tokens": 2000,
        "cache_creation_input_tokens": 100,
        "output_tokens_details": {"thinking_tokens": 300},
    }
    wire = Wire(lambda _: _ok("anthropic", json.dumps(CLASSIFICATION), usage=usage))

    result = (await _client("anthropic", wire).complete(_request())).usage

    assert (result.input_tokens, result.output_tokens) == (2112, 340)
    assert (result.provider, result.model) == ("anthropic", "claude-answering-1")


async def test_openai_usage_reports_totals_including_cached_and_reasoning_tokens() -> None:
    usage = {
        "prompt_tokens": 2100,
        "completion_tokens": 900,
        "total_tokens": 3000,
        "prompt_tokens_details": {"cached_tokens": 2000},
        "completion_tokens_details": {"reasoning_tokens": 800},
    }
    wire = Wire(lambda _: _ok("azure_v1", json.dumps(CLASSIFICATION), usage=usage))

    result = (await _client("azure_v1", wire).complete(_request())).usage

    assert (result.input_tokens, result.output_tokens) == (2100, 900)
    assert (result.provider, result.model) == ("azure_openai", "gpt-answering-1")
