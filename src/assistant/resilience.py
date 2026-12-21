"""Resilience for the calls to Gmail, Google Calendar and the model API (docs/resilience.md).

Three layers: Temporal retries each failed activity with exponential backoff
(``activity_retry_policy``); a circuit breaker per dependency, its state in PostgreSQL so
every worker shares it, stops a down service from being hammered; a failover model client
answers when the primary model cannot.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol

import psycopg
from psycopg.rows import dict_row
from temporalio.common import RetryPolicy

from assistant.config import Settings
from assistant.ports import PermanentError, TransientError
from assistant.store.postgres import Pool, database_error, require_aware, require_text

logger = logging.getLogger(__name__)

# What a guarded call can end with that means the dependency did not answer usefully. The
# adapters map SDK errors to TransientError; TimeoutError and ConnectionError are what can
# still escape from socket reads and asyncio timeouts, and mean the same.
_DEPENDENCY_FAILURES: tuple[type[Exception], ...] = (TransientError, TimeoutError, ConnectionError)

# ---------------------------------------------------------------------------- retry policy


def activity_retry_policy(settings: Settings) -> RetryPolicy:
    """Exponential backoff from the settings; a ``PermanentError`` is never retried.

    ``RETRY_MAX_ATTEMPTS`` is only a safety cap: the real limit is the time budget
    (``activity_retry_budget``), which the workflow sets as the schedule-to-close timeout.
    """
    _validate_retry_settings(settings)
    return RetryPolicy(
        initial_interval=timedelta(seconds=settings.retry_initial_seconds),
        backoff_coefficient=settings.retry_backoff_coefficient,
        maximum_interval=timedelta(seconds=settings.retry_max_interval_seconds),
        maximum_attempts=settings.retry_max_attempts,
        non_retryable_error_types=["PermanentError"],
    )


def activity_retry_budget(settings: Settings) -> timedelta:
    """How long one step may keep retrying before it gives up (schedule-to-close)."""
    _validate_retry_settings(settings)
    return timedelta(seconds=settings.retry_budget_seconds)


def retry_schedule(settings: Settings) -> list[float]:
    """The waits in seconds between attempts, until the budget or the attempt cap is reached.

    Attempts are counted as taking no time, so this is the most retries the policy allows.
    """
    _validate_retry_settings(settings)
    waits: list[float] = []
    wait, used = settings.retry_initial_seconds, 0.0
    for _ in range(settings.retry_max_attempts - 1):
        if used + wait > settings.retry_budget_seconds:
            break
        waits.append(wait)
        used += wait
        wait = min(wait * settings.retry_backoff_coefficient, settings.retry_max_interval_seconds)
    return waits


def _validate_retry_settings(settings: Settings) -> None:
    initial = settings.retry_initial_seconds
    _require(_positive(initial), "RETRY_INITIAL_SECONDS must be positive")
    coefficient = settings.retry_backoff_coefficient
    _require(
        math.isfinite(coefficient) and coefficient >= 1,
        "RETRY_BACKOFF_COEFFICIENT must be at least 1",
    )
    maximum = settings.retry_max_interval_seconds
    _require(
        math.isfinite(maximum) and maximum >= initial,
        "RETRY_MAX_INTERVAL_SECONDS must be at least RETRY_INITIAL_SECONDS",
    )
    _require(settings.retry_max_attempts >= 1, "RETRY_MAX_ATTEMPTS must be at least 1")
    _require(_positive(settings.retry_budget_seconds), "RETRY_BUDGET_SECONDS must be positive")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


# ---------------------------------------------------------------------------- breaker state


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(frozen=True, slots=True)
class Admission:
    """The store's answer to a caller asking to make a call.

    ``trial_started_at`` is the lease a trial holds (None unless ``is_trial``); a cancelled
    trial gives back exactly that lease. ``retry_after_seconds`` is 0 when admitted, else the
    time until the next trial can start: the end of the reset period while open, the end of
    the trial's lease while half-open (the trial usually finishes sooner).
    """

    admitted: bool
    is_trial: bool
    state: CircuitState
    retry_after_seconds: float
    trial_started_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class BreakerStatus:
    """One breaker's stored state: a row of ``circuit_breakers``."""

    state: CircuitState
    consecutive_failures: int
    opened_at: datetime | None
    trial_started_at: datetime | None
    updated_at: datetime


