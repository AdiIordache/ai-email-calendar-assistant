"""build_llm_client: the development bridge switch, the heartbeat hook, pasted Azure endpoints."""

from __future__ import annotations

import json
import os
from typing import Any

import httpx2
import pytest

from assistant.config import LLMProvider, Settings
from assistant.llm.bridge import BridgeLLMClient
from assistant.llm.factory import build_llm_client
from assistant.ports import LLMClient, PermanentError
from tests.unit.llm.builders import make_request


@pytest.fixture(autouse=True)
def _no_provider_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("ANTHROPIC_", "OPENAI_", "AZURE_", "LLM_")):
            monkeypatch.delenv(name)


def _settings(provider: LLMProvider, **overrides: Any) -> Settings:
    fields: dict[str, Any] = {
        "llm_provider": provider,
        "llm_model": "my-deployment",
        "anthropic_api_key": "test-key",
        "openai_api_key": "test-key",
        "azure_openai_api_key": "test-key",
        "azure_openai_endpoint": "https://res.openai.azure.com",
        "azure_openai_api_version": "",
        "database_url": "postgresql://bridge@db.example/assistant",
    }
    fields.update(overrides)
    return Settings(_env_file=None, **fields)


def _heartbeat() -> None:
    return None


# --------------------------------------------------------------------------- bridge


def test_bridge_is_refused_unless_explicitly_allowed() -> None:
    with pytest.raises(PermanentError, match="LLM_ALLOW_DEV_BRIDGE"):
        build_llm_client(_settings(LLMProvider.BRIDGE))


def test_allowed_bridge_receives_the_heartbeat_hook() -> None:
    client = build_llm_client(
        _settings(LLMProvider.BRIDGE, llm_allow_dev_bridge=True), on_wait=_heartbeat
    )

    assert isinstance(client, BridgeLLMClient)
    assert client._on_wait is _heartbeat


@pytest.mark.parametrize(
    "provider", [LLMProvider.ANTHROPIC, LLMProvider.OPENAI, LLMProvider.AZURE_OPENAI]
)
def test_api_providers_accept_and_ignore_the_heartbeat_hook(provider: LLMProvider) -> None:
    client = build_llm_client(_settings(provider, llm_allow_dev_bridge=True), on_wait=_heartbeat)
    assert not isinstance(client, BridgeLLMClient)


# --------------------------------------------------------------------------- Azure endpoint

PASTED = [
    "https://res.openai.azure.com",
    "https://res.openai.azure.com/",
    "https://res.openai.azure.com//",
    "  https://res.openai.azure.com/  ",
    "https://res.openai.azure.com/openai",
    "https://res.openai.azure.com/openai/",
    "https://res.openai.azure.com/openai/v1",
    "https://res.openai.azure.com/openai/v1/",
    "https://res.openai.azure.com/OpenAI/V1/",
    "https://RES.openai.azure.com/OPENAI",
]


async def _requested_url(settings: Settings) -> httpx2.URL:
    seen: list[httpx2.Request] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        answer = {"subject": "Re: Hi", "body": "Thanks."}
        return httpx2.Response(
            200,
            json={
                "id": "c",
                "object": "chat.completion",
                "created": 0,
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": json.dumps(answer)},
                    }
                ],
            },
        )

    client: LLMClient = build_llm_client(settings)
    sdk: Any = client._client  # type: ignore[attr-defined]
    sdk._client = httpx2.AsyncClient(transport=httpx2.MockTransport(reply))
    await client.complete(make_request())
    (request,) = seen
    return request.url


@pytest.mark.parametrize("endpoint", PASTED)
async def test_pasted_endpoints_reach_the_v1_route(endpoint: str) -> None:
    url = await _requested_url(_settings(LLMProvider.AZURE_OPENAI, azure_openai_endpoint=endpoint))
    assert str(url).lower() == "https://res.openai.azure.com/openai/v1/chat/completions"


@pytest.mark.parametrize("endpoint", PASTED)
async def test_pasted_endpoints_reach_the_dated_deployment_route(endpoint: str) -> None:
    url = await _requested_url(
        _settings(
            LLMProvider.AZURE_OPENAI,
            azure_openai_endpoint=endpoint,
            azure_openai_api_version="2024-10-21",
        )
    )
    assert url.host == "res.openai.azure.com"
    assert url.path == "/openai/deployments/my-deployment/chat/completions"
    assert url.params["api-version"] == "2024-10-21"


async def test_a_gateway_path_prefix_is_kept() -> None:
    url = await _requested_url(
        _settings(
            LLMProvider.AZURE_OPENAI,
            azure_openai_endpoint="https://gateway.example/aoai/openai/",
            azure_openai_api_version="2024-10-21",
        )
    )
    assert url.path == "/aoai/openai/deployments/my-deployment/chat/completions"


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://res.openai.azure.com/openai/deployments/gpt-4o",
        "https://res.openai.azure.com/openai/deployments/gpt-4o/",
        "https://res.openai.azure.com/openai/deployments/gpt-4o/chat/completions"
        "?api-version=2024-10-21",
        "https://res.openai.azure.com/OPENAI/Deployments/gpt-4o",
        "https://res.openai.azure.com/?api-version=2024-10-21",
        "res.openai.azure.com",
        "ftp://res.openai.azure.com",
    ],
)
@pytest.mark.parametrize("api_version", ["", "2024-10-21"])
def test_an_endpoint_with_a_deployment_path_or_no_scheme_is_rejected(
    endpoint: str, api_version: str
) -> None:
    settings = _settings(
        LLMProvider.AZURE_OPENAI,
        azure_openai_endpoint=endpoint,
        azure_openai_api_version=api_version,
    )
    with pytest.raises(PermanentError, match="AZURE_OPENAI_ENDPOINT"):
        build_llm_client(settings)
