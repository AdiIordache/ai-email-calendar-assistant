"""Build the LLMClient selected by LLM_PROVIDER.

Every API client gets SDK retries disabled (Temporal owns retries) and the configured timeout.
A required setting that is empty is a PermanentError naming the environment variable; the
model is never defaulted silently, so the owner always knows which model answered. The
development bridge must be switched on explicitly, so a production configuration cannot
end up waiting for hand-typed answers.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from urllib.parse import urlsplit

from anthropic import AsyncAnthropic
from openai import AsyncAzureOpenAI, AsyncOpenAI

from assistant.config import LLMProvider, Settings
from assistant.llm.anthropic_client import AnthropicLLMClient
from assistant.llm.bridge import BridgeLLMClient
from assistant.llm.openai_client import OpenAILLMClient
from assistant.ports import LLMClient, PermanentError

_AZURE_SUFFIX = re.compile(r"(?i)/openai(/v1)?$")
# Named here, not left to the SDK: the SDK would take an empty OPENAI_BASE_URL variable (the
# empty line of .env.example, as Docker Compose passes it on) as the address.
_OPENAI_DEFAULT_BASE_URL = "https://api.openai.com/v1"
_AZURE_ENDPOINT_EXAMPLE = "https://<resource>.openai.azure.com"


def build_llm_client(settings: Settings, *, on_wait: Callable[[], None] | None = None) -> LLMClient:
    """The configured client. ``on_wait`` (an activity heartbeat) is called at every poll of
    the development bridge while it waits for an answer; the API providers ignore it."""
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
                base_url=settings.openai_base_url.strip() or _OPENAI_DEFAULT_BASE_URL,
                timeout=timeout,
                max_retries=0,
            )
            return OpenAILLMClient(openai_client, model, provider.value)
        case LLMProvider.AZURE_OPENAI:
            deployment = _required(settings.llm_model, "LLM_MODEL", provider)
            return OpenAILLMClient(_azure_client(settings, timeout), deployment, provider.value)
        case LLMProvider.BRIDGE:
            if not settings.llm_allow_dev_bridge:
                raise PermanentError(
                    "LLM_PROVIDER=bridge is the development bridge (answers are typed in by "
                    "hand); set LLM_ALLOW_DEV_BRIDGE=true to use it"
                )
            return BridgeLLMClient(settings.database_url, on_wait=on_wait)


def _azure_client(settings: Settings, timeout: float) -> AsyncOpenAI:
    """The v1 endpoint when no api-version is set, the dated-version client otherwise."""
    provider = LLMProvider.AZURE_OPENAI
    endpoint = _azure_endpoint_root(
        _required(settings.azure_openai_endpoint, "AZURE_OPENAI_ENDPOINT", provider)
    )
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
    return AsyncOpenAI(
        base_url=f"{endpoint}/openai/v1/", api_key=api_key, timeout=timeout, max_retries=0
    )


def _azure_endpoint_root(endpoint: str) -> str:
    """The resource address from an endpoint as people paste it, without a trailing slash.

    Trailing slashes and a trailing ``/openai`` or ``/openai/v1`` (any case) are removed, so
    the portal's "Endpoint" and the SDK-style base URL both work; a path in front of them (an
    API gateway prefix) is kept. A deployment path, a query string or a missing http(s)
    scheme is a PermanentError naming AZURE_OPENAI_ENDPOINT.
    """
    raw = endpoint.strip()
    parts = urlsplit(raw)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise PermanentError(
            f"AZURE_OPENAI_ENDPOINT must be the resource address, such as "
            f"{_AZURE_ENDPOINT_EXAMPLE} (got {raw!r})"
        )
    if parts.query or parts.fragment or "/deployments" in parts.path.lower():
        raise PermanentError(
            f"AZURE_OPENAI_ENDPOINT must be the resource address, such as "
            f"{_AZURE_ENDPOINT_EXAMPLE}, without a deployment path or query (got {raw!r}); "
            "put the deployment name in LLM_MODEL and a dated api-version in "
            "AZURE_OPENAI_API_VERSION"
        )
    path = _AZURE_SUFFIX.sub("", parts.path.rstrip("/")).rstrip("/")
    return f"{parts.scheme.lower()}://{parts.netloc}{path}"


def _required(value: str, variable: str, provider: LLMProvider) -> str:
    if not value.strip():
        raise PermanentError(f"{variable} must be set when LLM_PROVIDER={provider.value}")
    return value.strip()