class BreakerStore(Protocol):
    """Where the breakers keep their state. Each operation is atomic across processes.

    A breaker without a stored state is closed; any operation creates its row. Times are
    the callers' (``now``), never the database's, and must be timezone-aware.
    """

    async def admit(
        self, name: str, *, now: datetime, reset_seconds: float, trial_timeout_seconds: float
    ) -> Admission:
        """Admit or refuse one call; may move open to half-open and hand out the trial lease."""
        ...

    async def record_success(self, name: str, *, now: datetime, was_trial: bool) -> CircuitState:
        """A call admitted as ``was_trial`` succeeded; returns the state afterwards."""
        ...

    async def record_failure(
        self, name: str, *, now: datetime, failure_threshold: int, was_trial: bool
    ) -> CircuitState:
        """A call admitted as ``was_trial`` failed; returns the state afterwards."""
        ...

    async def release_trial(self, name: str, *, now: datetime, trial_started_at: datetime) -> None:
        """A trial was cancelled: give its lease back if it still holds it (stays half-open)."""
        ...

    async def snapshot(self) -> dict[str, BreakerStatus]:
        """Every stored breaker by name, for the dashboard and the metrics."""
        ...


# The transitions, shared by both stores so they cannot behave differently. Each takes the
# current row and returns the new one (the same object when nothing changes). A result only
# counts in the state its call was admitted in: an ordinary call's while closed, a trial's
# while half-open. A late result from an earlier state changes nothing.


def _closed(now: datetime) -> BreakerStatus:
    return BreakerStatus(CircuitState.CLOSED, 0, None, None, now)


def _admit(
    current: BreakerStatus, now: datetime, reset_seconds: float, trial_timeout_seconds: float
) -> tuple[BreakerStatus, Admission]:
    if current.state is CircuitState.CLOSED:
        return current, Admission(True, False, CircuitState.CLOSED, 0.0)
    if current.state is CircuitState.OPEN:
        free_at = _later(current.opened_at, reset_seconds)
    else:
        free_at = _later(current.trial_started_at, trial_timeout_seconds)
    if free_at is not None and now < free_at:
        return current, Admission(False, False, current.state, (free_at - now).total_seconds())
    trial = replace(current, state=CircuitState.HALF_OPEN, trial_started_at=now, updated_at=now)
    return trial, Admission(True, True, CircuitState.HALF_OPEN, 0.0, trial_started_at=now)


def _succeeded(current: BreakerStatus, now: datetime, was_trial: bool) -> BreakerStatus:
    if was_trial and current.state is CircuitState.HALF_OPEN:
        return _closed(now)
    if not was_trial and current.state is CircuitState.CLOSED and current.consecutive_failures:
        return replace(current, consecutive_failures=0, updated_at=now)
    return current


def _failed(
    current: BreakerStatus, now: datetime, failure_threshold: int, was_trial: bool
) -> BreakerStatus:
    failures = current.consecutive_failures + 1
    if was_trial and current.state is CircuitState.HALF_OPEN:
        return BreakerStatus(CircuitState.OPEN, failures, now, None, now)
    if was_trial or current.state is not CircuitState.CLOSED:
        return current
    if failures >= failure_threshold:
        return BreakerStatus(CircuitState.OPEN, failures, now, None, now)
    return replace(current, consecutive_failures=failures, updated_at=now)


def _released(current: BreakerStatus, now: datetime, trial_started_at: datetime) -> BreakerStatus:
    if current.state is CircuitState.HALF_OPEN and current.trial_started_at == trial_started_at:
        return replace(current, trial_started_at=None, updated_at=now)
    return current


