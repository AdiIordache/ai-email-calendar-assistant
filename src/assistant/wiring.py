"""The circuit breakers and the model client, built from the settings.

What a breaker and a failover do is in ``assistant.resilience``; here is which ones exist, with
which numbers, around which model.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from assistant.config import Settings
from assistant.llm.factory import build_llm_client
from assistant.ports import GOOGLE_CALL_TIMEOUT_SECONDS, LLMClient, PermanentError
from assistant.resilience.circuit import Breakers, CircuitBreaker, OnChange, utc_now
from assistant.resilience.failover import FailoverLLM
from assistant.resilience.guarded import GuardedLLM
from assistant.resilience.rules import (
    CALENDAR,
    GMAIL,
    LLM,
    LLM_FALLBACK,
    BreakerPolicy,
    BreakerStore,
)


def build_breakers(
    settings: Settings,
    store: BreakerStore,
    *,
    on_change: OnChange | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> Breakers:
    """The breakers ``gmail``, ``calendar``, ``llm`` and ``llm_fallback``.

    Their state is in the store, so these model breakers and the ones inside
    ``build_resilient_llm`` act as one; each transition is reported by whichever made it.
    """
    google = BreakerPolicy.from_settings(settings, call_timeout_seconds=GOOGLE_CALL_TIMEOUT_SECONDS)
    model = _model_policy(settings)
    policies = {GMAIL: google, CALENDAR: google, LLM: model, LLM_FALLBACK: model}
    return Breakers(
        [
            CircuitBreaker(name, store, policy, clock=clock, on_change=on_change)
            for name, policy in policies.items()
        ],
        store,
    )


def build_resilient_llm(
    settings: Settings,
    store: BreakerStore,
    *,
    build: Callable[[Settings], LLMClient] = build_llm_client,
    on_change: OnChange | None = None,
    on_failover: Callable[[str], None] | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> LLMClient:
    """The configured model behind its breaker, with failover when a fallback is configured.

    A configuration error in either model is raised here, naming the variable, so it shows
    at start-up and not at the first outage.
    """
    policy = _model_policy(settings)
    primary = GuardedLLM(
        build(settings), CircuitBreaker(LLM, store, policy, clock=clock, on_change=on_change)
    )
    try:
        fallback_settings = settings.fallback_llm()
    except ValueError as exc:
        raise PermanentError(f"LLM_FALLBACK_PROVIDER is not usable: {exc}") from exc
    if fallback_settings is None:
        return primary
    if not fallback_settings.llm_model.strip():
        raise PermanentError("LLM_FALLBACK_MODEL must be set when LLM_FALLBACK_PROVIDER is set")
    try:
        fallback_model = build(fallback_settings)
    except PermanentError as exc:
        raise PermanentError(
            f"the failover model is misconfigured: {exc} "
            "(LLM_FALLBACK_API_KEY and LLM_FALLBACK_ENDPOINT override the provider's own "
            "variables)"
        ) from exc
    fallback = GuardedLLM(
        fallback_model,
        CircuitBreaker(LLM_FALLBACK, store, policy, clock=clock, on_change=on_change),
    )
    return FailoverLLM(primary, fallback, on_failover=on_failover)


def _model_policy(settings: Settings) -> BreakerPolicy:
    return BreakerPolicy.from_settings(settings, call_timeout_seconds=settings.llm_timeout_seconds)
