"""The state of the circuit breakers and the two stores that keep it (docs/resilience.md).

The rules are pure functions over one stored row, shared by the in-memory and the PostgreSQL
store. This module imports no SDK, so the dashboard can read the states cheaply; the breaker
itself, which guards the calls, is in ``assistant.resilience``, and every name here can be
imported from there too.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol

import psycopg
from psycopg.rows import dict_row

from assistant.config import Settings
from assistant.ports import TransientError
from assistant.store.postgres import Pool, database_error, require_aware, require_text

# A wait the server asks for (Retry-After) is honoured up to this long.
SERVER_WAIT_CAP_SECONDS = 3600.0
# A trial may hold its lease this long beyond the call timeout before it is presumed crashed.
TRIAL_LEASE_MARGIN_SECONDS = 75.0
# The guarded dependencies: the names of the breakers.
GMAIL, CALENDAR, LLM, LLM_FALLBACK = "gmail", "calendar", "llm", "llm_fallback"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def is_positive(value: float) -> bool:
    return math.isfinite(value) and value > 0


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class BreakerMode(StrEnum):
    """Who decides: the breaker (``auto``), or an operator by SQL (docs/resilience.md)."""

    AUTO = "auto"
    FORCED_OPEN = "forced_open"  # refuse every call
    FORCED_CLOSED = "forced_closed"  # admit every call, record nothing


class FailureKind(StrEnum):
    """How a failed call acts on the circuit."""

    TRANSIENT = "transient"  # counts toward the threshold
    ENDPOINT_ERROR = "endpoint_error"  # opens at once, for the long period
    SERVER_WAIT = "server_wait"  # the server named a wait: no calls before it, not counted


class TransitionReason(StrEnum):
    THRESHOLD = "threshold"
    ENDPOINT_ERROR = "endpoint_error"
    TRIAL_FAILED = "trial_failed"
    RETRY_AFTER = "retry_after"
    TRIAL_STARTED = "trial_started"
    TRIAL_SUCCEEDED = "trial_succeeded"


@dataclass(frozen=True, slots=True)
class BreakerPolicy:
    """The numbers one breaker works with (see docs/resilience.md for their meaning)."""

    failure_threshold: int
    failure_window_seconds: float
    reset_seconds: float
    reset_max_seconds: float
    endpoint_error_reset_seconds: float
    trial_timeout_seconds: float

    def __post_init__(self) -> None:
        require(self.failure_threshold >= 1, "CIRCUIT_FAILURE_THRESHOLD must be at least 1")
        require(
            is_positive(self.failure_window_seconds),
            "CIRCUIT_FAILURE_WINDOW_SECONDS must be positive",
        )
        require(is_positive(self.reset_seconds), "CIRCUIT_RESET_SECONDS must be positive")
        require(
            is_positive(self.reset_max_seconds) and self.reset_max_seconds >= self.reset_seconds,
            "CIRCUIT_RESET_MAX_SECONDS must be at least CIRCUIT_RESET_SECONDS",
        )
        require(
            is_positive(self.endpoint_error_reset_seconds),
            "CIRCUIT_ENDPOINT_ERROR_RESET_SECONDS must be positive",
        )
        require(
            is_positive(self.trial_timeout_seconds),
            "the trial lease (trial_timeout_seconds) must be positive",
        )

    @classmethod
    def from_settings(cls, settings: Settings, *, call_timeout_seconds: float) -> BreakerPolicy:
        """The configured policy for a dependency whose calls time out after the given time."""
        return cls(
            failure_threshold=settings.circuit_failure_threshold,
            failure_window_seconds=settings.circuit_failure_window_seconds,
            reset_seconds=settings.circuit_reset_seconds,
            reset_max_seconds=settings.circuit_reset_max_seconds,
            endpoint_error_reset_seconds=settings.circuit_endpoint_error_reset_seconds,
            trial_timeout_seconds=TRIAL_LEASE_MARGIN_SECONDS + call_timeout_seconds,
        )


@dataclass(frozen=True, slots=True)
class Transition:
    """A state change, reported once: by the call whose store operation made it."""

    old: CircuitState
    new: CircuitState
    reason: TransitionReason


@dataclass(frozen=True, slots=True)
class Admission:
    """The store's answer to a caller asking to make a call.

    ``trial_started_at`` is the lease a trial holds (None unless ``is_trial``); a cancelled
    trial gives back exactly that lease. ``retry_after_seconds`` is 0 when admitted, else the
    time until the next trial can start: the end of the open period while open, the end of
    the trial's lease while half-open (the trial usually finishes sooner), the first open
    period while forced open.
    """

    admitted: bool
    is_trial: bool
    state: CircuitState
    retry_after_seconds: float
    trial_started_at: datetime | None = None
    transition: Transition | None = None


@dataclass(frozen=True, slots=True)
class BreakerStatus:
    """One breaker's stored state: a row of ``circuit_breakers``."""

    state: CircuitState
    mode: BreakerMode
    consecutive_failures: int
    last_failure_at: datetime | None
    opened_at: datetime | None
    open_until: datetime | None  # no trial before this
    open_seconds: float | None  # the current open period; doubles on each failed trial
    trial_started_at: datetime | None
    updated_at: datetime


