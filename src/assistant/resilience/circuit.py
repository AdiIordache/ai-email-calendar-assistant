"""The circuit breaker around the calls to one dependency.

It asks the store whether a call may be made, and reports how it ended. What that does to the
circuit is decided in ``assistant.resilience.rules``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from assistant.ports import (
    EndpointProblem,
    EndpointUnavailableError,
    PermanentError,
    TransientError,
)
from assistant.resilience.rules import (
    ENDPOINT_UNAVAILABLE,
    Admission,
    BreakerPolicy,
    BreakerStore,
    CircuitState,
    FailureKind,
    Transition,
    TransitionReason,
    clamp_wait,
    require,
)

# Part of every log line, which alerts may match: fixed, whatever this module is called.
logger = logging.getLogger("assistant.resilience")

# A breaker whose own store fails logs at most one warning per this many seconds.
_STORE_WARNING_INTERVAL_SECONDS = 60.0

# What a guarded call can end with that means the dependency did not answer usefully. The
# adapters map SDK errors to TransientError; TimeoutError and ConnectionError are what can
# still escape from socket reads and asyncio timeouts, and mean the same.
DEPENDENCY_FAILURES: tuple[type[Exception], ...] = (TransientError, TimeoutError, ConnectionError)


class CircuitOpenError(TransientError):
    """The breaker refused the call. ``retry_after_seconds``: time until the next trial.
    ``reason``: why the circuit opened, in our own words, never provider text."""

    retry_after_seconds: float

    def __init__(self, name: str, retry_after_seconds: float, *, reason: str | None = None) -> None:
        why = f" ({reason})" if reason else ""
        super().__init__(
            f"circuit breaker {name!r} refused the call{why}; "
            f"next trial in {retry_after_seconds:.1f} s",
            retry_after_seconds=retry_after_seconds,
        )
        self.name = name
        self.reason = reason


type OnChange = Callable[[str, CircuitState, CircuitState, TransitionReason], None]


def utc_now() -> datetime:
    return datetime.now(UTC)


class CircuitBreaker:
    """Guards the calls to one dependency, its state in a ``BreakerStore``.

    ``call`` asks the store to admit the call, refuses with ``CircuitOpenError`` when the
    circuit is open, otherwise runs it and reports the outcome (docs/resilience.md says
    what counts as what). ``on_change(name, old, new, reason)`` hears each transition this
    breaker's calls made, so across all workers every transition is reported once; it is
    for a log line or an alert and cannot break a call. When the store itself fails, the
    breaker steps aside: the call is made unguarded and nothing is recorded.
    """

    def __init__(
        self,
        name: str,
        store: BreakerStore,
        policy: BreakerPolicy,
        *,
        clock: Callable[[], datetime] = utc_now,
        on_change: OnChange | None = None,
    ) -> None:
        require(bool(name), "a circuit breaker needs a name")
        self._name = name
        self._store = store
        self._policy = policy
        self._clock = clock
        self._on_change = on_change
        self._last_store_warning: datetime | None = None
        self._bookkeeping: set[asyncio.Task[Any]] = set()

    @property
    def name(self) -> str:
        return self._name

    @property
    def policy(self) -> BreakerPolicy:
        return self._policy

    async def call[T](self, fn: Callable[[], Awaitable[T]]) -> T:
        """The result or the error of ``fn``, or ``CircuitOpenError`` without calling it."""
        admission = await self._ask_admission()
        if admission is None:  # fail open: the breaker must not be the cause of an outage
            return await fn()
        self._report(admission.transition)
        if not admission.admitted:
            raise CircuitOpenError(
                self._name, admission.retry_after_seconds, reason=admission.reason
            )
        lease = admission.trial_started_at
        try:
            result = await fn()
        except DEPENDENCY_FAILURES as exc:
            await self._finish(self._record_failure(exc, lease))
            raise
        except PermanentError:  # the dependency answered: the request was the problem
            await self._finish(self._record_success(lease))
            raise
        except (asyncio.CancelledError, Exception):  # says nothing about the service
            if lease is not None:
                await self._finish(self._release(lease))
            raise
        await self._finish(self._record_success(lease))
        return result

    async def _ask_admission(self) -> Admission | None:
        """The store's answer to this call, or None when the store failed."""
        now = self._now()
        admitting = self._start(self._store.admit(self._name, now=now, policy=self._policy))
        try:
            return await asyncio.shield(admitting)
        except asyncio.CancelledError:
            self._start(self._decline(admitting))
            raise
        except (TransientError, PermanentError) as exc:
            self._store_failed(now, exc)
            return None

    def _now(self) -> datetime:
        now = self._clock()
        if now.utcoffset() is None:
            raise ValueError("the circuit breaker's clock must return timezone-aware datetimes")
        return now

    async def _record_success(self, lease: datetime | None) -> None:
        now = self._now()
        try:
            transition = await self._store.record_success(
                self._name, now=now, trial_started_at=lease
            )
        except (TransientError, PermanentError) as exc:
            self._store_failed(now, exc)
            return
        self._report(transition)

    async def _record_failure(self, error: Exception, lease: datetime | None) -> None:
        now = self._now()
        kind, wait = failure_kind(error)
        try:
            transition = await self._store.record_failure(
                self._name,
                now=now,
                policy=self._policy,
                trial_started_at=lease,
                kind=kind,
                wait_seconds=wait,
                reason=endpoint_problem(error)
                if isinstance(error, EndpointUnavailableError)
                else None,
            )
        except (TransientError, PermanentError) as exc:
            self._store_failed(now, exc)
            return
        self._report(transition)

    def _start[R](self, work: Coroutine[Any, Any, R]) -> asyncio.Task[R]:
        """Run a store operation as a task of its own, so that it can outlive the caller."""
        task = asyncio.create_task(work)
        self._bookkeeping.add(task)  # the event loop keeps only a weak reference
        task.add_done_callback(self._bookkeeping.discard)
        return task

    async def _finish(self, work: Coroutine[Any, Any, None]) -> None:
        """Await a store operation that completes even if the caller is cancelled meanwhile:
        otherwise a trial's lease would be left behind."""
        await asyncio.shield(self._start(work))

    async def _decline(self, admitting: asyncio.Task[Admission]) -> None:
        """The caller was cancelled while asking: give back the lease it may have been given."""
        try:
            admission = await admitting
        except (TransientError, PermanentError) as exc:
            self._store_failed(self._now(), exc)
            return
        self._report(admission.transition)
        if admission.trial_started_at is not None:
            await self._release(admission.trial_started_at)

    async def _release(self, lease: datetime) -> None:
        now = self._now()
        try:
            await self._store.release_trial(self._name, now=now, trial_started_at=lease)
        except (TransientError, PermanentError) as exc:
            self._store_failed(now, exc)

    def _store_failed(self, now: datetime, error: Exception) -> None:
        """One warning per breaker per minute: an outage of the store would flood the log."""
        last = self._last_store_warning
        if last is not None and now - last < timedelta(seconds=_STORE_WARNING_INTERVAL_SECONDS):
            return
        self._last_store_warning = now
        logger.warning(
            "circuit breaker %r: its state store failed, calls pass unguarded: %s",
            self._name,
            error,
        )

    def _report(self, transition: Transition | None) -> None:
        if transition is None or self._on_change is None:
            return
        try:
            self._on_change(self._name, transition.old, transition.new, transition.reason)
        except Exception:
            logger.warning("circuit breaker %r: on_change failed", self._name, exc_info=True)


