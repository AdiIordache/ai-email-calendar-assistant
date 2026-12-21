"""The circuit-breaker cases of docs/resilience.md, each against both stores.

Each test's name starts with its row number in the case table. Threshold 3, reset 60 s,
trial timeout 120 s (the default for a 60 s reset), and a fake clock starting at T0.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

import pytest

from assistant.ports import PermanentError, TransientError
from assistant.resilience import (
    BreakerStore,
    CircuitBreaker,
    CircuitOpenError,
    CircuitState,
    MemoryBreakerStore,
)
from tests.unit.resilience.support import (
    RESET,
    T0,
    THRESHOLD,
    TRIAL_TIMEOUT,
    BreakerFactory,
    Dependency,
    FailingRecordStore,
    FakeClock,
    Gate,
    SlowReleaseStore,
    admit,
    fail_times,
    finish,
    in_flight,
    status,
)

CLOSED, OPEN, HALF_OPEN = CircuitState.CLOSED, CircuitState.OPEN, CircuitState.HALF_OPEN


def seconds(value: float) -> timedelta:
    return timedelta(seconds=value)


def memory_breaker(**options: Any) -> CircuitBreaker:
    settings: dict[str, Any] = {"failure_threshold": THRESHOLD, "reset_seconds": RESET}
    settings.update(options)
    return CircuitBreaker("gmail", MemoryBreakerStore(), **settings)


async def open_circuit(make_breaker: BreakerFactory, clock: FakeClock) -> datetime:
    """Open the gmail circuit with failures at the current time; return that time."""
    await fail_times(make_breaker(), THRESHOLD)
    return clock.now


async def test_01_success_while_closed_stays_closed_with_no_failures(
    breaker_store: BreakerStore, make_breaker: BreakerFactory
) -> None:
    dependency = Dependency()

    assert await make_breaker().call(dependency.returning("labels applied")) == "labels applied"

    current = await status(breaker_store)
    assert current.state is CLOSED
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
    assert current.consecutive_failures == THRESHOLD
    with pytest.raises(CircuitOpenError):
        await breaker.call(dependency.returning())
    assert dependency.calls == 1


async def test_04_open_one_millisecond_before_the_reset_time_refuses_with_the_time_left(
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
async def test_05_open_at_and_after_the_reset_time_admits_the_first_caller_as_the_trial(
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


async def test_05_open_at_the_reset_time_the_store_admits_the_caller_as_the_trial(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    opened = await open_circuit(make_breaker, clock)

    admission = await admit(breaker_store, opened + seconds(RESET))

    assert admission.admitted
    assert admission.is_trial
    assert admission.state is HALF_OPEN
    assert admission.retry_after_seconds == 0
    assert admission.trial_started_at == opened + seconds(RESET)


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
    assert current.trial_started_at is None
    for _ in range(3):
        assert await breaker.call(dependency.returning()) == "ok"
    assert dependency.calls == 4


async def test_07_a_failed_trial_reopens_for_a_full_period_from_the_failure(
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
    assert current.trial_started_at is None
    assert current.consecutive_failures == THRESHOLD + 1
    clock.set(failed_at + seconds(RESET) - timedelta(milliseconds=1))
    with pytest.raises(CircuitOpenError):
        await breaker.call(Dependency().returning())
    clock.set(failed_at + seconds(RESET))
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


async def test_10_a_crashed_trials_lease_is_taken_over_after_the_trial_timeout(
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
    assert dependency.calls == 0
    await finish(stuck)


def test_10_the_trial_timeout_defaults_to_twice_the_reset_time_and_at_least_120_s() -> None:
    assert memory_breaker(reset_seconds=10).trial_timeout_seconds == 120
    assert memory_breaker(reset_seconds=60).trial_timeout_seconds == 120
    assert memory_breaker(reset_seconds=300).trial_timeout_seconds == 600
    assert memory_breaker(trial_timeout_seconds=30).trial_timeout_seconds == 30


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


async def test_13_on_change_is_called_once_per_transition_in_order(
    make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    changes: list[tuple[str, CircuitState, CircuitState]] = []
    breaker = make_breaker(on_change=lambda *change: changes.append(change))

    await fail_times(breaker, THRESHOLD)
    for _ in range(2):
        with pytest.raises(CircuitOpenError):
            await breaker.call(Dependency().returning())
    clock.advance(RESET)
    await breaker.call(Dependency().returning())
    await breaker.call(Dependency().returning())

    assert changes == [
        ("gmail", CLOSED, OPEN),
        ("gmail", OPEN, HALF_OPEN),
        ("gmail", HALF_OPEN, CLOSED),
    ]


async def test_13_a_raising_on_change_does_not_break_the_call(
    breaker_store: BreakerStore,
    make_breaker: BreakerFactory,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken_callback(name: str, old: CircuitState, new: CircuitState) -> None:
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
    assert any("on_change" in record.getMessage() for record in caplog.records)


async def test_14_an_unavailable_breaker_database_fails_the_call_without_calling_the_service(
    unavailable_store: BreakerStore,
) -> None:
    breaker = CircuitBreaker(
        "gmail", unavailable_store, failure_threshold=THRESHOLD, reset_seconds=RESET
    )
    dependency = Dependency()

    with pytest.raises(TransientError, match="gmail") as raised:
        await breaker.call(dependency.returning())

    assert not isinstance(raised.value, CircuitOpenError)
    assert dependency.calls == 0


async def test_15_an_unknown_breaker_behaves_as_closed_and_creates_its_row(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    assert "brand_new" not in await breaker_store.snapshot()

    assert await make_breaker("brand_new").call(Dependency().returning()) == "ok"

    current = await status(breaker_store, "brand_new")
    assert current.state is CLOSED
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

    assert any("gmail" in record.getMessage() for record in caplog.records)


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
    assert any("gmail" in record.getMessage() for record in caplog.records)


async def test_29_the_refusal_names_the_dependency_and_the_seconds_only(
    make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    opened = await open_circuit(make_breaker, clock)
    clock.set(opened + seconds(30))

    with pytest.raises(CircuitOpenError) as refused:
        await make_breaker().call(Dependency().returning())

    assert str(refused.value) == "circuit breaker 'gmail' refused the call; next trial in 30.0 s"
    assert refused.value.name == "gmail"
    assert refused.value.retry_after_seconds == 30
    assert isinstance(refused.value, TransientError)


async def test_30_the_stores_refuse_naive_times(breaker_store: BreakerStore) -> None:
    naive = datetime(2026, 12, 21, 9, 0)  # naive on purpose

    with pytest.raises(PermanentError, match="timezone-aware"):
        await breaker_store.admit(
            "gmail", now=naive, reset_seconds=RESET, trial_timeout_seconds=TRIAL_TIMEOUT
        )
    with pytest.raises(PermanentError, match="timezone-aware"):
        await breaker_store.record_success("gmail", now=naive, was_trial=False)
    with pytest.raises(PermanentError, match="timezone-aware"):
        await breaker_store.record_failure(
            "gmail", now=naive, failure_threshold=THRESHOLD, was_trial=False
        )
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


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"failure_threshold": 0}, "failure_threshold"),
        ({"reset_seconds": 0}, "reset_seconds"),
        ({"reset_seconds": float("inf")}, "reset_seconds"),
        ({"trial_timeout_seconds": 0}, "trial_timeout_seconds"),
        ({"trial_timeout_seconds": float("nan")}, "trial_timeout_seconds"),
    ],
)
def test_invalid_breaker_settings_are_rejected(options: dict[str, float], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        memory_breaker(**options)


def test_a_breaker_needs_a_name() -> None:
    with pytest.raises(ValueError, match="name"):
        CircuitBreaker("", MemoryBreakerStore(), failure_threshold=1, reset_seconds=1)
