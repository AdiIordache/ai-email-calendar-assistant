"""build_llm_client: the provider comes from the environment, nothing is defaulted silently."""

from __future__ import annotations

import os
from typing import Any

import pytest
from anthropic import AsyncAnthropic
from openai import AsyncAzureOpenAI, AsyncOpenAI

from assistant.config import LLMProvider, Settings
from assistant.llm.anthropic_client import AnthropicLLMClient
from assistant.llm.bridge import BridgeLLMClient
from assistant.llm.factory import build_llm_client
from assistant.llm.openai_client import OpenAILLMClient
from assistant.ports import PermanentError


@pytest.fixture(autouse=True)
def _no_provider_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDKs read their own variables; keep the developer's shell out of these tests."""
    for name in list(os.environ):
        if name.startswith(("ANTHROPIC_", "OPENAI_", "AZURE_", "LLM_")):
            monkeypatch.delenv(name)


def _settings(provider: LLMProvider, **overrides: Any) -> Settings:
    fields: dict[str, Any] = {
        "llm_provider": provider,
        "llm_model": "model-1",
        "anthropic_api_key": "",
        "openai_api_key": "",
        "openai_base_url": "",
        "azure_openai_endpoint": "",
        "azure_openai_api_key": "",
        "azure_openai_api_version": "",
        "llm_timeout_seconds": 42,
        "database_url": "postgresql://bridge@db.example/assistant",
    }
    fields.update(overrides)
    return Settings(_env_file=None, **fields)


def test_anthropic_client_has_no_sdk_retries_and_the_configured_timeout() -> None:
    client = build_llm_client(_settings(LLMProvider.ANTHROPIC, anthropic_api_key="test-key"))

    assert isinstance(client, AnthropicLLMClient)
    sdk = client._client
    assert isinstance(sdk, AsyncAnthropic)
    assert sdk.max_retries == 0
    assert sdk.timeout == 42.0
    assert sdk.api_key == "test-key"
    assert client._model == "model-1"


def test_openai_client_uses_the_default_or_the_configured_base_url() -> None:
    default = build_llm_client(_settings(LLMProvider.OPENAI, openai_api_key="test-key"))
    custom = build_llm_client(
        _settings(
            LLMProvider.OPENAI, openai_api_key="test-key", openai_base_url="https://gw.example/v1"
        )
    )

    assert isinstance(default, OpenAILLMClient)
    assert isinstance(custom, OpenAILLMClient)
    assert str(default._client.base_url) == "https://api.openai.com/v1/"
    assert str(custom._client.base_url).startswith("https://gw.example/v1")
    assert default._client.max_retries == 0
    assert default._client.timeout == 42.0
    assert default._provider == "openai"


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://res.openai.azure.com",
        "https://res.openai.azure.com/",
        "https://res.openai.azure.com/openai/v1/",
    ],
)
def test_azure_without_api_version_uses_the_v1_endpoint(endpoint: str) -> None:
    client = build_llm_client(
        _settings(
            LLMProvider.AZURE_OPENAI,
            llm_model="my-deployment",
            azure_openai_endpoint=endpoint,
            azure_openai_api_key="test-key",
        )
    )

    assert isinstance(client, OpenAILLMClient)
    sdk = client._client
    assert type(sdk) is AsyncOpenAI
    assert str(sdk.base_url) == "https://res.openai.azure.com/openai/v1/"
    assert sdk.max_retries == 0
    assert sdk.timeout == 42.0
    assert client._model == "my-deployment"
    assert client._provider == "azure_openai"


def test_azure_with_api_version_uses_the_dated_client() -> None:
    client = build_llm_client(
        _settings(
            LLMProvider.AZURE_OPENAI,
            llm_model="my-deployment",
            azure_openai_endpoint="https://res.openai.azure.com/",
            azure_openai_api_key="test-key",
            azure_openai_api_version="2024-10-21",
        )
    )

    assert isinstance(client, OpenAILLMClient)
    sdk = client._client
    assert isinstance(sdk, AsyncAzureOpenAI)
    assert sdk.default_query == {"api-version": "2024-10-21"}
    assert sdk.max_retries == 0
    assert client._model == "my-deployment"
    assert client._provider == "azure_openai"


def test_bridge_needs_no_model_and_uses_the_database() -> None:
    client = build_llm_client(
        _settings(LLMProvider.BRIDGE, llm_model="", llm_allow_dev_bridge=True)
    )

    assert isinstance(client, BridgeLLMClient)
    assert client._dsn == "postgresql://bridge@db.example/assistant"


@pytest.mark.parametrize(
    ("provider", "overrides", "missing"),
    [
        (LLMProvider.ANTHROPIC, {"anthropic_api_key": "k", "llm_model": ""}, "LLM_MODEL"),
        (LLMProvider.ANTHROPIC, {}, "ANTHROPIC_API_KEY"),
        (LLMProvider.OPENAI, {"openai_api_key": "k", "llm_model": " "}, "LLM_MODEL"),
        (LLMProvider.OPENAI, {}, "OPENAI_API_KEY"),
        (
            LLMProvider.AZURE_OPENAI,
            {"azure_openai_api_key": "k", "llm_model": ""},
            "LLM_MODEL",
        ),
        (LLMProvider.AZURE_OPENAI, {"azure_openai_api_key": "k"}, "AZURE_OPENAI_ENDPOINT"),
        (
            LLMProvider.AZURE_OPENAI,
            {"azure_openai_endpoint": "https://res.openai.azure.com"},
            "AZURE_OPENAI_API_KEY",
        ),
    ],
)
def test_a_missing_setting_is_named_in_a_permanent_error(
    provider: LLMProvider, overrides: dict[str, Any], missing: str
) -> None:
    with pytest.raises(PermanentError, match=missing):
        build_llm_client(_settings(provider, **overrides))


def test_an_empty_openai_base_url_in_the_environment_means_the_default_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Docker Compose passes the empty OPENAI_BASE_URL= line of .env.example on as an empty
    # variable, which the SDK would take as the address if the factory left the choice to it.
    monkeypatch.setenv("OPENAI_BASE_URL", "")

    client = build_llm_client(
        _settings(LLMProvider.OPENAI, llm_model="gpt-test", openai_api_key="key")
    )

    assert isinstance(client, OpenAILLMClient)
    assert str(client._client.base_url) == "https://api.openai.com/v1/"
