"""QA: cancellation at awkward moments, what is logged, and decisions still open."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

import pytest

from assistant.ports import EndpointUnavailableError, LLMClient, PermanentError, TransientError
from assistant.resilience import (
    Admission,
    BreakerPolicy,
    BreakerStore,
    CircuitOpenError,
    CircuitState,
    FailoverLLM,
    FailureKind,
    MemoryBreakerStore,
    Transition,
    TransitionReason,
)
from tests.unit.resilience.support import (
    POLICY,
    RESET,
    T0,
    THRESHOLD,
    TRIAL_TIMEOUT,
    BreakerFactory,
    DelegatingStore,
    Dependency,
    FakeClock,
    Gate,
    admit,
    fail_times,
    in_flight,
    status,
)
from tests.unit.resilience.test_failover import REQUEST, FakeModel, guarded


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
        self, name: str, *, now: datetime, was_trial: bool
    ) -> Transition | None:
        self.started.set()
        await self.allow.wait()
        return await super().record_success(name, now=now, was_trial=was_trial)

    async def record_failure(
        self,
        name: str,
        *,
        now: datetime,
        policy: BreakerPolicy,
        was_trial: bool,
        kind: FailureKind = FailureKind.TRANSIENT,
        wait_seconds: float = 0.0,
    ) -> Transition | None:
        self.started.set()
        await self.allow.wait()
        return await super().record_failure(
            name, now=now, policy=policy, was_trial=was_trial, kind=kind, wait_seconds=wait_seconds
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


# ---------------------------------------------------------------------------- open decisions


@pytest.mark.xfail(
    strict=True, reason="open decision: results should carry the lease, as release_trial does"
)
async def test_a_stale_trials_late_failure_does_not_decide_for_the_current_trial(
    breaker_store: BreakerStore, make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    await fail_times(make_breaker(), THRESHOLD)
    clock.advance(RESET)
    stale_gate, current_gate = Gate(), Gate()
    stale = await in_flight(make_breaker(), stale_gate)
    clock.advance(TRIAL_TIMEOUT)
    current = await in_flight(make_breaker(), current_gate)

    stale_gate.fail(TransientError("timed out long ago"))
    with pytest.raises(TransientError):
        await stale
    current_gate.succeed()
    await current

    assert (await status(breaker_store)).state is CircuitState.CLOSED


@pytest.mark.xfail(
    strict=True, reason="open decision: a short server-stated wait never grows the open period"
)
async def test_a_service_that_always_asks_for_a_short_wait_is_backed_off_from(
    make_breaker: BreakerFactory, clock: FakeClock
) -> None:
    breaker, dependency = make_breaker(), Dependency()

    for _ in range(100):
        with pytest.raises(TransientError):
            await breaker.call(dependency.raising(TransientError("503", retry_after_seconds=1)))
        clock.advance(1)

    assert dependency.calls < 50


@pytest.mark.xfail(
    strict=True, reason="open decision: the primary only blipped, so do not wait for the fallback"
)
async def test_the_wait_of_an_open_fallback_does_not_delay_a_retry_of_the_primary() -> None:
    fallback = await guarded(FakeModel("second"), "llm_fallback", MemoryBreakerStore(), 900)
    model = FailoverLLM(FakeModel("first", TransientError("502")), fallback)

    with pytest.raises(TransientError) as raised:
        await model.complete(REQUEST)

    assert not raised.value.retry_after_seconds


@pytest.mark.xfail(
    strict=True, reason="open decision: a fallback's 400 ends the step though the primary may heal"
)
async def test_a_permanent_error_of_the_fallback_does_not_end_the_retries() -> None:
    primary: LLMClient = FakeModel("first", TransientError("502"))
    model = FailoverLLM(primary, FakeModel("second", PermanentError("400 schema unsupported")))

    with pytest.raises(TransientError):
        await model.complete(REQUEST)


@pytest.mark.xfail(
    strict=True, reason="open decision: no bound on what one worker's wrong clock can do"
)
async def test_a_worker_whose_clock_is_a_day_ahead_does_not_block_the_others_for_a_day(
    breaker_store: BreakerStore, make_breaker: BreakerFactory
) -> None:
    await fail_times(make_breaker(clock=FakeClock(T0 + timedelta(days=1))), THRESHOLD)

    later = T0 + timedelta(seconds=POLICY.reset_max_seconds)
    try:
        await make_breaker(clock=FakeClock(later)).call(Dependency().returning())
    except CircuitOpenError as refused:
        pytest.fail(f"still refused for {refused.retry_after_seconds:.0f} s")