class BreakerStore(Protocol):
    """Where the breakers keep their state. Each operation is atomic across processes.

    A breaker without a stored state is closed; any operation creates its row. Times are
    the callers' (``now``), never the database's, and must be timezone-aware. The record
    operations return the transition they made, if any.
    """

    async def admit(self, name: str, *, now: datetime, policy: BreakerPolicy) -> Admission:
        """Admit or refuse one call; may move open to half-open and hand out the trial lease."""
        ...

    async def record_success(
        self, name: str, *, now: datetime, was_trial: bool
    ) -> Transition | None:
        """A call admitted as ``was_trial`` succeeded (or the service answered at all)."""
        ...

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
        """A call admitted as ``was_trial`` failed; ``wait_seconds`` is a server-stated wait."""
        ...

    async def release_trial(self, name: str, *, now: datetime, trial_started_at: datetime) -> None:
        """A trial ended without a verdict: give its lease back if it still holds it."""
        ...

    async def snapshot(self) -> dict[str, BreakerStatus]:
        """Every stored breaker by name, for the dashboard and the metrics."""
        ...


# The transitions, shared by both stores so they cannot behave differently. Each takes the
# current row and returns the new one (the same object when nothing changes). A result only
# counts in the state its call was admitted in: an ordinary call's while closed, a trial's
# while half-open. A late result from an earlier state changes nothing, and nothing is
# recorded while an operator forces a mode.


def _new_row(now: datetime) -> BreakerStatus:
    return BreakerStatus(
        state=CircuitState.CLOSED,
        mode=BreakerMode.AUTO,
        consecutive_failures=0,
        last_failure_at=None,
        opened_at=None,
        open_until=None,
        open_seconds=None,
        trial_started_at=None,
        updated_at=now,
    )


def _admit(
    current: BreakerStatus, now: datetime, policy: BreakerPolicy
) -> tuple[BreakerStatus, Admission]:
    if current.mode is BreakerMode.FORCED_OPEN:
        return current, Admission(False, False, CircuitState.OPEN, policy.reset_seconds)
    if current.mode is BreakerMode.FORCED_CLOSED or current.state is CircuitState.CLOSED:
        return current, Admission(True, False, CircuitState.CLOSED, 0.0)
    if current.state is CircuitState.OPEN:
        free_at = current.open_until
    else:
        free_at = _later(current.trial_started_at, policy.trial_timeout_seconds)
    if free_at is not None and now < free_at:
        return current, Admission(False, False, current.state, (free_at - now).total_seconds())
    trial = replace(current, state=CircuitState.HALF_OPEN, trial_started_at=now, updated_at=now)
    started = None
    if current.state is CircuitState.OPEN:
        started = Transition(
            CircuitState.OPEN, CircuitState.HALF_OPEN, TransitionReason.TRIAL_STARTED
        )
    return trial, Admission(
        True, True, CircuitState.HALF_OPEN, 0.0, trial_started_at=now, transition=started
    )


