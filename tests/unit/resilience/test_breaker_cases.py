"""The circuit-breaker cases of docs/resilience.md, each against both stores.

Each test's name starts with its row number in the case table. Threshold 3, failure window
600 s, first open period 60 s (at most 900 s), endpoint-error period 900 s, trial lease
120 s, and a fake clock starting at T0.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import cast

import pytest

from assistant.ports import EndpointUnavailableError, PermanentError, TransientError
from assistant.resilience.circuit import CircuitBreaker, CircuitOpenError
from assistant.resilience.rules import BreakerMode, BreakerStore, CircuitState, TransitionReason
from assistant.store.breakers import MemoryBreakerStore, PostgresBreakerStore
from assistant.store.postgres import Pool
from tests.unit.resilience.support import (
    POLICY,
    RESET,
    T0,
    THRESHOLD,
    TRIAL_TIMEOUT,
    BreakerFactory,
    Dependency,
    FailingRecordStore,
    FakeClock,
    ForceMode,
    Gate,
    SlowReleaseStore,
    UnavailableStore,
    admit,
    fail_times,
    finish,
    in_flight,
    open_period,
    status,
)

CLOSED, OPEN, HALF_OPEN = CircuitState.CLOSED, CircuitState.OPEN, CircuitState.HALF_OPEN

type Change = tuple[str, CircuitState, CircuitState, TransitionReason]
type OnChange = Callable[[str, CircuitState, CircuitState, TransitionReason], None]


def seconds(value: float) -> timedelta:
    return timedelta(seconds=value)


def recorder(changes: list[Change]) -> OnChange:
    def on_change(
        name: str, old: CircuitState, new: CircuitState, reason: TransitionReason
    ) -> None:
        changes.append((name, old, new, reason))

    return on_change


async def open_circuit(make_breaker: BreakerFactory, clock: FakeClock) -> datetime:
    """Open the gmail circuit with failures at the current time; return that time."""
    await fail_times(make_breaker(), THRESHOLD)
    return clock.now


def warnings_about(caplog: pytest.LogCaptureFixture, name: str) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "assistant.resilience"
        and record.levelno == logging.WARNING
        and name in record.getMessage()
    ]


async def test_01_success_while_closed_stays_closed_with_no_failures(
    breaker_store: BreakerStore, make_breaker: BreakerFactory
) -> None:
    dependency = Dependency()

    assert await make_breaker().call(dependency.returning("labels applied")) == "labels applied"

    current = await status(breaker_store)
    assert current.state is CLOSED
    assert current.mode is BreakerMode.AUTO
    assert current.consecutive_failures == 0
    assert current.opened_at is None
    assert dependency.calls == 1


async def test_02_failures_below_the_threshold_count_up_and_a_success_resets_them(
    breaker_store: BreakerStore, make_breaker: BreakerFactory
) -> None:
    breaker, dependency = make_breaker(), Dependency()
    counts: list[int] = []

    for outcome in ["fail", "fail", "ok", "fail", "fail"]:
        if outcome == "ok":
            await breaker.call(dependency.returning())
        else:
            with pytest.raises(TransientError):
                await breaker.call(dependency.raising(TransientError("timeout")))
        counts.append((await status(breaker_store)).consecutive_failures)

    assert counts == [1, 2, 0, 1, 2]
    assert (await status(breaker_store)).state is CLOSED
    assert dependency.calls == 5


async def test_03_the_failure_that_reaches_the_threshold_opens_and_the_next_call_is_refused(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    breaker, dependency = make_breaker(), Dependency()
    await fail_times(breaker, THRESHOLD - 1)
    opening = clock.advance(5)

    with pytest.raises(TransientError):
        await breaker.call(dependency.raising(TransientError("503")))

    current = await status(breaker_store)
    assert current.state is OPEN
    assert current.opened_at == opening
    assert current.open_until == opening + seconds(RESET)
    assert current.open_seconds == RESET
    assert current.consecutive_failures == THRESHOLD
    assert current.last_failure_at == opening
    with pytest.raises(CircuitOpenError):
        await breaker.call(dependency.returning())
    assert dependency.calls == 1


async def test_04_open_one_millisecond_before_the_period_ends_refuses_with_the_time_left(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    opened = await open_circuit(make_breaker, clock)
    clock.set(opened + seconds(RESET) - timedelta(milliseconds=1))
    dependency = Dependency()

    with pytest.raises(CircuitOpenError) as refused:
        await make_breaker().call(dependency.returning())

    assert refused.value.retry_after_seconds == pytest.approx(0.001)
    admission = await admit(breaker_store, clock.now)
    assert not admission.admitted
    assert admission.state is OPEN
    assert admission.retry_after_seconds == pytest.approx(0.001)
    assert (await status(breaker_store)).state is OPEN
    assert dependency.calls == 0


@pytest.mark.parametrize("after_opening", [RESET, RESET + 30])
async def test_05_open_at_and_after_the_period_admits_the_first_caller_as_the_trial(
    breaker_store: BreakerStore,
    make_breaker: BreakerFactory,
    clock: FakeClock,
    after_opening: float,
) -> None:
    opened = await open_circuit(make_breaker, clock)
    clock.set(opened + seconds(after_opening))
    gate = Gate()

    trial = await in_flight(make_breaker(), gate)

    current = await status(breaker_store)
    assert current.state is HALF_OPEN
    assert current.trial_started_at == clock.now
    gate.succeed()
    assert await trial == "ok"


async def test_05_at_the_end_of_the_period_the_store_admits_the_caller_as_the_trial(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    opened = await open_circuit(make_breaker, clock)

    admission = await admit(breaker_store, opened + seconds(RESET))

    assert admission.admitted
    assert admission.is_trial
    assert admission.state is HALF_OPEN
    assert admission.retry_after_seconds == 0
    assert admission.trial_started_at == opened + seconds(RESET)
    assert admission.transition is not None
    assert admission.transition.reason is TransitionReason.TRIAL_STARTED


async def test_06_a_successful_trial_closes_the_circuit_and_calls_flow_again(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    opened = await open_circuit(make_breaker, clock)
    clock.set(opened + seconds(RESET))
    breaker, dependency = make_breaker(), Dependency()

    assert await breaker.call(dependency.returning("trial")) == "trial"

    current = await status(breaker_store)
    assert current.state is CLOSED
    assert current.consecutive_failures == 0
    assert current.opened_at is None
    assert current.open_until is None
    assert current.open_seconds is None
    assert current.trial_started_at is None
    for _ in range(3):
        assert await breaker.call(dependency.returning()) == "ok"
    assert dependency.calls == 4


async def test_07_a_failed_trial_reopens_for_twice_the_period_from_the_failure(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    opened = await open_circuit(make_breaker, clock)
    clock.set(opened + seconds(RESET))
    gate, breaker = Gate(), make_breaker()
    trial = await in_flight(breaker, gate)
    failed_at = clock.advance(5)

    gate.fail(TransientError("still down"))
    with pytest.raises(TransientError, match="still down"):
        await trial

    current = await status(breaker_store)
    assert current.state is OPEN
    assert current.opened_at == failed_at
    assert current.open_until == failed_at + seconds(2 * RESET)
    assert current.trial_started_at is None
    assert current.consecutive_failures == THRESHOLD + 1
    clock.set(failed_at + seconds(2 * RESET) - timedelta(milliseconds=1))
    with pytest.raises(CircuitOpenError):
        await breaker.call(Dependency().returning())
    clock.set(failed_at + seconds(2 * RESET))
    assert await breaker.call(Dependency().returning()) == "ok"


async def test_08_a_second_caller_is_refused_while_the_trial_is_in_flight(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    opened = await open_circuit(make_breaker, clock)
    clock.set(opened + seconds(RESET))
    gate = Gate()
    trial = await in_flight(make_breaker(), gate)
    clock.advance(5)
    dependency = Dependency()

    with pytest.raises(CircuitOpenError) as refused:
        await make_breaker().call(dependency.returning())

    assert dependency.calls == 0
    assert refused.value.retry_after_seconds == pytest.approx(TRIAL_TIMEOUT - 5)
    assert (await status(breaker_store)).state is HALF_OPEN
    gate.succeed()
    await trial


async def test_09_a_cancelled_trial_gives_its_lease_back_and_the_next_caller_is_the_trial(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    opened = await open_circuit(make_breaker, clock)
    clock.set(opened + seconds(RESET))
    trial = await in_flight(make_breaker(), Gate())

    trial.cancel()
    with pytest.raises(asyncio.CancelledError):
        await trial

    current = await status(breaker_store)
    assert current.state is HALF_OPEN
    assert current.trial_started_at is None
    clock.advance(1)
    dependency = Dependency()
    assert await make_breaker().call(dependency.returning()) == "ok"
    assert dependency.calls == 1
    assert (await status(breaker_store)).state is CLOSED  # only a trial closes the circuit


async def test_10_a_crashed_trials_lease_is_taken_over_after_the_lease_expires(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    opened = await open_circuit(make_breaker, clock)
    lease = clock.set(opened + seconds(RESET))
    stuck = await in_flight(make_breaker(), Gate())  # the holder never reports back
    dependency = Dependency()

    clock.set(lease + seconds(TRIAL_TIMEOUT) - timedelta(milliseconds=1))
    with pytest.raises(CircuitOpenError):
        await make_breaker().call(dependency.returning())
    clock.set(lease + seconds(TRIAL_TIMEOUT))
    admission = await admit(breaker_store, clock.now)

    assert admission.admitted
    assert admission.is_trial
    assert admission.trial_started_at == clock.now
    assert admission.transition is None  # still half-open: a new holder, not a new state
    assert dependency.calls == 0
    await finish(stuck)


async def test_11_a_permanent_error_propagates_and_counts_as_a_success(
    breaker_store: BreakerStore, make_breaker: BreakerFactory
) -> None:
    breaker, dependency = make_breaker(), Dependency()
    await fail_times(breaker, THRESHOLD - 1)
    error = PermanentError("400 invalid label name")

    for _ in range(THRESHOLD * 2):
        with pytest.raises(PermanentError) as raised:
            await breaker.call(dependency.raising(error))
        assert raised.value is error

    current = await status(breaker_store)
    assert current.state is CLOSED
    assert current.consecutive_failures == 0
    assert dependency.calls == THRESHOLD * 2


@pytest.mark.parametrize("late_outcome", ["failure", "success"])
async def test_12_a_late_result_from_a_call_admitted_before_the_circuit_opened_changes_nothing(
    breaker_store: BreakerStore,
    make_breaker: BreakerFactory,
    clock: FakeClock,
    late_outcome: str,
) -> None:
    gate = Gate()
    late = await in_flight(make_breaker(), gate)
    opened = clock.advance(1)
    await fail_times(make_breaker(), THRESHOLD)
    before = await status(breaker_store)
    clock.advance(5)

    if late_outcome == "failure":
        gate.fail(TransientError("timed out"))
        with pytest.raises(TransientError):
            await late
    else:
        gate.succeed()
        assert await late == "ok"

    after = await status(breaker_store)
    assert after == before
    assert after.state is OPEN
    assert after.opened_at == opened
    assert after.consecutive_failures == THRESHOLD


async def test_13_on_change_is_called_once_per_transition_in_order_with_its_reason(
    make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    changes: list[Change] = []
    breaker = make_breaker(on_change=recorder(changes))

    await fail_times(breaker, THRESHOLD)
    for _ in range(2):
        with pytest.raises(CircuitOpenError):
            await breaker.call(Dependency().returning())
    clock.advance(RESET)
    await breaker.call(Dependency().returning())
    await breaker.call(Dependency().returning())

    assert changes == [
        ("gmail", CLOSED, OPEN, TransitionReason.THRESHOLD),
        ("gmail", OPEN, HALF_OPEN, TransitionReason.TRIAL_STARTED),
        ("gmail", HALF_OPEN, CLOSED, TransitionReason.TRIAL_SUCCEEDED),
    ]


async def test_13_only_the_call_that_made_a_transition_reports_it(
    make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    first: list[Change] = []
    second: list[Change] = []
    worker_1 = make_breaker(on_change=recorder(first))
    worker_2 = make_breaker(on_change=recorder(second))

    await fail_times(worker_1, THRESHOLD)
    with pytest.raises(CircuitOpenError):
        await worker_2.call(Dependency().returning())
    clock.advance(RESET)
    await worker_2.call(Dependency().returning())

    assert first == [("gmail", CLOSED, OPEN, TransitionReason.THRESHOLD)]
    assert second == [
        ("gmail", OPEN, HALF_OPEN, TransitionReason.TRIAL_STARTED),
        ("gmail", HALF_OPEN, CLOSED, TransitionReason.TRIAL_SUCCEEDED),
    ]


async def test_13_a_raising_on_change_does_not_break_the_call(
    breaker_store: BreakerStore,
    make_breaker: BreakerFactory,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken_callback(
        name: str, old: CircuitState, new: CircuitState, reason: TransitionReason
    ) -> None:
        raise RuntimeError("metrics backend down")

    breaker, dependency = make_breaker(on_change=broken_callback), Dependency()
    error = TransientError("503")

    with caplog.at_level(logging.WARNING, logger="assistant.resilience"):
        for _ in range(THRESHOLD):
            with pytest.raises(TransientError) as raised:
                await breaker.call(dependency.raising(error))
            assert raised.value is error
        clock.advance(RESET)
        assert await breaker.call(dependency.returning("back")) == "back"

    assert (await status(breaker_store)).state is CLOSED
    assert any("on_change" in message for message in warnings_about(caplog, "gmail"))


@pytest.mark.parametrize("outcome", ["success", "failure"])
async def test_14_an_unavailable_breaker_database_lets_the_call_through_and_records_nothing(
    unavailable_store: BreakerStore,
    caplog: pytest.LogCaptureFixture,
    outcome: str,
) -> None:
    breaker = CircuitBreaker("gmail", unavailable_store, POLICY, clock=FakeClock())
    dependency = Dependency()
    error = TransientError("503")

    with caplog.at_level(logging.WARNING, logger="assistant.resilience"):
        if outcome == "success":
            assert await breaker.call(dependency.returning("sent")) == "sent"
        else:
            with pytest.raises(TransientError) as raised:
                await breaker.call(dependency.raising(error))
            assert raised.value is error

    assert dependency.calls == 1
    if isinstance(unavailable_store, UnavailableStore):
        assert unavailable_store.calls == 1  # the admit only: no bookkeeping afterwards
    assert len(warnings_about(caplog, "gmail")) == 1


async def test_15_an_unknown_breaker_behaves_as_closed_and_creates_its_row(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    assert "brand_new" not in await breaker_store.snapshot()

    assert await make_breaker("brand_new").call(Dependency().returning()) == "ok"

    current = await status(breaker_store, "brand_new")
    assert current.state is CLOSED
    assert current.mode is BreakerMode.AUTO
    assert current.consecutive_failures == 0
    assert current.updated_at == clock.now


async def test_15_the_store_admits_an_unknown_breaker_as_closed(
    breaker_store: BreakerStore,
) -> None:
    admission = await admit(breaker_store, T0, name="never_seen")

    assert admission.admitted
    assert not admission.is_trial
    assert admission.state is CLOSED
    assert admission.trial_started_at is None
    assert admission.transition is None
    assert (await status(breaker_store, "never_seen")).state is CLOSED


@pytest.mark.parametrize("error", [TimeoutError("read timed out"), ConnectionResetError(104)])
async def test_22_timeout_and_connection_errors_count_as_failures_and_propagate_unchanged(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, error: Exception
) -> None:
    breaker = make_breaker()
    await fail_times(breaker, THRESHOLD - 1)

    with pytest.raises(type(error)) as raised:
        await breaker.call(Dependency().raising(error))

    assert raised.value is error
    assert (await status(breaker_store)).state is OPEN


async def test_23_another_exception_is_not_counted(
    breaker_store: BreakerStore, make_breaker: BreakerFactory
) -> None:
    breaker = make_breaker()
    await fail_times(breaker, THRESHOLD - 1)
    before = await status(breaker_store)
    error = ValueError("bug in the adapter")

    with pytest.raises(ValueError, match="bug in the adapter") as raised:
        await breaker.call(Dependency().raising(error))

    assert raised.value is error
    assert await status(breaker_store) == before


async def test_23_another_exception_in_a_trial_gives_the_lease_back(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    opened = await open_circuit(make_breaker, clock)
    clock.set(opened + seconds(RESET))

    with pytest.raises(ValueError, match="bug"):
        await make_breaker().call(Dependency().raising(ValueError("bug")))

    current = await status(breaker_store)
    assert current.state is HALF_OPEN
    assert current.trial_started_at is None
    assert (await admit(breaker_store, clock.now)).is_trial


async def test_24_a_cancelled_ordinary_call_reports_nothing(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    breaker = make_breaker()
    await fail_times(breaker, THRESHOLD - 1)
    before = await status(breaker_store)
    call = await in_flight(breaker, Gate())
    clock.advance(1)

    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    assert await status(breaker_store) == before


async def test_25_a_trial_cancelled_again_during_its_release_still_gives_the_lease_back(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    opened = await open_circuit(make_breaker, clock)
    clock.set(opened + seconds(RESET))
    slow = SlowReleaseStore(breaker_store)
    trial = await in_flight(make_breaker(store=slow), Gate())

    trial.cancel()
    await slow.release_started.wait()
    trial.cancel()
    with pytest.raises(asyncio.CancelledError):
        await trial
    slow.allow_release.set()
    await slow.release_finished.wait()

    assert (await status(breaker_store)).trial_started_at is None
    assert (await admit(breaker_store, clock.now)).is_trial


async def test_26_a_stale_trial_cancelled_after_a_takeover_leaves_the_new_lease_alone(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    opened = await open_circuit(make_breaker, clock)
    clock.set(opened + seconds(RESET))
    stale = await in_flight(make_breaker(), Gate())
    takeover = clock.advance(TRIAL_TIMEOUT)
    current_gate = Gate()
    current = await in_flight(make_breaker(), current_gate)

    stale.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stale
    clock.advance(1)

    assert (await status(breaker_store)).trial_started_at == takeover
    with pytest.raises(CircuitOpenError):
        await make_breaker().call(Dependency().returning())
    current_gate.succeed()
    await current


async def test_27_a_late_trial_result_after_the_circuit_closed_is_ignored(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    opened = await open_circuit(make_breaker, clock)
    clock.set(opened + seconds(RESET))
    stale_gate = Gate()
    stale = await in_flight(make_breaker(), stale_gate)
    clock.advance(TRIAL_TIMEOUT)
    await make_breaker().call(Dependency().returning())  # takes over and closes
    closed = await status(breaker_store)
    clock.advance(1)

    stale_gate.fail(TransientError("finally timed out"))
    with pytest.raises(TransientError):
        await stale

    assert await status(breaker_store) == closed
    assert closed.state is CLOSED
    assert closed.consecutive_failures == 0


async def test_28_a_failed_record_after_a_success_returns_the_result_and_logs(
    breaker_store: BreakerStore,
    make_breaker: BreakerFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    breaker = make_breaker(store=FailingRecordStore(breaker_store))

    with caplog.at_level(logging.WARNING, logger="assistant.resilience"):
        assert await breaker.call(Dependency().returning("sent")) == "sent"

    assert len(warnings_about(caplog, "gmail")) == 1


async def test_28_a_failed_record_after_a_failure_raises_the_calls_own_error_and_logs(
    breaker_store: BreakerStore,
    make_breaker: BreakerFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    breaker = make_breaker(store=FailingRecordStore(breaker_store))
    error = TransientError("503 from the service")

    with (
        caplog.at_level(logging.WARNING, logger="assistant.resilience"),
        pytest.raises(TransientError) as raised,
    ):
        await breaker.call(Dependency().raising(error))

    assert raised.value is error
    assert len(warnings_about(caplog, "gmail")) == 1


async def test_29_the_refusal_is_transient_and_names_the_dependency_the_reason_and_the_seconds(
    make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    opened = await open_circuit(make_breaker, clock)
    clock.set(opened + seconds(30))

    with pytest.raises(CircuitOpenError) as refused:
        await make_breaker().call(Dependency().returning())

    assert str(refused.value) == (
        "circuit breaker 'gmail' refused the call (3 failures in a row); next trial in 30.0 s"
    )
    assert refused.value.name == "gmail"
    assert isinstance(refused.value, TransientError)
    assert refused.value.retry_after_seconds == 30


async def test_30_the_stores_refuse_naive_times(breaker_store: BreakerStore) -> None:
    naive = datetime(2026, 12, 21, 9, 0)  # naive on purpose

    with pytest.raises(PermanentError, match="timezone-aware"):
        await breaker_store.admit("gmail", now=naive, policy=POLICY)
    with pytest.raises(PermanentError, match="timezone-aware"):
        await breaker_store.record_success("gmail", now=naive, trial_started_at=None)
    with pytest.raises(PermanentError, match="timezone-aware"):
        await breaker_store.record_failure("gmail", now=naive, policy=POLICY, trial_started_at=None)
    with pytest.raises(PermanentError, match="timezone-aware"):
        await breaker_store.release_trial("gmail", now=naive, trial_started_at=T0)
    assert await breaker_store.snapshot() == {}


async def test_30_a_breaker_refuses_a_clock_with_naive_times(
    breaker_store: BreakerStore, make_breaker: BreakerFactory
) -> None:
    breaker = make_breaker(clock=lambda: datetime(2026, 12, 21, 9, 0))
    dependency = Dependency()

    with pytest.raises(ValueError, match="timezone-aware"):
        await breaker.call(dependency.returning())

    assert dependency.calls == 0
    assert await breaker_store.snapshot() == {}


async def test_31_a_failure_long_after_the_previous_one_starts_a_new_count(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    breaker = make_breaker()
    await fail_times(breaker, THRESHOLD - 1)
    late = clock.advance(601)

    await fail_times(breaker, 1)

    current = await status(breaker_store)
    assert current.state is CLOSED
    assert current.consecutive_failures == 1
    assert current.last_failure_at == late


async def test_31_a_failure_at_the_edge_of_the_window_still_counts(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    breaker = make_breaker()
    await fail_times(breaker, THRESHOLD - 1)
    clock.advance(600)

    await fail_times(breaker, 1)

    current = await status(breaker_store)
    assert current.state is OPEN
    assert current.consecutive_failures == THRESHOLD


async def test_32_each_failed_trial_doubles_the_open_period_up_to_the_maximum(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    changes: list[Change] = []
    breaker = make_breaker(on_change=recorder(changes))
    await fail_times(breaker, THRESHOLD)
    periods: list[float] = []

    for _ in range(6):
        current = await status(breaker_store)
        periods.append(open_period(current))
        assert current.open_seconds == periods[-1]
        assert current.open_until is not None
        clock.set(current.open_until)
        await fail_times(breaker, 1)  # the trial fails

    assert periods == [60, 120, 240, 480, 900, 900]
    assert changes[-1] == ("gmail", HALF_OPEN, OPEN, TransitionReason.TRIAL_FAILED)


async def test_33_closing_resets_the_open_period(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    breaker = make_breaker()
    await fail_times(breaker, THRESHOLD)
    for _ in range(2):
        until = (await status(breaker_store)).open_until
        assert until is not None
        clock.set(until)
        await fail_times(breaker, 1)
    assert open_period(await status(breaker_store)) == 240
    until = (await status(breaker_store)).open_until
    assert until is not None
    clock.set(until)
    await breaker.call(Dependency().returning())  # the trial succeeds

    await fail_times(breaker, THRESHOLD)

    assert open_period(await status(breaker_store)) == RESET


async def test_34_an_endpoint_error_opens_the_circuit_at_once_for_the_long_period(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    changes: list[Change] = []
    breaker = make_breaker(on_change=recorder(changes))
    error = EndpointUnavailableError("401 key rejected")

    with pytest.raises(EndpointUnavailableError) as raised:
        await breaker.call(Dependency().raising(error))

    assert raised.value is error
    current = await status(breaker_store)
    assert current.state is OPEN
    assert current.consecutive_failures == 1
    assert open_period(current) == 900
    assert changes == [("gmail", CLOSED, OPEN, TransitionReason.ENDPOINT_ERROR)]
    for trial_error in [EndpointUnavailableError("still"), TransientError("503")]:
        assert current.open_until is not None
        clock.set(current.open_until)
        with pytest.raises(TransientError):
            await breaker.call(Dependency().raising(trial_error))
        current = await status(breaker_store)
        assert open_period(current) == 900  # capped at max(900, 900)


async def test_34_repeated_endpoint_errors_double_up_to_the_larger_cap(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    breaker = make_breaker(policy=replace(POLICY, endpoint_error_reset_seconds=300))
    periods: list[float] = []

    for _ in range(4):
        with pytest.raises(EndpointUnavailableError):
            await breaker.call(Dependency().raising(EndpointUnavailableError("no quota")))
        current = await status(breaker_store)
        periods.append(open_period(current))
        assert current.open_until is not None
        clock.set(current.open_until)

    assert periods == [300, 600, 900, 900]


async def test_35_a_server_stated_wait_blocks_calls_without_counting(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    changes: list[Change] = []
    breaker = make_breaker(on_change=recorder(changes))
    await fail_times(breaker, THRESHOLD - 1)
    error = TransientError("429 rate limited", retry_after_seconds=30)
    limited_at = clock.advance(1)

    with pytest.raises(TransientError) as raised:
        await breaker.call(Dependency().raising(error))

    assert raised.value is error
    current = await status(breaker_store)
    assert current.consecutive_failures == THRESHOLD - 1
    assert current.state is OPEN
    assert current.open_until == limited_at + seconds(30)
    assert changes == [("gmail", CLOSED, OPEN, TransitionReason.RETRY_AFTER)]
    clock.advance(29)
    with pytest.raises(CircuitOpenError) as refused:
        await breaker.call(Dependency().returning())
    assert refused.value.retry_after_seconds == pytest.approx(1)
    clock.advance(1)
    assert await breaker.call(Dependency().returning("back")) == "back"
    assert (await status(breaker_store)).state is CLOSED


@pytest.mark.parametrize("wait", [0.0, -5.0, float("nan")])
async def test_35_a_stated_wait_that_is_not_positive_counts_as_an_ordinary_failure(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, wait: float
) -> None:
    breaker = make_breaker()

    with pytest.raises(TransientError):
        await breaker.call(Dependency().raising(TransientError("429", retry_after_seconds=wait)))

    current = await status(breaker_store)
    assert current.state is CLOSED
    assert current.consecutive_failures == 1


@pytest.mark.parametrize("wait", [86400.0, float("inf")])
async def test_36_a_server_stated_wait_is_capped_at_an_hour(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, wait: float
) -> None:
    with pytest.raises(TransientError):
        await make_breaker().call(
            Dependency().raising(TransientError("429", retry_after_seconds=wait))
        )

    assert open_period(await status(breaker_store)) == 3600


async def test_37_forced_open_refuses_every_call_and_leaves_the_state_alone(
    breaker_store: BreakerStore,
    make_breaker: BreakerFactory,
    clock: FakeClock,
    force_mode: ForceMode,
) -> None:
    await force_mode("gmail", BreakerMode.FORCED_OPEN, clock.now)
    dependency = Dependency()

    for _ in range(3):
        with pytest.raises(CircuitOpenError) as refused:
            await make_breaker().call(dependency.returning())
        assert refused.value.retry_after_seconds == RESET
        clock.advance(RESET * 10)

    assert dependency.calls == 0
    current = await status(breaker_store)
    assert current.mode is BreakerMode.FORCED_OPEN
    assert current.state is CLOSED


async def test_38_forced_closed_admits_every_call_and_records_nothing(
    breaker_store: BreakerStore,
    make_breaker: BreakerFactory,
    clock: FakeClock,
    force_mode: ForceMode,
) -> None:
    await open_circuit(make_breaker, clock)
    before = await status(breaker_store)
    await force_mode("gmail", BreakerMode.FORCED_CLOSED, clock.now)
    breaker, dependency = make_breaker(), Dependency()

    for _ in range(THRESHOLD * 2):
        with pytest.raises(TransientError):
            await breaker.call(dependency.raising(TransientError("503")))
    assert await breaker.call(dependency.returning()) == "ok"
    await force_mode("gmail", BreakerMode.AUTO, clock.now)

    assert dependency.calls == THRESHOLD * 2 + 1
    after = await status(breaker_store)
    assert replace(after, updated_at=before.updated_at) == before
    with pytest.raises(CircuitOpenError):
        await breaker.call(dependency.returning())


async def test_39_an_unavailable_store_never_counts_and_warns_once_a_minute(
    clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    store = UnavailableStore(TransientError)
    breaker = CircuitBreaker("calendar", store, POLICY, clock=clock)
    dependency = Dependency()

    with caplog.at_level(logging.WARNING, logger="assistant.resilience"):
        for _ in range(THRESHOLD * 3):
            with pytest.raises(TransientError):
                await breaker.call(dependency.raising(TransientError("503")))
            clock.advance(5)
        first_minute = len(warnings_about(caplog, "calendar"))
        clock.advance(60)
        await breaker.call(dependency.returning())

    assert dependency.calls == THRESHOLD * 3 + 1
    assert store.calls == THRESHOLD * 3 + 1  # admits only: nothing was ever recorded
    assert first_minute == 1
    assert len(warnings_about(caplog, "calendar")) == 2


async def test_40_a_database_that_never_answers_fails_open_after_the_timeout() -> None:
    """The server-side statement timeout cannot help when the server is unreachable."""

    class SilentPool:
        @contextlib.asynccontextmanager
        async def connection(self, **options: float) -> AsyncIterator[None]:
            await asyncio.Event().wait()
            yield

    store = PostgresBreakerStore(cast(Pool, SilentPool()), timeout_seconds=0.01)
    dependency = Dependency()

    async with asyncio.timeout(5):
        result = await CircuitBreaker("gmail", store, POLICY).call(dependency.returning("sent"))
        with pytest.raises(TransientError, match="snapshot"):
            await store.snapshot()

    assert result == "sent"
    assert dependency.calls == 1


def test_a_breaker_needs_a_name() -> None:
    with pytest.raises(ValueError, match="name"):
        CircuitBreaker("", MemoryBreakerStore(), POLICY)