class Breakers(Mapping[str, CircuitBreaker]):
    """The application's breakers by name, for wiring the ports and exposing their state.

    ``wiring.build_breakers`` makes them from the settings."""

    def __init__(self, breakers: Iterable[CircuitBreaker], store: BreakerStore) -> None:
        self._breakers = {breaker.name: breaker for breaker in breakers}
        self._store = store

    def __getitem__(self, name: str) -> CircuitBreaker:
        return self._breakers[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._breakers)

    def __len__(self) -> int:
        return len(self._breakers)

    async def states(self) -> dict[str, CircuitState]:
        """Each breaker's stored state; one that was never used is closed."""
        stored = await self._store.snapshot()
        return {
            name: stored[name].state if name in stored else CircuitState.CLOSED for name in self
        }


def failure_kind(error: Exception) -> tuple[FailureKind, float]:
    """How a failed call acts on the circuit, and the wait the server asked for (or 0)."""
    wait = clamp_wait(error.retry_after_seconds if isinstance(error, TransientError) else None)
    if isinstance(error, EndpointUnavailableError):
        return FailureKind.ENDPOINT_ERROR, wait
    if wait > 0:
        return FailureKind.SERVER_WAIT, wait
    return FailureKind.TRANSIENT, 0.0


def endpoint_problem(error: EndpointUnavailableError) -> str:
    """Why an endpoint is unavailable, as it is stored and shown: never the text of the error."""
    if error.problem is EndpointProblem.UNKNOWN:
        return ENDPOINT_UNAVAILABLE
    return f"{ENDPOINT_UNAVAILABLE}: {error.problem}"