def _succeeded(
    current: BreakerStatus, now: datetime, was_trial: bool
) -> tuple[BreakerStatus, Transition | None]:
    if current.mode is not BreakerMode.AUTO:
        return current, None
    if was_trial and current.state is CircuitState.HALF_OPEN:
        closed = replace(
            current,
            state=CircuitState.CLOSED,
            consecutive_failures=0,
            opened_at=None,
            open_until=None,
            open_seconds=None,
            trial_started_at=None,
            updated_at=now,
        )
        return closed, Transition(
            CircuitState.HALF_OPEN, CircuitState.CLOSED, TransitionReason.TRIAL_SUCCEEDED
        )
    if not was_trial and current.state is CircuitState.CLOSED and current.consecutive_failures:
        return replace(current, consecutive_failures=0, updated_at=now), None
    return current, None


def _failed(
    current: BreakerStatus,
    now: datetime,
    policy: BreakerPolicy,
    was_trial: bool,
    kind: FailureKind,
    wait_seconds: float,
) -> tuple[BreakerStatus, Transition | None]:
    admitted_in = CircuitState.HALF_OPEN if was_trial else CircuitState.CLOSED
    if current.mode is not BreakerMode.AUTO or current.state is not admitted_in:
        return current, None
    wait = clamp_wait(wait_seconds)
    if kind is FailureKind.SERVER_WAIT and wait > 0:  # not counted, period unchanged
        opened = _opened(
            current,
            now,
            seconds=wait,
            period=current.open_seconds,
            failures=current.consecutive_failures,
            last_failure_at=current.last_failure_at,
        )
        return opened, Transition(current.state, CircuitState.OPEN, TransitionReason.RETRY_AFTER)
    window = timedelta(seconds=policy.failure_window_seconds)
    in_streak = current.last_failure_at is not None and now - current.last_failure_at <= window
    failures = current.consecutive_failures + 1 if was_trial or in_streak else 1
    if kind is FailureKind.ENDPOINT_ERROR:
        base = policy.endpoint_error_reset_seconds
        period = base
        if current.open_seconds is not None:  # a trial failed again: double, up to the cap
            cap = max(base, policy.reset_max_seconds)
            period = min(max(2 * current.open_seconds, base), cap)
        opened = _opened(
            current,
            now,
            seconds=max(period, wait),
            period=period,
            failures=failures,
            last_failure_at=now,
        )
        return opened, Transition(current.state, CircuitState.OPEN, TransitionReason.ENDPOINT_ERROR)
    if was_trial:
        period = policy.reset_seconds
        if current.open_seconds is not None:
            period = min(2 * current.open_seconds, policy.reset_max_seconds)
        opened = _opened(
            current, now, seconds=period, period=period, failures=failures, last_failure_at=now
        )
        return opened, Transition(
            CircuitState.HALF_OPEN, CircuitState.OPEN, TransitionReason.TRIAL_FAILED
        )
    if failures >= policy.failure_threshold:
        period = policy.reset_seconds
        opened = _opened(
            current, now, seconds=period, period=period, failures=failures, last_failure_at=now
        )
        return opened, Transition(
            CircuitState.CLOSED, CircuitState.OPEN, TransitionReason.THRESHOLD
        )
    return replace(
        current, consecutive_failures=failures, last_failure_at=now, updated_at=now
    ), None


def _opened(
    current: BreakerStatus,
    now: datetime,
    *,
    seconds: float,
    period: float | None,
    failures: int,
    last_failure_at: datetime | None,
) -> BreakerStatus:
    return replace(
        current,
        state=CircuitState.OPEN,
        consecutive_failures=failures,
        last_failure_at=last_failure_at,
        opened_at=now,
        open_until=now + timedelta(seconds=seconds),
        open_seconds=period,
        trial_started_at=None,
        updated_at=now,
    )


def _released(current: BreakerStatus, now: datetime, trial_started_at: datetime) -> BreakerStatus:
    if current.state is CircuitState.HALF_OPEN and current.trial_started_at == trial_started_at:
        return replace(current, trial_started_at=None, updated_at=now)
    return current


def _later(moment: datetime | None, seconds: float) -> datetime | None:
    return None if moment is None else moment + timedelta(seconds=seconds)


