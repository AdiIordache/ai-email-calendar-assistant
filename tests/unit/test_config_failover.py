"""Failover settings: the copy used to build the second model client."""

import pytest

from assistant.config import LLMProvider, Settings


def _settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def test_no_failover_by_default() -> None:
    assert _settings().fallback_llm() is None


def test_failover_to_another_provider_uses_that_providers_own_key() -> None:
    settings = _settings(
        llm_provider="azure_openai",
        llm_model="gpt-deployment",
        azure_openai_api_key="azure-key",
        anthropic_api_key="anthropic-key",
        llm_fallback_provider="anthropic",
        llm_fallback_model="claude-model",
    )
    fallback = settings.fallback_llm()
    assert fallback is not None
    assert fallback.llm_provider is LLMProvider.ANTHROPIC
    assert fallback.llm_model == "claude-model"
    assert fallback.anthropic_api_key == "anthropic-key"
    assert fallback.fallback_llm() is None  # no chain of failovers


def test_failover_to_a_second_endpoint_of_the_same_provider() -> None:
    settings = _settings(
        llm_provider="azure_openai",
        llm_model="primary-deployment",
        azure_openai_endpoint="https://primary.openai.azure.com",
        azure_openai_api_key="primary-key",
        llm_fallback_provider="AZURE_OPENAI",
        llm_fallback_model="secondary-deployment",
        llm_fallback_endpoint="https://secondary.openai.azure.com",
        llm_fallback_api_key="secondary-key",
    )
    fallback = settings.fallback_llm()
    assert fallback is not None
    assert fallback.azure_openai_endpoint == "https://secondary.openai.azure.com"
    assert fallback.azure_openai_api_key == "secondary-key"
    assert fallback.llm_model == "secondary-deployment"
    # the primary settings are untouched
    assert settings.azure_openai_endpoint == "https://primary.openai.azure.com"


def test_unknown_failover_provider_is_rejected() -> None:
    with pytest.raises(ValueError, match="nope"):
        _settings(llm_fallback_provider="nope").fallback_llm()


def test_the_development_bridge_cannot_be_a_failover() -> None:
    with pytest.raises(ValueError, match="bridge"):
        _settings(llm_fallback_provider="bridge").fallback_llm()