def _later(moment: datetime | None, seconds: float) -> datetime | None:
    return None if moment is None else moment + timedelta(seconds=seconds)


class MemoryBreakerStore(BreakerStore):
    """``BreakerStore`` in process memory, for unit tests and the offline eval runner."""

    def __init__(self) -> None:
        self._rows: dict[str, BreakerStatus] = {}

    async def admit(
        self, name: str, *, now: datetime, reset_seconds: float, trial_timeout_seconds: float
    ) -> Admission:
        current = self._row(name, now)
        self._rows[name], admission = _admit(current, now, reset_seconds, trial_timeout_seconds)
        return admission

    async def record_success(self, name: str, *, now: datetime, was_trial: bool) -> CircuitState:
        updated = _succeeded(self._row(name, now), now, was_trial)
        self._rows[name] = updated
        return updated.state

    async def record_failure(
        self, name: str, *, now: datetime, failure_threshold: int, was_trial: bool
    ) -> CircuitState:
        updated = _failed(self._row(name, now), now, failure_threshold, was_trial)
        self._rows[name] = updated
        return updated.state

    async def release_trial(self, name: str, *, now: datetime, trial_started_at: datetime) -> None:
        require_aware(trial_started_at=trial_started_at)
        self._rows[name] = _released(self._row(name, now), now, trial_started_at)

    async def snapshot(self) -> dict[str, BreakerStatus]:
        return dict(self._rows)

    def _row(self, name: str, now: datetime) -> BreakerStatus:
        require_text(name=name)
        require_aware(now=now)
        return self._rows.setdefault(name, _closed(now))


# Create the row if missing, then lock it: concurrent callers on any connection queue up on
# the lock and each sees the row as the previous one left it. Two statements, as in the
# store's ledger_begin: only a statement started after a waited-for insert commits sees it.
_ENSURE_BREAKER = """
INSERT INTO circuit_breakers (name, state, consecutive_failures, updated_at)
VALUES (%(name)s, 'closed', 0, %(now)s)
ON CONFLICT (name) DO NOTHING
"""

_LOCK_BREAKER = """
SELECT state, consecutive_failures, opened_at, trial_started_at, updated_at
FROM circuit_breakers WHERE name = %(name)s
FOR UPDATE
"""

_WRITE_BREAKER = """
UPDATE circuit_breakers SET
    state = %(state)s,
    consecutive_failures = %(consecutive_failures)s,
    opened_at = %(opened_at)s,
    trial_started_at = %(trial_started_at)s,
    updated_at = %(updated_at)s
WHERE name = %(name)s
"""

_SELECT_BREAKERS = """
SELECT name, state, consecutive_failures, opened_at, trial_started_at, updated_at
FROM circuit_breakers ORDER BY name
"""


