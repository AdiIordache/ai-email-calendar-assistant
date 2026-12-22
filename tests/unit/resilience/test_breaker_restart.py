"""What an operator's restart does to a circuit that waits for a repaired sign-in or key."""

from __future__ import annotations

import pytest

from assistant.ports import EndpointUnavailableError, TransientError
from assistant.resilience.rules import BreakerMode, BreakerStore, CircuitState
from tests.unit.resilience.support import (
    POLICY,
    THRESHOLD,
    BreakerFactory,
    Dependency,
    FakeClock,
    ForceMode,
    fail_times,
    status,
)


@pytest.mark.parametrize("text", ["key rejected", "secret words"])
async def test_an_endpoint_error_is_due_for_one_trial(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock, text: str
) -> None:
    breaker = make_breaker()
    with pytest.raises(EndpointUnavailableError):
        await breaker.call(Dependency().raising(EndpointUnavailableError(text)))
    before = await status(breaker_store)
    now = clock.advance(5)

    assert await breaker_store.end_endpoint_error_wait("gmail", now=now)

    due = await status(breaker_store)
    assert (due.state, due.open_until) == (CircuitState.OPEN, now)
    assert (due.open_reason, due.open_seconds) == (before.open_reason, before.open_seconds)
    assert await breaker.call(Dependency().returning()) == "ok"
    assert (await status(breaker_store)).state is CircuitState.CLOSED


@pytest.mark.parametrize("cause", ["closed", "threshold", "wait", "half-open", "forced"])
async def test_every_other_circuit_keeps_its_timing(
    breaker_store: BreakerStore,
    make_breaker: BreakerFactory,
    clock: FakeClock,
    force_mode: ForceMode,
    cause: str,
) -> None:
    breaker = make_breaker()
    match cause:
        case "closed":
            await fail_times(breaker, THRESHOLD - 1)
        case "threshold":
            await fail_times(breaker, THRESHOLD)
        case "wait":
            with pytest.raises(TransientError):
                await breaker.call(
                    Dependency().raising(TransientError("429", retry_after_seconds=30))
                )
        case _:
            with pytest.raises(EndpointUnavailableError):
                await breaker.call(Dependency().raising(EndpointUnavailableError("401")))
            if cause == "forced":
                await force_mode("gmail", BreakerMode.FORCED_OPEN, clock.now)
            else:
                clock.advance(900)
                await breaker_store.admit("gmail", now=clock.now, policy=POLICY)
    before = await status(breaker_store)
    now = clock.advance(5)

    assert not await breaker_store.end_endpoint_error_wait("gmail", now=now)

    assert await status(breaker_store) == before
