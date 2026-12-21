"""Build the LLMClient selected by LLM_PROVIDER.

Every API client gets SDK retries disabled (Temporal owns retries) and the configured timeout.
A required setting that is empty is a PermanentError naming the environment variable; the
model is never defaulted silently, so a reviewer always knows which model answered.
"""

from __future__ import annotations

from anthropic import AsyncAnthropic
from openai import AsyncAzureOpenAI, AsyncOpenAI

from assistant.config import LLMProvider, Settings
from assistant.llm.anthropic_client import AnthropicLLMClient
from assistant.llm.bridge import BridgeLLMClient
from assistant.llm.openai_client import OpenAILLMClient
from assistant.ports import LLMClient, PermanentError


def build_llm_client(settings: Settings) -> LLMClient:
    provider = settings.llm_provider
    timeout = float(settings.llm_timeout_seconds)
    match provider:
        case LLMProvider.ANTHROPIC:
            model = _required(settings.llm_model, "LLM_MODEL", provider)
            anthropic_client = AsyncAnthropic(
                api_key=_required(settings.anthropic_api_key, "ANTHROPIC_API_KEY", provider),
                timeout=timeout,
                max_retries=0,
            )
            return AnthropicLLMClient(anthropic_client, model)
        case LLMProvider.OPENAI:
            model = _required(settings.llm_model, "LLM_MODEL", provider)
            openai_client = AsyncOpenAI(
                api_key=_required(settings.openai_api_key, "OPENAI_API_KEY", provider),
                base_url=settings.openai_base_url.strip() or None,
                timeout=timeout,
                max_retries=0,
            )
            return OpenAILLMClient(openai_client, model, provider.value)
        case LLMProvider.AZURE_OPENAI:
            deployment = _required(settings.llm_model, "LLM_MODEL", provider)
            return OpenAILLMClient(_azure_client(settings, timeout), deployment, provider.value)
        case LLMProvider.BRIDGE:
            return BridgeLLMClient(settings.database_url)


def _azure_client(settings: Settings, timeout: float) -> AsyncOpenAI:
    """The v1 endpoint when no api-version is set, the dated-version client otherwise."""
    provider = LLMProvider.AZURE_OPENAI
    endpoint = _required(settings.azure_openai_endpoint, "AZURE_OPENAI_ENDPOINT", provider)
    api_key = _required(settings.azure_openai_api_key, "AZURE_OPENAI_API_KEY", provider)
    api_version = settings.azure_openai_api_version.strip()
    if api_version:
        return AsyncAzureOpenAI(
            azure_endpoint=endpoint,
            api_key=api_key,
            api_version=api_version,
            timeout=timeout,
            max_retries=0,
        )
    base_url = endpoint.rstrip("/")
    if not base_url.endswith("/openai/v1"):
        base_url += "/openai/v1"
    return AsyncOpenAI(base_url=f"{base_url}/", api_key=api_key, timeout=timeout, max_retries=0)


def _required(value: str, variable: str, provider: LLMProvider) -> str:
    if not value.strip():
        raise PermanentError(f"{variable} must be set when LLM_PROVIDER={provider.value}")
    return value.strip()