class PostgresBreakerStore(BreakerStore):
    """``BreakerStore`` on the application database (table ``circuit_breakers``).

    Each operation is one short READ COMMITTED transaction holding the breaker's row lock,
    so it is atomic across connections and processes. Driver errors become
    ``TransientError`` or ``PermanentError`` as in the application store.
    """

    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def admit(
        self, name: str, *, now: datetime, reset_seconds: float, trial_timeout_seconds: float
    ) -> Admission:
        return await self._change(
            "admit", name, now, lambda row: _admit(row, now, reset_seconds, trial_timeout_seconds)
        )

    async def record_success(self, name: str, *, now: datetime, was_trial: bool) -> CircuitState:
        return await self._change(
            "record_success", name, now, lambda row: _with_state(_succeeded(row, now, was_trial))
        )

    async def record_failure(
        self, name: str, *, now: datetime, failure_threshold: int, was_trial: bool
    ) -> CircuitState:
        return await self._change(
            "record_failure",
            name,
            now,
            lambda row: _with_state(_failed(row, now, failure_threshold, was_trial)),
        )

    async def release_trial(self, name: str, *, now: datetime, trial_started_at: datetime) -> None:
        require_aware(trial_started_at=trial_started_at)
        await self._change(
            "release_trial", name, now, lambda row: (_released(row, now, trial_started_at), None)
        )

    async def snapshot(self) -> dict[str, BreakerStatus]:
        try:
            async with (
                self._pool.connection() as conn,
                conn.cursor(row_factory=dict_row) as cursor,
            ):
                await cursor.execute(_SELECT_BREAKERS)
                rows = await cursor.fetchall()
        except psycopg.Error as exc:
            raise database_error(exc, "snapshot") from None
        return {row["name"]: _status_from_row(row) for row in rows}

    async def _change[R](
        self,
        operation: str,
        name: str,
        now: datetime,
        step: Callable[[BreakerStatus], tuple[BreakerStatus, R]],
    ) -> R:
        """Apply ``step`` to the locked row, write the row back if it changed."""
        require_text(name=name)
        require_aware(now=now)
        try:
            async with (
                self._pool.connection() as conn,
                conn.transaction(),
                conn.cursor(row_factory=dict_row) as cursor,
            ):
                await cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                await cursor.execute(_ENSURE_BREAKER, {"name": name, "now": now})
                await cursor.execute(_LOCK_BREAKER, {"name": name})
                row = await cursor.fetchone()
                if row is None:  # only if the row were deleted in between: nothing deletes them
                    raise TransientError(f"{operation}: breaker {name!r} vanished; retry")
                current = _status_from_row(row)
                updated, result = step(current)
                if updated != current:
                    await cursor.execute(_WRITE_BREAKER, _row_params(name, updated))
        except psycopg.Error as exc:
            raise database_error(exc, operation) from None
        return result


def _with_state(row: BreakerStatus) -> tuple[BreakerStatus, CircuitState]:
    return row, row.state


def _status_from_row(row: dict[str, Any]) -> BreakerStatus:
    return BreakerStatus(
        state=CircuitState(row["state"]),
        consecutive_failures=row["consecutive_failures"],
        opened_at=row["opened_at"],
        trial_started_at=row["trial_started_at"],
        updated_at=row["updated_at"],
    )


def _row_params(name: str, row: BreakerStatus) -> dict[str, Any]:
    return {
        "name": name,
        "state": row.state.value,
        "consecutive_failures": row.consecutive_failures,
        "opened_at": row.opened_at,
        "trial_started_at": row.trial_started_at,
        "updated_at": row.updated_at,
    }


# ---------------------------------------------------------------------------- circuit breaker


class CircuitOpenError(TransientError):
    """The breaker refused the call: the dependency is presumed down. Retrying later helps."""

    def __init__(self, name: str, retry_after_seconds: float) -> None:
        super().__init__(
            f"circuit breaker {name!r} refused the call; next trial in {retry_after_seconds:.1f} s"
        )
        self.name = name
        self.retry_after_seconds = retry_after_seconds


def _utc_now() -> datetime:
    return datetime.now(UTC)


