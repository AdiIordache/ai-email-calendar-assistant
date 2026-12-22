"""Building the model client and the breaker registry from the settings."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from assistant.config import Settings
from assistant.ports import LLMClient, PermanentError, TransientError
from assistant.resilience.failover import FailoverLLM
from assistant.resilience.guarded import GuardedLLM
from assistant.resilience.rules import CircuitState, TransitionReason
from assistant.store.breakers import MemoryBreakerStore
from assistant.wiring import build_breakers, build_resilient_llm
from tests.unit.resilience.support import FakeClock, fail_times
from tests.unit.resilience.test_failover import REQUEST, FakeModel

PRIMARY: dict[str, Any] = {
    "llm_provider": "anthropic",
    "llm_model": "model-a",
    "anthropic_api_key": "test-key",
}
FALLBACK: dict[str, Any] = {
    "llm_fallback_provider": "openai",
    "llm_fallback_model": "model-b",
    "llm_fallback_api_key": "test-key",
}


def _settings(**values: Any) -> Settings:
    cleared = {"openai_api_key": "", "azure_openai_api_key": "", "azure_openai_endpoint": ""}
    return Settings(_env_file=None, **(cleared | PRIMARY | values))  # type: ignore[call-arg]


class Factory:
    """Builds one fake model per settings object, the first failing with ``error``."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.models: list[FakeModel] = []

    def __call__(self, settings: Settings) -> LLMClient:
        error = self.error if not self.models else None
        self.models.append(FakeModel(settings.llm_provider.value, error))
        return self.models[-1]


async def test_without_a_fallback_the_primary_is_guarded_by_llm() -> None:
    store, factory = MemoryBreakerStore(), Factory()

    client = build_resilient_llm(_settings(), store, build=factory)

    assert isinstance(client, GuardedLLM)
    assert (await client.complete(REQUEST)).usage.provider == "anthropic"
    assert set(await store.snapshot()) == {"llm"}
    assert len(factory.models) == 1


async def test_with_a_fallback_each_model_has_its_own_breaker() -> None:
    store, factory = MemoryBreakerStore(), Factory(TransientError("503"))
    changes: list[tuple[str, TransitionReason]] = []
    reasons: list[str] = []
    client = build_resilient_llm(
        _settings(circuit_failure_threshold=2, **FALLBACK),
        store,
        build=factory,
        on_change=lambda name, old, new, reason: changes.append((name, reason)),
        on_failover=reasons.append,
    )

    providers = [(await client.complete(REQUEST)).usage.provider for _ in range(3)]

    assert providers == ["openai"] * 3
    assert reasons == ["transient", "transient", "circuit_open"]
    assert changes == [("llm", TransitionReason.THRESHOLD)]
    assert len(factory.models[0].requests) == 2  # the third call never reached the primary
    rows = await store.snapshot()
    assert rows["llm"].state is CircuitState.OPEN
    assert rows["llm_fallback"].state is CircuitState.CLOSED


def test_the_real_factory_builds_both_clients() -> None:
    assert isinstance(build_resilient_llm(_settings(**FALLBACK), MemoryBreakerStore()), FailoverLLM)


@pytest.mark.parametrize(
    ("values", "variable"),
    [
        ({"llm_fallback_provider": "bridge"}, "LLM_FALLBACK_PROVIDER"),
        ({"llm_fallback_model": " "}, "LLM_FALLBACK_MODEL"),
        ({"llm_fallback_api_key": ""}, "LLM_FALLBACK_API_KEY"),
        ({"llm_fallback_provider": "azure_openai"}, "LLM_FALLBACK_ENDPOINT"),
    ],
)
def test_a_misconfigured_fallback_fails_at_construction_naming_the_variable(
    values: dict[str, Any], variable: str
) -> None:
    with pytest.raises(PermanentError, match=variable):
        build_resilient_llm(_settings(**(FALLBACK | values)), MemoryBreakerStore())


def test_an_unknown_fallback_provider_is_refused_when_the_settings_are_read() -> None:
    with pytest.raises(ValidationError, match="LLM_FALLBACK_PROVIDER must be one of"):
        _settings(**(FALLBACK | {"llm_fallback_provider": "nope"}))


def test_a_misconfigured_primary_fails_at_construction() -> None:
    with pytest.raises(PermanentError, match="LLM_MODEL"):
        build_resilient_llm(_settings(llm_model=""), MemoryBreakerStore())


def test_invalid_breaker_settings_fail_at_construction() -> None:
    settings = _settings(circuit_reset_seconds=0)

    with pytest.raises(ValueError, match="CIRCUIT_RESET_SECONDS"):
        build_resilient_llm(settings, MemoryBreakerStore(), build=Factory())
    with pytest.raises(ValueError, match="CIRCUIT_RESET_SECONDS"):
        build_breakers(settings, MemoryBreakerStore())


def test_the_registry_holds_every_breaker_with_its_trial_lease() -> None:
    breakers = build_breakers(_settings(llm_timeout_seconds=90), MemoryBreakerStore())

    leases = {name: breakers[name].policy.trial_timeout_seconds for name in breakers}

    assert leases == {"gmail": 135, "calendar": 135, "llm": 165, "llm_fallback": 165}
    assert all(breakers[name].name == name for name in breakers)
    assert len(breakers) == 4


def test_an_unknown_name_is_a_key_error() -> None:
    with pytest.raises(KeyError):
        build_breakers(_settings(), MemoryBreakerStore())["slack"]


async def test_the_registry_reports_every_state_and_shares_it_with_the_model_client() -> None:
    store = MemoryBreakerStore()
    settings = _settings(circuit_failure_threshold=1)
    changes: list[str] = []
    breakers = build_breakers(
        settings, store, on_change=lambda name, old, new, reason: changes.append(name)
    )
    assert set((await breakers.states()).values()) == {CircuitState.CLOSED}
    client = build_resilient_llm(settings, store, build=Factory(TransientError("503")))

    with pytest.raises(TransientError):
        await client.complete(REQUEST)
    await fail_times(breakers["gmail"], 1)

    assert await breakers.states() == {
        "gmail": CircuitState.OPEN,
        "calendar": CircuitState.CLOSED,
        "llm": CircuitState.OPEN,
        "llm_fallback": CircuitState.CLOSED,
    }
    assert changes == ["gmail"]


async def test_the_breakers_use_the_clock_they_are_given() -> None:
    clock, store = FakeClock(), MemoryBreakerStore()
    values = _settings(circuit_failure_threshold=1)
    client = build_resilient_llm(values, store, build=Factory(TransientError("503")), clock=clock)

    with pytest.raises(TransientError):
        await client.complete(REQUEST)
    await fail_times(build_breakers(values, store, clock=clock)["gmail"], 1)

    rows = await store.snapshot()
    assert rows["llm"].opened_at == rows["gmail"].opened_at == clock.now
