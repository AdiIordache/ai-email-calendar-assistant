"""Helpers for the circuit-breaker tests: a fake clock, fake dependency calls, store doubles."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from assistant.ports import PermanentError, TransientError
from assistant.resilience import (
    Admission,
    BreakerStatus,
    BreakerStore,
    CircuitBreaker,
    CircuitState,
)

T0 = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
THRESHOLD = 3
RESET = 60.0
TRIAL_TIMEOUT = 120.0

type BreakerFactory = Callable[..., CircuitBreaker]


class FakeClock:
    """A clock the test moves by hand."""

    def __init__(self, start: datetime = T0) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> datetime:
        self.now += timedelta(seconds=seconds)
        return self.now

    def set(self, moment: datetime) -> datetime:
        self.now = moment
        return moment


class Dependency:
    """A fake call to an outside service that counts how often it was reached."""

    def __init__(self) -> None:
        self.calls = 0

    def returning(self, value: str = "ok") -> Callable[[], Awaitable[str]]:
        async def call() -> str:
            self.calls += 1
            return value

        return call

    def raising(self, error: BaseException) -> Callable[[], Awaitable[str]]:
        async def call() -> str:
            self.calls += 1
            raise error

        return call


class Gate:
    """A call that stays in flight until the test lets it succeed or fail."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self._outcome: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    async def __call__(self) -> str:
        self.started.set()
        return await self._outcome

    def succeed(self, value: str = "ok") -> None:
        self._outcome.set_result(value)

    def fail(self, error: BaseException) -> None:
        self._outcome.set_exception(error)


async def in_flight(breaker: CircuitBreaker, gate: Gate) -> asyncio.Task[str]:
    """Start ``breaker.call(gate)`` and return once the call was admitted and is waiting."""
    task = asyncio.create_task(breaker.call(gate))
    entered = asyncio.create_task(gate.started.wait())
    await asyncio.wait({task, entered}, return_when=asyncio.FIRST_COMPLETED)
    entered.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await entered
    if not gate.started.is_set():
        task.result()  # raises the refusal
        raise AssertionError("the call finished without reaching the dependency")
    return task


async def finish(task: asyncio.Task[str]) -> None:
    """Cancel a call still in flight at the end of a test and wait for it."""
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def fail_times(breaker: CircuitBreaker, times: int) -> None:
    """Report ``times`` transient failures through the breaker."""
    dependency = Dependency()
    for _ in range(times):
        with contextlib.suppress(TransientError):
            await breaker.call(dependency.raising(TransientError("service down")))


async def status(store: BreakerStore, name: str = "gmail") -> BreakerStatus:
    return (await store.snapshot())[name]


async def admit(store: BreakerStore, now: datetime, name: str = "gmail") -> Admission:
    return await store.admit(
        name, now=now, reset_seconds=RESET, trial_timeout_seconds=TRIAL_TIMEOUT
    )


# ---------------------------------------------------------------------------- store doubles


class UnavailableStore(BreakerStore):
    """A store whose database fails every operation with the given error type."""

    def __init__(self, error: type[TransientError] | type[PermanentError]) -> None:
        self._error = error

    def _fail(self, operation: str) -> Exception:
        return self._error(f"{operation} failed: OperationalError: the database is down")

    async def admit(
        self, name: str, *, now: datetime, reset_seconds: float, trial_timeout_seconds: float
    ) -> Admission:
        raise self._fail("admit")

    async def record_success(self, name: str, *, now: datetime, was_trial: bool) -> CircuitState:
        raise self._fail("record_success")

    async def record_failure(
        self, name: str, *, now: datetime, failure_threshold: int, was_trial: bool
    ) -> CircuitState:
        raise self._fail("record_failure")

    async def release_trial(self, name: str, *, now: datetime, trial_started_at: datetime) -> None:
        raise self._fail("release_trial")

    async def snapshot(self) -> dict[str, BreakerStatus]:
        raise self._fail("snapshot")


class DelegatingStore(BreakerStore):
    """Passes every operation to ``inner``; subclasses change one of them."""

    def __init__(self, inner: BreakerStore) -> None:
        self.inner = inner

    async def admit(
        self, name: str, *, now: datetime, reset_seconds: float, trial_timeout_seconds: float
    ) -> Admission:
        return await self.inner.admit(
            name, now=now, reset_seconds=reset_seconds, trial_timeout_seconds=trial_timeout_seconds
        )

    async def record_success(self, name: str, *, now: datetime, was_trial: bool) -> CircuitState:
        return await self.inner.record_success(name, now=now, was_trial=was_trial)

    async def record_failure(
        self, name: str, *, now: datetime, failure_threshold: int, was_trial: bool
    ) -> CircuitState:
        return await self.inner.record_failure(
            name, now=now, failure_threshold=failure_threshold, was_trial=was_trial
        )

    async def release_trial(self, name: str, *, now: datetime, trial_started_at: datetime) -> None:
        await self.inner.release_trial(name, now=now, trial_started_at=trial_started_at)

    async def snapshot(self) -> dict[str, BreakerStatus]:
        return await self.inner.snapshot()


class SlowReleaseStore(DelegatingStore):
    """Holds each lease release until the test allows it to go through."""

    def __init__(self, inner: BreakerStore) -> None:
        super().__init__(inner)
        self.release_started = asyncio.Event()
        self.allow_release = asyncio.Event()
        self.release_finished = asyncio.Event()

    async def release_trial(self, name: str, *, now: datetime, trial_started_at: datetime) -> None:
        self.release_started.set()
        await self.allow_release.wait()
        await super().release_trial(name, now=now, trial_started_at=trial_started_at)
        self.release_finished.set()


class FailingRecordStore(DelegatingStore):
    """Admits through ``inner`` but fails to record any result."""

    async def record_success(self, name: str, *, now: datetime, was_trial: bool) -> CircuitState:
        raise TransientError("record_success failed: OperationalError: the database is down")

    async def record_failure(
        self, name: str, *, now: datetime, failure_threshold: int, was_trial: bool
    ) -> CircuitState:
        raise TransientError("record_failure failed: OperationalError: the database is down")
