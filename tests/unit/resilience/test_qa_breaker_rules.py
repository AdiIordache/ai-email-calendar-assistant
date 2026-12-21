"""QA: documented rules that no other test held (found by changing the code and seeing it pass)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from assistant.ports import EndpointUnavailableError, TransientError
from assistant.resilience import BreakerMode, BreakerStore, CircuitState
from tests.unit.resilience.support import (
    POLICY,
    RESET,
    THRESHOLD,
    BreakerFactory,
    Dependency,
    FakeClock,
    ForceMode,
    fail_times,
    open_period,
    status,
)


@pytest.mark.parametrize("outcome", ["success", "failures"])
async def test_38_forced_closed_over_a_closed_circuit_keeps_its_count(
    breaker_store: BreakerStore,
    make_breaker: BreakerFactory,
    clock: FakeClock,
    force_mode: ForceMode,
    outcome: str,
) -> None:
    await fail_times(make_breaker(), THRESHOLD - 1)
    await force_mode("gmail", BreakerMode.FORCED_CLOSED, clock.now)
    before = await status(breaker_store)
    clock.advance(1)

    if outcome == "success":
        await make_breaker().call(Dependency().returning())
    else:
        await fail_times(make_breaker(), THRESHOLD)

    assert await status(breaker_store) == before


async def test_34_an_endpoint_error_with_a_longer_stated_wait_holds_for_that_wait(
    breaker_store: BreakerStore, make_breaker: BreakerFactory
) -> None:
    error = EndpointUnavailableError("no quota", retry_after_seconds=2000)

    with pytest.raises(EndpointUnavailableError):
        await make_breaker().call(Dependency().raising(error))

    current = await status(breaker_store)
    assert open_period(current) == 2000
    assert current.open_seconds == POLICY.endpoint_error_reset_seconds


async def test_34_an_endpoint_period_above_the_maximum_is_kept_by_failed_trials(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    breaker = make_breaker(policy=replace(POLICY, endpoint_error_reset_seconds=1800))

    for _ in range(2):
        with pytest.raises(EndpointUnavailableError):
            await breaker.call(Dependency().raising(EndpointUnavailableError("401")))
        current = await status(breaker_store)
        assert open_period(current) == 1800
        assert current.open_until is not None
        clock.set(current.open_until)


async def test_35_a_stated_wait_on_a_trial_keeps_the_count_and_doubles_the_period(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    breaker = make_breaker()
    await fail_times(breaker, THRESHOLD)
    before = await status(breaker_store)
    clock.advance(RESET)

    with pytest.raises(TransientError):
        await breaker.call(Dependency().raising(TransientError("429", retry_after_seconds=30)))

    current = await status(breaker_store)
    assert current.state is CircuitState.OPEN
    assert open_period(current) == 2 * RESET  # longer than the 30 s asked for
    assert current.consecutive_failures == before.consecutive_failures
    assert current.last_failure_at == before.last_failure_at
    clock.advance(2 * RESET)
    await fail_times(breaker, 1)  # the next trial fails: the period doubles from where it was
    assert open_period(await status(breaker_store)) == 4 * RESET


async def test_32_failed_trials_keep_counting_when_the_period_exceeds_the_failure_window(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    breaker = make_breaker()
    await fail_times(breaker, THRESHOLD)
    clock.advance(POLICY.failure_window_seconds + 1)

    await fail_times(breaker, 1)

    assert (await status(breaker_store)).consecutive_failures == THRESHOLD + 1