def clamp_wait(seconds: float | None) -> float:
    """A server-stated wait, at most ``SERVER_WAIT_CAP_SECONDS``; 0 when there is none."""
    if seconds is None or not seconds > 0:  # also NaN
        return 0.0
    return min(seconds, SERVER_WAIT_CAP_SECONDS)


class MemoryBreakerStore(BreakerStore):
    """``BreakerStore`` in process memory, for unit tests and the offline eval runner."""

    def __init__(self) -> None:
        self._rows: dict[str, BreakerStatus] = {}

    async def admit(self, name: str, *, now: datetime, policy: BreakerPolicy) -> Admission:
        self._rows[name], admission = _admit(self._row(name, now), now, policy)
        return admission

    async def record_success(
        self, name: str, *, now: datetime, was_trial: bool
    ) -> Transition | None:
        self._rows[name], transition = _succeeded(self._row(name, now), now, was_trial)
        return transition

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
        current = self._row(name, now)
        self._rows[name], transition = _failed(current, now, policy, was_trial, kind, wait_seconds)
        return transition

    async def release_trial(self, name: str, *, now: datetime, trial_started_at: datetime) -> None:
        require_aware(trial_started_at=trial_started_at)
        self._rows[name] = _released(self._row(name, now), now, trial_started_at)

    async def snapshot(self) -> dict[str, BreakerStatus]:
        return dict(self._rows)

    def set_mode(self, name: str, mode: BreakerMode, *, now: datetime) -> None:
        """What the operator's SQL statement does to a PostgreSQL row (docs/resilience.md)."""
        self._rows[name] = replace(self._row(name, now), mode=mode, updated_at=now)

    def _row(self, name: str, now: datetime) -> BreakerStatus:
        require_text(name=name)
        require_aware(now=now)
        return self._rows.setdefault(name, _new_row(now))


# Create the row if missing, then lock it: concurrent callers on any connection queue up on
# the lock and each sees the row as the previous one left it. Two statements, as in the
# store's ledger_begin: only a statement started after a waited-for insert commits sees it.
_ENSURE_BREAKER = """
INSERT INTO circuit_breakers (name, state, mode, consecutive_failures, updated_at)
VALUES (%(name)s, 'closed', 'auto', 0, %(now)s)
ON CONFLICT (name) DO NOTHING
"""

_LOCK_BREAKER = """
SELECT state, mode, consecutive_failures, last_failure_at, opened_at, open_until,
       open_seconds, trial_started_at, updated_at
FROM circuit_breakers WHERE name = %(name)s
FOR UPDATE
"""

# The mode is the operator's: the breaker never writes it.
_WRITE_BREAKER = """
UPDATE circuit_breakers SET
    state = %(state)s,
    consecutive_failures = %(consecutive_failures)s,
    last_failure_at = %(last_failure_at)s,
    opened_at = %(opened_at)s,
    open_until = %(open_until)s,
    open_seconds = %(open_seconds)s,
    trial_started_at = %(trial_started_at)s,
    updated_at = %(updated_at)s
WHERE name = %(name)s
"""

_SELECT_BREAKERS = """
SELECT name, state, mode, consecutive_failures, last_failure_at, opened_at, open_until,
       open_seconds, trial_started_at, updated_at
FROM circuit_breakers ORDER BY name
"""


