"""OpenAI / Azure OpenAI request shape and response handling (shared contract in tests/contract)."""

from __future__ import annotations

import json
from typing import cast

import pytest
from openai import AsyncOpenAI

from assistant.llm.openai_client import OpenAILLMClient
from assistant.ports import ContentRefusedError, PermanentError
from tests.unit.llm import sdk_fakes as f
from tests.unit.llm.builders import make_request

ANSWER = {"subject": "Re: Hello", "body": "Thanks."}


def _client(outcome: object, provider: str = "openai") -> tuple[OpenAILLMClient, f.FakeCreate]:
    sdk, create = f.fake_openai(outcome)
    return OpenAILLMClient(cast(AsyncOpenAI, sdk), "deployment-1", provider), create


async def test_request_uses_chat_completions_strict_json_schema() -> None:
    client, create = _client(f.openai_completion(json.dumps(ANSWER)))
    request = make_request(system="SYSTEM PROMPT", user="USER MESSAGE", schema_name="ReplyDraft")

    await client.complete(request)

    (call,) = create.calls
    assert call["model"] == "deployment-1"
    assert call["messages"] == [
        {"role": "system", "content": "SYSTEM PROMPT"},
        {"role": "user", "content": "USER MESSAGE"},
    ]
    assert call["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "ReplyDraft", "schema": request.json_schema, "strict": True},
    }
    assert set(call) == {"model", "messages", "response_format", "max_completion_tokens"}


async def test_provider_name_is_reported_and_the_answering_model_is_named() -> None:
    client, _ = _client(f.openai_completion(json.dumps(ANSWER), model="gpt-4o-2024-08-06"), "x")
    usage = (await client.complete(make_request())).usage
    assert usage.provider == "x"
    assert usage.model == "gpt-4o-2024-08-06"


async def test_missing_usage_counts_as_zero_tokens() -> None:
    client, _ = _client(f.openai_completion(json.dumps(ANSWER), with_usage=False))
    usage = (await client.complete(make_request())).usage
    assert (usage.input_tokens, usage.output_tokens) == (0, 0)


async def test_content_filter_is_content_refused() -> None:
    client, _ = _client(f.openai_completion(None, finish_reason="content_filter"))
    with pytest.raises(ContentRefusedError, match="content filter"):
        await client.complete(make_request())


async def test_empty_content_is_permanent() -> None:
    client, _ = _client(f.openai_completion(None))
    with pytest.raises(PermanentError, match="no content"):
        await client.complete(make_request())


async def test_unexpected_finish_reason_is_permanent() -> None:
    client, _ = _client(f.openai_completion("{}", finish_reason="tool_calls"))
    with pytest.raises(PermanentError, match="tool_calls"):
        await client.complete(make_request())
