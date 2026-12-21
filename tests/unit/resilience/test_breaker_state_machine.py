"""Random interleavings of calls through two breakers ("workers") sharing one store.

Calls stay in flight until a rule finishes them (success, transient failure, timeout,
permanent error, bug or cancellation), and the clock moves in steps that hit the reset and
trial-timeout boundaries. Checked after every step:

- no call is admitted while the circuit is open before its reset time;
- no second trial is admitted while the current trial's lease is fresh;
- a stored lease always belongs to a trial still in flight (none leaks);
- the stored row is consistent with its state;
- every error reaches the caller unchanged, and a refused call never reaches the service.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from assistant.ports import PermanentError, TransientError
from assistant.resilience import (
    Admission,
    BreakerStatus,
    CircuitBreaker,
    CircuitOpenError,
    CircuitState,
    MemoryBreakerStore,
)
from tests.unit.resilience.support import (
    RESET,
    THRESHOLD,
    TRIAL_TIMEOUT,
    DelegatingStore,
    FakeClock,
    Gate,
)

NAME = "llm"
OUTCOMES = ["ok", "transient", "timeout", "permanent", "bug", "cancel"]
STEPS = [0.0, 0.001, 1.0, 30.0, 59.999, 60.0, 61.0, 119.999, 120.0, 500.0]


class RecordingStore(DelegatingStore):
    """Remembers every admission, so the machine knows which call is a trial."""

    def __init__(self) -> None:
        super().__init__(MemoryBreakerStore())
        self.admissions: list[Admission] = []

    async def admit(
        self, name: str, *, now: datetime, reset_seconds: float, trial_timeout_seconds: float
    ) -> Admission:
        admission = await super().admit(
            name, now=now, reset_seconds=reset_seconds, trial_timeout_seconds=trial_timeout_seconds
        )
        self.admissions.append(admission)
        return admission


@dataclass
class Call:
    task: asyncio.Task[str]
    gate: Gate
    admission: Admission


class BreakerMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.clock = FakeClock()
        self.store = RecordingStore()
        self.workers = [
            CircuitBreaker(
                NAME,
                self.store,
                failure_threshold=THRESHOLD,
                reset_seconds=RESET,
                clock=self.clock,
            )
            for _ in range(2)
        ]
        self.in_flight: list[Call] = []

    def teardown(self) -> None:
        self.loop.run_until_complete(self._cancel_all())
        self.loop.close()

    def stored(self) -> BreakerStatus | None:
        return self.loop.run_until_complete(self.store.snapshot()).get(NAME)

    @rule(worker=st.integers(0, 1))
    def start_a_call(self, worker: int) -> None:
        before, now = self.stored(), self.clock.now
        task, gate = self.loop.run_until_complete(self._start(self.workers[worker]))
        admission = self.store.admissions[-1]

        if before is not None and before.state is CircuitState.OPEN:
            assert before.opened_at is not None
            if now < before.opened_at + timedelta(seconds=RESET):
                assert not admission.admitted, "admitted while open before the reset time"
        if admission.is_trial and before is not None and before.trial_started_at is not None:
            lease_end = before.trial_started_at + timedelta(seconds=TRIAL_TIMEOUT)
            assert lease_end <= now, "a second trial was admitted while the lease was fresh"

        if admission.admitted:
            assert gate.started.is_set()
            self.in_flight.append(Call(task, gate, admission))
        else:
            assert not gate.started.is_set(), "a refused call reached the service"
            assert isinstance(task.exception(), CircuitOpenError)

    @precondition(lambda self: self.in_flight)
    @rule(data=st.data(), outcome=st.sampled_from(OUTCOMES))
    def finish_a_call(self, data: st.DataObject, outcome: str) -> None:
        index = data.draw(st.integers(0, len(self.in_flight) - 1), label="call")
        call = self.in_flight.pop(index)
        self.loop.run_until_complete(self._finish(call, outcome))

    @rule(seconds=st.sampled_from(STEPS))
    def time_passes(self, seconds: float) -> None:
        self.clock.advance(seconds)

    @invariant()
    def the_stored_row_is_consistent(self) -> None:
        status = self.stored()
        if status is None:
            return
        assert status.consecutive_failures >= 0
        if status.state is CircuitState.CLOSED:
            assert status.consecutive_failures < THRESHOLD
            assert status.opened_at is None
            assert status.trial_started_at is None
        else:
            assert status.opened_at is not None
            assert status.consecutive_failures >= THRESHOLD
        if status.state is CircuitState.OPEN:
            assert status.trial_started_at is None

    @invariant()
    def a_stored_lease_belongs_to_a_trial_in_flight(self) -> None:
        status = self.stored()
        if status is None or status.trial_started_at is None:
            return
        holders = [
            call
            for call in self.in_flight
            if call.admission.trial_started_at == status.trial_started_at
        ]
        assert len(holders) == 1

    async def _cancel_all(self) -> None:
        for call in self.in_flight:
            call.task.cancel()
        await asyncio.gather(*(call.task for call in self.in_flight), return_exceptions=True)

    async def _start(self, breaker: CircuitBreaker) -> tuple[asyncio.Task[str], Gate]:
        gate = Gate()
        task = asyncio.create_task(breaker.call(gate))
        entered = asyncio.create_task(gate.started.wait())
        await asyncio.wait({task, entered}, return_when=asyncio.FIRST_COMPLETED)
        entered.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await entered
        return task, gate

    async def _finish(self, call: Call, outcome: str) -> None:
        errors: dict[str, Exception] = {
            "transient": TransientError("503"),
            "timeout": TimeoutError("read timed out"),
            "permanent": PermanentError("400"),
            "bug": ValueError("bug"),
        }
        if outcome == "cancel":
            call.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await call.task
            assert call.task.cancelled()
            return
        if outcome == "ok":
            call.gate.succeed("answer")
            assert await call.task == "answer"
            return
        error = errors[outcome]
        call.gate.fail(error)
        with pytest.raises(type(error)) as raised:
            await call.task
        assert raised.value is error, "the error did not reach the caller unchanged"


BreakerMachine.TestCase.settings = settings(max_examples=200, stateful_step_count=40, deadline=None)
TestBreakerStateMachine = BreakerMachine.TestCase