class PostgresBreakerStore(BreakerStore):
    """``BreakerStore`` on the application database (table ``circuit_breakers``).

    Each operation is one short READ COMMITTED transaction holding the breaker's row lock,
    so it is atomic across connections and processes. A whole operation is bounded by
    ``timeout_seconds`` here (the server may be unreachable) and each statement also by the
    server, so a slow database fails fast and the breaker then steps aside. The server also
    ends a transaction left idle that long: a worker cut off in the middle of one must not
    keep the row locked for the others. Driver errors become ``TransientError`` or
    ``PermanentError`` as in the application store.
    """

    def __init__(self, pool: Pool, *, timeout_seconds: float = 2.0) -> None:
        require(is_positive(timeout_seconds), "timeout_seconds must be positive")
        self._pool = pool
        self._timeout = timeout_seconds
        self._running: set[asyncio.Task[Any]] = set()

    async def admit(self, name: str, *, now: datetime, policy: BreakerPolicy) -> Admission:
        return await self._change("admit", name, now, lambda row: _admit(row, now, policy))

    async def record_success(
        self, name: str, *, now: datetime, was_trial: bool
    ) -> Transition | None:
        return await self._change(
            "record_success", name, now, lambda row: _succeeded(row, now, was_trial)
        )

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
        return await self._change(
            "record_failure",
            name,
            now,
            lambda row: _failed(row, now, policy, was_trial, kind, wait_seconds),
        )

    async def release_trial(self, name: str, *, now: datetime, trial_started_at: datetime) -> None:
        require_aware(trial_started_at=trial_started_at)
        await self._change(
            "release_trial", name, now, lambda row: (_released(row, now, trial_started_at), None)
        )

    async def snapshot(self) -> dict[str, BreakerStatus]:
        async def read() -> list[dict[str, Any]]:
            async with (
                self._pool.connection(timeout=self._timeout) as conn,
                conn.cursor(row_factory=dict_row) as cursor,
            ):
                await cursor.execute(_SELECT_BREAKERS)
                return await cursor.fetchall()

        rows = await self._bounded("snapshot", read())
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

        async def change() -> R:
            async with (
                self._pool.connection(timeout=self._timeout) as conn,
                conn.transaction(),
                conn.cursor(row_factory=dict_row) as cursor,
            ):
                await cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                await cursor.execute(
                    "SELECT set_config('statement_timeout', %(timeout)s, true), "
                    "set_config('idle_in_transaction_session_timeout', %(timeout)s, true)",
                    {"timeout": f"{max(1, round(self._timeout * 1000))}ms"},
                )
                await cursor.execute(_ENSURE_BREAKER, {"name": name, "now": now})
                await cursor.execute(_LOCK_BREAKER, {"name": name})
                row = await cursor.fetchone()
                if row is None:  # only if the row were deleted in between: nothing deletes them
                    raise TransientError(f"{operation}: breaker {name!r} vanished; retry")
                current = _status_from_row(row)
                updated, result = step(current)
                if updated != current:
                    await cursor.execute(_WRITE_BREAKER, _row_params(name, updated))
            return result

        return await self._bounded(operation, change())

    async def _bounded[R](self, operation: str, work: Coroutine[Any, Any, R]) -> R:
        """Run ``work`` for at most the timeout, then leave it behind to clean up by itself.

        Not ``asyncio.timeout``: that waits until the cancelled work has ended, and psycopg
        gives a silent server 10 more seconds to confirm the cancellation of a query.
        """
        task = asyncio.create_task(work)
        self._running.add(task)  # keep a reference until it is done
        task.add_done_callback(self._ended)
        try:
            await asyncio.wait({task}, timeout=self._timeout)
            if not task.done():
                raise TransientError(
                    f"{operation}: no answer from the database in {self._timeout:g} s"
                )
            return task.result()
        except psycopg.Error as exc:
            raise database_error(exc, operation) from None
        finally:
            task.cancel()  # does nothing once it is done

    def _ended(self, task: asyncio.Task[Any]) -> None:
        self._running.discard(task)
        if not task.cancelled():
            task.exception()  # seen: an abandoned operation's error is not news


def _status_from_row(row: dict[str, Any]) -> BreakerStatus:
    return BreakerStatus(
        state=CircuitState(row["state"]),
        mode=BreakerMode(row["mode"]),
        consecutive_failures=row["consecutive_failures"],
        last_failure_at=row["last_failure_at"],
        opened_at=row["opened_at"],
        open_until=row["open_until"],
        open_seconds=row["open_seconds"],
        trial_started_at=row["trial_started_at"],
        updated_at=row["updated_at"],
    )


def _row_params(name: str, row: BreakerStatus) -> dict[str, Any]:
    return {
        "name": name,
        "state": row.state.value,
        "consecutive_failures": row.consecutive_failures,
        "last_failure_at": row.last_failure_at,
        "opened_at": row.opened_at,
        "open_until": row.open_until,
        "open_seconds": row.open_seconds,
        "trial_started_at": row.trial_started_at,
        "updated_at": row.updated_at,
    }