class CircuitBreaker:
    """Guards the calls to one dependency, its state in a ``BreakerStore``.

    ``call`` asks the store to admit the call, refuses with ``CircuitOpenError`` when the
    circuit is open, otherwise runs it and reports the outcome (see docs/resilience.md for
    what counts as a failure). ``on_change(name, old, new)`` hears every state change a call
    of this object observes; it is for a log line and a metric and cannot break a call.
    """

    def __init__(
        self,
        name: str,
        store: BreakerStore,
        *,
        failure_threshold: int,
        reset_seconds: float,
        trial_timeout_seconds: float | None = None,
        clock: Callable[[], datetime] = _utc_now,
        on_change: Callable[[str, CircuitState, CircuitState], None] | None = None,
    ) -> None:
        _require(bool(name), "a circuit breaker needs a name")
        _require(failure_threshold >= 1, "failure_threshold must be at least 1")
        _require(_positive(reset_seconds), "reset_seconds must be positive and finite")
        if trial_timeout_seconds is None:
            trial_timeout_seconds = max(2 * reset_seconds, 120.0)
        _require(
            _positive(trial_timeout_seconds), "trial_timeout_seconds must be positive and finite"
        )
        self._name = name
        self._store = store
        self._failure_threshold = failure_threshold
        self._reset_seconds = reset_seconds
        self._trial_timeout_seconds = trial_timeout_seconds
        self._clock = clock
        self._on_change = on_change
        self._last_state = CircuitState.CLOSED  # a breaker nobody has used yet is closed
        self._releases: set[asyncio.Task[None]] = set()

    @property
    def name(self) -> str:
        return self._name

    @property
    def trial_timeout_seconds(self) -> float:
        return self._trial_timeout_seconds

    async def call[T](self, fn: Callable[[], Awaitable[T]]) -> T:
        admission = await self._admit(self._now())
        self._observe(admission.state)
        if not admission.admitted:
            raise CircuitOpenError(self._name, admission.retry_after_seconds)
        lease = admission.trial_started_at
        try:
            result = await fn()
        except asyncio.CancelledError:
            if lease is not None:
                await self._release_shielded(lease)
            raise
        except _DEPENDENCY_FAILURES:
            await self._record(failed=True, was_trial=admission.is_trial)
            raise
        except PermanentError:  # the dependency answered: the request was the problem
            await self._record(failed=False, was_trial=admission.is_trial)
            raise
        except Exception:  # a bug, not evidence about the dependency
            if lease is not None:
                await self._release(lease)
            raise
        await self._record(failed=False, was_trial=admission.is_trial)
        return result

    def _now(self) -> datetime:
        now = self._clock()
        if now.utcoffset() is None:
            raise ValueError("the circuit breaker's clock must return timezone-aware datetimes")
        return now

    async def _admit(self, now: datetime) -> Admission:
        try:
            return await self._store.admit(
                self._name,
                now=now,
                reset_seconds=self._reset_seconds,
                trial_timeout_seconds=self._trial_timeout_seconds,
            )
        except (TransientError, PermanentError) as exc:
            # Without its database the worker can do no useful work: wait and retry.
            raise TransientError(
                f"circuit breaker {self._name!r}: breaker state unavailable: {exc}"
            ) from exc

    async def _record(self, *, failed: bool, was_trial: bool) -> None:
        """Report the outcome; a store failure here must not hide the call's own outcome."""
        now = self._now()
        try:
            if failed:
                state = await self._store.record_failure(
                    self._name,
                    now=now,
                    failure_threshold=self._failure_threshold,
                    was_trial=was_trial,
                )
            else:
                state = await self._store.record_success(self._name, now=now, was_trial=was_trial)
        except (TransientError, PermanentError) as exc:
            logger.warning("circuit breaker %r: call outcome not recorded: %s", self._name, exc)
            return
        self._observe(state)

    async def _release_shielded(self, lease: datetime) -> None:
        """Give the lease back even if the cancelled caller is cancelled again meanwhile."""
        release = asyncio.create_task(self._release(lease))
        self._releases.add(release)  # keep a reference until it is done
        release.add_done_callback(self._releases.discard)
        await asyncio.shield(release)

    async def _release(self, lease: datetime) -> None:
        try:
            await self._store.release_trial(self._name, now=self._now(), trial_started_at=lease)
        except (TransientError, PermanentError) as exc:
            logger.warning("circuit breaker %r: trial lease not released: %s", self._name, exc)

    def _observe(self, state: CircuitState) -> None:
        old, self._last_state = self._last_state, state
        if old is state or self._on_change is None:
            return
        try:
            self._on_change(self._name, old, state)
        except Exception:
            logger.warning("circuit breaker %r: on_change failed", self._name, exc_info=True)


def _positive(value: float) -> bool:
    return math.isfinite(value) and value > 0
