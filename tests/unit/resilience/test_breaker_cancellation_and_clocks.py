"""Cancellation at awkward moments, what is logged, stale trials, wrong clocks,
short stated waits and why a circuit is open (rows 49 to 52 of docs/resilience.md)."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

import pytest

from assistant.ports import EndpointProblem, EndpointUnavailableError, TransientError
from assistant.resilience.circuit import CircuitOpenError
from assistant.resilience.rules import (
    Admission,
    BreakerMode,
    BreakerPolicy,
    BreakerStore,
    CircuitState,
    FailureKind,
    Transition,
    TransitionReason,
)
from tests.unit.resilience.support import (
    RESET,
    T0,
    THRESHOLD,
    TRIAL_TIMEOUT,
    BreakerFactory,
    DelegatingStore,
    Dependency,
    FakeClock,
    ForceMode,
    Gate,
    admit,
    fail_times,
    finish,
    in_flight,
    open_period,
    status,
)


class SlowAnswerStore(DelegatingStore):
    """Applies ``slow`` operations at once but holds back the answer, as a slow network does."""

    def __init__(self, inner: BreakerStore, slow: str) -> None:
        super().__init__(inner)
        self.slow = slow
        self.applied = asyncio.Event()
        self.answer = asyncio.Event()

    async def _hold(self, operation: str) -> None:
        if operation == self.slow:
            self.applied.set()
            await self.answer.wait()

    async def admit(self, name: str, *, now: datetime, policy: BreakerPolicy) -> Admission:
        admission = await super().admit(name, now=now, policy=policy)
        await self._hold("admit")
        return admission


class SlowRecordStore(DelegatingStore):
    """Holds back each result before it is stored; a cancelled operation stores nothing."""

    def __init__(self, inner: BreakerStore) -> None:
        super().__init__(inner)
        self.started = asyncio.Event()
        self.allow = asyncio.Event()

    async def record_success(
        self, name: str, *, now: datetime, trial_started_at: datetime | None
    ) -> Transition | None:
        self.started.set()
        await self.allow.wait()
        return await super().record_success(name, now=now, trial_started_at=trial_started_at)

    async def record_failure(
        self,
        name: str,
        *,
        now: datetime,
        policy: BreakerPolicy,
        trial_started_at: datetime | None,
        kind: FailureKind = FailureKind.TRANSIENT,
        wait_seconds: float = 0.0,
        reason: str | None = None,
    ) -> Transition | None:
        self.started.set()
        await self.allow.wait()
        return await super().record_failure(
            name,
            now=now,
            policy=policy,
            trial_started_at=trial_started_at,
            kind=kind,
            wait_seconds=wait_seconds,
            reason=reason,
        )


async def settle() -> None:
    """Let the background tasks of the breaker run to their end."""
    others = asyncio.all_tasks() - {asyncio.current_task()}
    if others:  # a connection pool's own tasks never end, hence the bound
        await asyncio.wait(others, timeout=0.5)


async def test_a_call_cancelled_while_it_is_being_admitted_as_the_trial_gives_the_lease_back(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    await fail_times(make_breaker(), THRESHOLD)
    clock.advance(RESET)
    slow, dependency = SlowAnswerStore(breaker_store, "admit"), Dependency()
    call = asyncio.create_task(make_breaker(store=slow).call(dependency.returning()))
    await slow.applied.wait()
    assert (await status(breaker_store)).trial_started_at == clock.now

    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    slow.answer.set()
    await settle()

    assert dependency.calls == 0
    assert (await status(breaker_store)).trial_started_at is None
    assert (await admit(breaker_store, clock.now)).is_trial


@pytest.mark.parametrize(
    ("outcome", "expected"), [("ok", CircuitState.CLOSED), ("fail", CircuitState.OPEN)]
)
async def test_a_trial_cancelled_while_its_result_is_recorded_does_not_keep_the_lease(
    breaker_store: BreakerStore,
    make_breaker: BreakerFactory,
    clock: FakeClock,
    outcome: str,
    expected: CircuitState,
) -> None:
    await fail_times(make_breaker(), THRESHOLD)
    clock.advance(RESET)
    slow, dependency = SlowRecordStore(breaker_store), Dependency()
    fn = dependency.returning() if outcome == "ok" else dependency.raising(TransientError("503"))
    call = asyncio.create_task(make_breaker(store=slow).call(fn))
    await slow.started.wait()

    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    slow.allow.set()
    await settle()

    current = await status(breaker_store)
    assert current.trial_started_at is None
    assert current.state is expected


async def test_a_raising_on_change_does_not_log_the_dependencys_error(
    make_breaker: BreakerFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """The error may quote what the provider echoed back, that is, text of the email."""

    def broken(name: str, old: CircuitState, new: CircuitState, reason: TransitionReason) -> None:
        raise RuntimeError("metrics backend down")

    breaker = make_breaker(on_change=broken)

    with caplog.at_level(logging.DEBUG), pytest.raises(EndpointUnavailableError):
        await breaker.call(
            Dependency().raising(EndpointUnavailableError("echo: confidential words"))
        )

    assert "metrics backend down" in caplog.text
    assert "confidential words" not in caplog.text


# ------------------------------------------------------------- stale trials, waits and clocks


async def test_49_a_stale_trials_late_result_does_not_decide_for_the_current_trial(
    breaker_store: BreakerStore,
    make_breaker: BreakerFactory,
    clock: FakeClock,
) -> None:
    await fail_times(make_breaker(), THRESHOLD)
    clock.advance(RESET)
    stale_gate, current_gate = Gate(), Gate()
    stale = await in_flight(make_breaker(), stale_gate)
    clock.advance(TRIAL_TIMEOUT)
    current = await in_flight(make_breaker(), current_gate)
    before = await status(breaker_store)

    stale_gate.fail(TransientError("timed out long ago"))
    with pytest.raises(TransientError):
        await stale
    assert await status(breaker_store) == before
    current_gate.succeed()
    await current

    assert (await status(breaker_store)).state is CircuitState.CLOSED


async def test_49_a_stale_trials_late_success_does_not_close_the_circuit(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    await fail_times(make_breaker(), THRESHOLD)
    clock.advance(RESET)
    stale_gate, current_gate = Gate(), Gate()
    stale = await in_flight(make_breaker(), stale_gate)
    clock.advance(TRIAL_TIMEOUT)
    current = await in_flight(make_breaker(), current_gate)

    stale_gate.succeed()
    await stale
    assert (await status(breaker_store)).state is CircuitState.HALF_OPEN
    current_gate.fail(TransientError("down again"))
    with pytest.raises(TransientError):
        await current

    assert (await status(breaker_store)).state is CircuitState.OPEN


async def test_50_a_service_that_always_asks_for_a_short_wait_is_backed_off_from(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    breaker, dependency = make_breaker(), Dependency()
    periods: list[float] = []

    for _ in range(8):
        with pytest.raises(TransientError):
            await breaker.call(dependency.raising(TransientError("503", retry_after_seconds=1)))
        current = await status(breaker_store)
        periods.append(open_period(current))
        assert current.open_until is not None
        clock.set(current.open_until)

    assert periods == [1, 60, 120, 240, 480, 900, 900, 900]
    assert dependency.calls == 8


async def test_50_a_longer_stated_wait_on_a_failed_trial_is_honoured(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    await fail_times(make_breaker(), THRESHOLD)
    clock.advance(RESET)

    with pytest.raises(TransientError):
        await make_breaker().call(
            Dependency().raising(TransientError("429", retry_after_seconds=2000))
        )

    current = await status(breaker_store)
    assert open_period(current) == 2000
    assert current.open_seconds == 2 * RESET


async def test_51_a_worker_whose_clock_is_a_day_ahead_blocks_the_others_for_one_period_at_most(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    await fail_times(make_breaker(clock=FakeClock(T0 + timedelta(days=1))), THRESHOLD)
    breaker, dependency = make_breaker(), Dependency()

    with pytest.raises(CircuitOpenError) as refused:
        await breaker.call(dependency.returning())
    assert refused.value.retry_after_seconds == RESET
    clock.advance(RESET - 0.001)
    with pytest.raises(CircuitOpenError) as refused:
        await breaker.call(dependency.returning())
    assert refused.value.retry_after_seconds == pytest.approx(0.001)
    clock.advance(0.001)

    assert await breaker.call(dependency.returning("back")) == "back"
    assert (await status(breaker_store)).state is CircuitState.CLOSED


async def test_51_a_trial_lease_from_a_clock_a_day_ahead_does_not_block_the_others(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    await fail_times(make_breaker(), THRESHOLD)
    crashed = await admit(breaker_store, T0 + timedelta(days=1))  # never reports back
    assert crashed.is_trial
    clock.advance(RESET)

    assert await make_breaker().call(Dependency().returning("back")) == "back"


@pytest.mark.parametrize("ahead", [1.0, TRIAL_TIMEOUT - 0.001])
async def test_51_a_small_clock_difference_leaves_a_fresh_lease_alone(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock, ahead: float
) -> None:
    await fail_times(make_breaker(), THRESHOLD)
    clock.advance(RESET)
    assert (await admit(breaker_store, clock.now + timedelta(seconds=ahead))).is_trial

    with pytest.raises(CircuitOpenError) as refused:
        await make_breaker().call(Dependency().returning())

    assert refused.value.retry_after_seconds == TRIAL_TIMEOUT  # never more than a whole lease


# ---------------------------------------------------------------------------- why it is open


@pytest.mark.parametrize(
    ("error", "calls", "reason"),
    [
        (TransientError("secret words"), THRESHOLD, "3 failures in a row"),
        (TransientError("secret words", retry_after_seconds=30), 1, "asked to wait 30 s"),
        (EndpointUnavailableError("secret words"), 1, "endpoint unavailable"),
        (
            EndpointUnavailableError("secret words", problem=EndpointProblem.AUTHENTICATION),
            1,
            "endpoint unavailable: authentication",
        ),
    ],
)
async def test_52_a_refusal_names_why_the_circuit_opened(
    breaker_store: BreakerStore,
    make_breaker: BreakerFactory,
    clock: FakeClock,
    error: Exception,
    calls: int,
    reason: str,
) -> None:
    for _ in range(calls):
        with pytest.raises(type(error)):
            await make_breaker().call(Dependency().raising(error))

    with pytest.raises(CircuitOpenError) as refused:
        await make_breaker().call(Dependency().returning())

    assert refused.value.reason == reason
    assert f"({reason})" in str(refused.value)
    assert "secret" not in str(refused.value)
    assert (await status(breaker_store)).open_reason == reason
    until = (await status(breaker_store)).open_until
    assert until is not None
    clock.set(until)
    trial = await in_flight(make_breaker(), Gate())
    with pytest.raises(CircuitOpenError) as refused:  # while half-open: still why it opened
        await make_breaker().call(Dependency().returning())
    assert refused.value.reason == reason
    await finish(trial)


async def test_52_a_failed_trial_updates_the_reason_and_closing_clears_it(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    await fail_times(make_breaker(), THRESHOLD)
    clock.advance(RESET)
    await fail_times(make_breaker(), 1)
    assert (await status(breaker_store)).open_reason == "4 failures in a row"
    clock.advance(2 * RESET)

    await make_breaker().call(Dependency().returning())

    assert (await status(breaker_store)).open_reason is None


async def test_52_a_forced_open_circuit_says_so(
    make_breaker: BreakerFactory, clock: FakeClock, force_mode: ForceMode
) -> None:
    await force_mode("gmail", BreakerMode.FORCED_OPEN, clock.now)

    with pytest.raises(CircuitOpenError) as refused:
        await make_breaker().call(Dependency().returning())

    assert refused.value.reason == "forced open by an operator"


def test_52_the_reason_is_optional() -> None:
    refused = CircuitOpenError("gmail", 30.0)

    assert refused.reason is None
    assert str(refused) == "circuit breaker 'gmail' refused the call; next trial in 30.0 s"
