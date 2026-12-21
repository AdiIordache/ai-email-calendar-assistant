"""Anthropic request shape and response handling (the shared contract is in tests/contract)."""

from __future__ import annotations

import json
from typing import Any, cast

import pytest
from anthropic import AsyncAnthropic

from assistant.llm.anthropic_client import AnthropicLLMClient
from assistant.ports import PermanentError
from tests.unit.llm import sdk_fakes as f
from tests.unit.llm.builders import make_request

ANSWER = {"subject": "Re: Hello", "body": "Thanks."}


def _client(outcome: object) -> tuple[AnthropicLLMClient, f.FakeCreate]:
    sdk, create = f.fake_anthropic(outcome)
    return AnthropicLLMClient(cast(AsyncAnthropic, sdk), "claude-test-1"), create


async def test_request_marks_the_system_prompt_for_caching_and_uses_output_config() -> None:
    client, create = _client(f.anthropic_message(json.dumps(ANSWER)))
    request = make_request(system="SYSTEM PROMPT", user="USER MESSAGE")

    await client.complete(request)

    (call,) = create.calls
    assert call["model"] == "claude-test-1"
    assert call["system"] == [
        {"type": "text", "text": "SYSTEM PROMPT", "cache_control": {"type": "ephemeral"}}
    ]
    assert call["messages"] == [{"role": "user", "content": "USER MESSAGE"}]
    assert call["output_config"] == {
        "format": {"type": "json_schema", "schema": request.json_schema}
    }
    assert set(call) == {"model", "max_tokens", "system", "messages", "output_config"}


async def test_thinking_blocks_before_the_answer_are_skipped() -> None:
    client, _ = _client(f.anthropic_message(json.dumps(ANSWER), thinking=True))
    response = await client.complete(make_request())
    assert response.data == ANSWER


async def test_cached_input_tokens_count_as_input() -> None:
    message = f.anthropic_message(
        json.dumps(ANSWER), input_tokens=10, cache_read=900, cache_creation=50, output_tokens=7
    )
    client, _ = _client(message)

    usage = (await client.complete(make_request())).usage

    assert (usage.input_tokens, usage.output_tokens) == (960, 7)


async def test_usage_names_the_model_that_answered() -> None:
    client, _ = _client(f.anthropic_message(json.dumps(ANSWER), model="claude-test-1-20270101"))
    usage = (await client.complete(make_request())).usage
    assert usage.model == "claude-test-1-20270101"
    assert usage.provider == "anthropic"


@pytest.mark.parametrize(
    ("stop_reason", "message"),
    [
        ("model_context_window_exceeded", "context window"),
        ("pause_turn", "pause_turn"),
        ("tool_use", "tool_use"),
    ],
)
async def test_other_stop_reasons_are_permanent(stop_reason: str, message: str) -> None:
    client, _ = _client(f.anthropic_message("{}", stop_reason=stop_reason))
    with pytest.raises(PermanentError, match=message):
        await client.complete(make_request())


async def test_answer_without_a_text_block_is_permanent() -> None:
    client, _ = _client(f.anthropic_message(None, thinking=True))
    with pytest.raises(PermanentError, match="no text"):
        await client.complete(make_request())


async def test_output_ceiling_is_capped() -> None:
    client, create = _client(f.anthropic_message(json.dumps(ANSWER)))
    await client.complete(make_request(max_output_tokens=100_000))
    limit: Any = create.calls[0]["max_tokens"]
    assert limit == 16384
