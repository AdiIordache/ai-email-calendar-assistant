"""One contract for every API adapter: the provider may be swapped, the behaviour may not change.

Each adapter runs against a fake of its SDK client that returns real SDK response objects
and raises real SDK exceptions.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

import pytest
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI

from assistant.llm.anthropic_client import AnthropicLLMClient
from assistant.llm.openai_client import OpenAILLMClient
from assistant.ports import (
    ContentRefusedError,
    EndpointUnavailableError,
    LLMClient,
    PermanentError,
    TransientError,
)
from tests.unit.llm import sdk_fakes as f
from tests.unit.llm.builders import make_request

ANSWER = {"subject": "Re: Hello", "body": "Thank you.\nDana Weber"}
SAMPLING_PARAMETERS = {"temperature", "top_p", "top_k", "seed", "frequency_penalty"}


@dataclass(frozen=True)
class Harness:
    provider: str
    fake: Callable[[object], tuple[Any, f.FakeCreate]]
    adapter: Callable[[Any, Callable[[], float]], LLMClient]
    ok: Callable[[str], object]
    refusal: Callable[[], object]
    truncated: Callable[[], object]
    timeout: Callable[[], Exception]
    connection_error: Callable[[], Exception]
    status_error: Callable[[int], Exception]
    schema_sent: Callable[[dict[str, Any]], Any]


ANTHROPIC = Harness(
    provider="anthropic",
    fake=f.fake_anthropic,
    adapter=lambda sdk, clock: AnthropicLLMClient(
        cast(AsyncAnthropic, sdk), "claude-test-1", clock=clock
    ),
    ok=lambda text: f.anthropic_message(text, input_tokens=100, output_tokens=20),
    refusal=lambda: f.anthropic_message("", stop_reason="refusal"),
    truncated=lambda: f.anthropic_message('{"subject": "Re', stop_reason="max_tokens"),
    timeout=f.anthropic_timeout,
    connection_error=f.anthropic_connection_error,
    status_error=f.anthropic_status_error,
    schema_sent=lambda call: call["output_config"]["format"]["schema"],
)

OPENAI = Harness(
    provider="azure_openai",
    fake=f.fake_openai,
    adapter=lambda sdk, clock: OpenAILLMClient(
        cast(AsyncOpenAI, sdk), "deployment-1", "azure_openai", clock=clock
    ),
    ok=lambda text: f.openai_completion(text, prompt_tokens=100, completion_tokens=20),
    refusal=lambda: f.openai_completion(None, refusal="I can't help with that."),
    truncated=lambda: f.openai_completion('{"subject": "Re', finish_reason="length"),
    timeout=f.openai_timeout,
    connection_error=f.openai_connection_error,
    status_error=f.openai_status_error,
    schema_sent=lambda call: call["response_format"]["json_schema"]["schema"],
)

HARNESSES = pytest.mark.parametrize("h", [ANTHROPIC, OPENAI], ids=lambda h: h.provider)


def _client(h: Harness, outcome: object) -> tuple[LLMClient, f.FakeCreate]:
    sdk, create = h.fake(outcome)
    return h.adapter(sdk, f.ticking_clock(10.0, 10.25)), create


@HARNESSES
async def test_returns_the_parsed_answer_and_usage(h: Harness) -> None:
    client, _ = _client(h, h.ok(json.dumps(ANSWER)))

    response = await client.complete(make_request(purpose="draft", prompt_version="v9"))

    assert response.data == ANSWER
    usage = response.usage
    assert usage.purpose == "draft"
    assert usage.provider == h.provider
    assert usage.model
    assert usage.prompt_version == "v9"
    assert (usage.input_tokens, usage.output_tokens) == (100, 20)
    assert usage.latency_ms == 250


@HARNESSES
async def test_sends_the_strict_schema_natively_and_no_sampling_parameters(h: Harness) -> None:
    client, create = _client(h, h.ok(json.dumps(ANSWER)))
    request = make_request()

    await client.complete(request)

    (call,) = create.calls
    assert h.schema_sent(call) == request.json_schema
    assert not SAMPLING_PARAMETERS & set(call)
    assert "tools" not in call
    assert "stream" not in call


@HARNESSES
async def test_gives_reasoning_models_output_headroom(h: Harness) -> None:
    client, create = _client(h, h.ok(json.dumps(ANSWER)))

    await client.complete(make_request(max_output_tokens=1024))
    await client.complete(make_request(max_output_tokens=2000))

    limits = [call.get("max_tokens") or call.get("max_completion_tokens") for call in create.calls]
    assert limits == [4096, 8000]


@HARNESSES
@pytest.mark.parametrize("make_error", ["timeout", "connection_error"])
async def test_timeouts_and_connection_errors_are_transient(h: Harness, make_error: str) -> None:
    client, _ = _client(h, getattr(h, make_error)())
    with pytest.raises(TransientError, match=h.provider):
        await client.complete(make_request())


@HARNESSES
@pytest.mark.parametrize("status", [408, 409, 429, 500, 502, 503, 529])
async def test_rate_limits_and_server_errors_are_transient(h: Harness, status: int) -> None:
    client, _ = _client(h, h.status_error(status))
    with pytest.raises(TransientError, match=str(status)):
        await client.complete(make_request())


@HARNESSES
@pytest.mark.parametrize("status", [400, 413, 422])
async def test_other_client_errors_are_permanent(h: Harness, status: int) -> None:
    client, _ = _client(h, h.status_error(status))
    with pytest.raises(PermanentError, match=str(status)) as caught:
        await client.complete(make_request())
    assert type(caught.value) is PermanentError


@HARNESSES
@pytest.mark.parametrize("status", [401, 402, 403, 404])
async def test_key_billing_permission_and_model_errors_need_a_person(
    h: Harness, status: int
) -> None:
    client, _ = _client(h, h.status_error(status))
    with pytest.raises(EndpointUnavailableError, match=str(status)):
        await client.complete(make_request())


@HARNESSES
async def test_refusal_is_content_refused(h: Harness) -> None:
    client, _ = _client(h, h.refusal())
    with pytest.raises(ContentRefusedError, match="refused"):
        await client.complete(make_request())


@HARNESSES
async def test_truncated_output_is_permanent(h: Harness) -> None:
    client, _ = _client(h, h.truncated())
    with pytest.raises(PermanentError, match="truncated"):
        await client.complete(make_request())


@HARNESSES
@pytest.mark.parametrize("text", ["not json", '["a", "list"]', ""])
async def test_unparseable_or_non_object_json_is_permanent(h: Harness, text: str) -> None:
    client, _ = _client(h, h.ok(text))
    with pytest.raises(PermanentError, match="JSON"):
        await client.complete(make_request())
