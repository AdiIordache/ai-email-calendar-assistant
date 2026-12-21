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
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol

import psycopg
from psycopg.rows import dict_row
from temporalio.common import RetryPolicy

from assistant.config import Settings
from assistant.domain.models import (
    BusyEvent,
    CalendarEvent,
    Email,
    LLMRequest,
    LLMResponse,
    NewMessages,
    OutgoingEmail,
    SentMessage,
)
from assistant.google.transport import DEFAULT_TIMEOUT_SECONDS as GOOGLE_CALL_TIMEOUT_SECONDS
from assistant.llm.factory import build_llm_client
from assistant.ports import (
    CalendarPort,
    ContentRefusedError,
    EndpointUnavailableError,
    GmailPort,
    LLMClient,
    PermanentError,
    TransientError,
)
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

# A wait the server asks for (Retry-After) is honoured up to this long.
SERVER_WAIT_CAP_SECONDS = 3600.0
# A trial may hold its lease this long beyond the call timeout before it is presumed crashed.
TRIAL_LEASE_MARGIN_SECONDS = 75.0
# A breaker whose own store fails logs at most one warning per this many seconds.
_STORE_WARNING_INTERVAL_SECONDS = 60.0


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
        _require(self.failure_threshold >= 1, "CIRCUIT_FAILURE_THRESHOLD must be at least 1")
        _require(
            _positive(self.failure_window_seconds),
            "CIRCUIT_FAILURE_WINDOW_SECONDS must be positive",
        )
        _require(_positive(self.reset_seconds), "CIRCUIT_RESET_SECONDS must be positive")
        _require(
            _positive(self.reset_max_seconds) and self.reset_max_seconds >= self.reset_seconds,
            "CIRCUIT_RESET_MAX_SECONDS must be at least CIRCUIT_RESET_SECONDS",
        )
        _require(
            _positive(self.endpoint_error_reset_seconds),
            "CIRCUIT_ENDPOINT_ERROR_RESET_SECONDS must be positive",
        )
        _require(
            _positive(self.trial_timeout_seconds),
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
    wait = _clamp_wait(wait_seconds)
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


def _clamp_wait(seconds: float | None) -> float:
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
        _require(_positive(timeout_seconds), "timeout_seconds must be positive")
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


# ---------------------------------------------------------------------------- circuit breaker


class CircuitOpenError(TransientError):
    """The breaker refused the call. ``retry_after_seconds``: time until the next trial."""

    retry_after_seconds: float

    def __init__(self, name: str, retry_after_seconds: float) -> None:
        super().__init__(
            f"circuit breaker {name!r} refused the call; next trial in {retry_after_seconds:.1f} s",
            retry_after_seconds=retry_after_seconds,
        )
        self.name = name


type OnChange = Callable[[str, CircuitState, CircuitState, TransitionReason], None]


def _utc_now() -> datetime:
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
        clock: Callable[[], datetime] = _utc_now,
        on_change: OnChange | None = None,
    ) -> None:
        _require(bool(name), "a circuit breaker needs a name")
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
        now = self._now()
        admission: Admission | None = None
        admitting = self._start(self._store.admit(self._name, now=now, policy=self._policy))
        try:
            admission = await asyncio.shield(admitting)
        except asyncio.CancelledError:
            self._start(self._decline(admitting))
            raise
        except (TransientError, PermanentError) as exc:
            self._store_failed(now, exc)
        if admission is None:  # fail open: the breaker must not be the cause of an outage
            return await fn()
        self._report(admission.transition)
        if not admission.admitted:
            raise CircuitOpenError(self._name, admission.retry_after_seconds)
        lease = admission.trial_started_at
        try:
            result = await fn()
        except asyncio.CancelledError:
            if lease is not None:
                await asyncio.shield(self._start(self._release(lease)))
            raise
        except _DEPENDENCY_FAILURES as exc:
            await asyncio.shield(
                self._start(self._record_failure(exc, was_trial=admission.is_trial))
            )
            raise
        except PermanentError:  # the dependency answered: the request was the problem
            await asyncio.shield(self._start(self._record_success(was_trial=admission.is_trial)))
            raise
        except Exception:  # a bug, not evidence about the dependency
            if lease is not None:
                await asyncio.shield(self._start(self._release(lease)))
            raise
        await asyncio.shield(self._start(self._record_success(was_trial=admission.is_trial)))
        return result

    def _now(self) -> datetime:
        now = self._clock()
        if now.utcoffset() is None:
            raise ValueError("the circuit breaker's clock must return timezone-aware datetimes")
        return now

    async def _record_success(self, *, was_trial: bool) -> None:
        now = self._now()
        try:
            transition = await self._store.record_success(self._name, now=now, was_trial=was_trial)
        except (TransientError, PermanentError) as exc:
            self._store_failed(now, exc)
            return
        self._report(transition)

    async def _record_failure(self, error: Exception, *, was_trial: bool) -> None:
        now = self._now()
        kind, wait = _failure_kind(error)
        try:
            transition = await self._store.record_failure(
                self._name,
                now=now,
                policy=self._policy,
                was_trial=was_trial,
                kind=kind,
                wait_seconds=wait,
            )
        except (TransientError, PermanentError) as exc:
            self._store_failed(now, exc)
            return
        self._report(transition)

    def _start[R](self, work: Coroutine[Any, Any, R]) -> asyncio.Task[R]:
        """Run a store operation as a task of its own. Awaited through ``asyncio.shield`` it
        finishes even if the caller is cancelled meanwhile, so no trial's lease is left behind."""
        task = asyncio.create_task(work)
        self._bookkeeping.add(task)  # keep a reference until it is done
        task.add_done_callback(self._bookkeeping.discard)
        return task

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


def _failure_kind(error: Exception) -> tuple[FailureKind, float]:
    """How a failed call acts on the circuit, and the wait the server asked for (or 0)."""
    wait = _clamp_wait(error.retry_after_seconds if isinstance(error, TransientError) else None)
    if isinstance(error, EndpointUnavailableError):
        return FailureKind.ENDPOINT_ERROR, wait
    if wait > 0:
        return FailureKind.SERVER_WAIT, wait
    return FailureKind.TRANSIENT, 0.0


# ---------------------------------------------------------------------------- guarded ports
# Each wrapper must define every method of its protocol: one it lacks would be inherited
# from the protocol and quietly return None. A test compares them.


class GuardedGmail(GmailPort):
    """A ``GmailPort`` whose every call goes through one breaker."""

    def __init__(self, inner: GmailPort, breaker: CircuitBreaker) -> None:
        self._inner = inner
        self._breaker = breaker

    async def get_profile_address(self) -> str:
        return await self._breaker.call(self._inner.get_profile_address)

    async def list_new_messages(self, cursor: str | None) -> NewMessages:
        return await self._breaker.call(lambda: self._inner.list_new_messages(cursor))

    async def get_message(self, message_id: str) -> Email:
        return await self._breaker.call(lambda: self._inner.get_message(message_id))

    async def modify_labels(self, message_id: str, add: list[str], remove: list[str]) -> None:
        await self._breaker.call(lambda: self._inner.modify_labels(message_id, add, remove))

    async def send(self, mail: OutgoingEmail) -> SentMessage:
        return await self._breaker.call(lambda: self._inner.send(mail))

    async def find_sent(self, key: str, *, thread_id: str | None = None) -> SentMessage | None:
        return await self._breaker.call(lambda: self._inner.find_sent(key, thread_id=thread_id))


class GuardedCalendar(CalendarPort):
    """A ``CalendarPort`` whose every call goes through one breaker."""

    def __init__(self, inner: CalendarPort, breaker: CircuitBreaker) -> None:
        self._inner = inner
        self._breaker = breaker

    async def list_events(self, start: datetime, end: datetime) -> list[BusyEvent]:
        return await self._breaker.call(lambda: self._inner.list_events(start, end))

    async def create_event(self, event: CalendarEvent) -> str:
        return await self._breaker.call(lambda: self._inner.create_event(event))

    async def event_exists(self, event_id: str) -> bool:
        return await self._breaker.call(lambda: self._inner.event_exists(event_id))


class GuardedLLM(LLMClient):
    """An ``LLMClient`` whose every call goes through one breaker."""

    def __init__(self, inner: LLMClient, breaker: CircuitBreaker) -> None:
        self._inner = inner
        self._breaker = breaker

    async def complete(self, request: LLMRequest) -> LLMResponse:
        return await self._breaker.call(lambda: self._inner.complete(request))


# ---------------------------------------------------------------------------- model failover


_FAILOVER_ERRORS: tuple[type[Exception], ...] = (ContentRefusedError, *_DEPENDENCY_FAILURES)


class FailoverReason(StrEnum):
    TRANSIENT = "transient"
    CIRCUIT_OPEN = "circuit_open"
    ENDPOINT_ERROR = "endpoint_error"
    RATE_LIMITED = "rate_limited"
    CONTENT_REFUSED = "content_refused"


class FailoverLLM(LLMClient):
    """Asks ``primary``, and ``fallback`` when the primary cannot serve the request.

    That is any dependency failure (an open circuit included) and refused content; another
    ``PermanentError`` means the request itself is wrong, so nobody else is asked. When
    both fail, the fallback's error is raised with the primary's as its cause; when both
    circuits are open, the error with the shorter wait. ``on_failover`` receives a
    ``FailoverReason`` for each request passed on, and cannot break the call.
    """

    def __init__(
        self,
        primary: LLMClient,
        fallback: LLMClient,
        *,
        on_failover: Callable[[str], None] | None = None,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._on_failover = on_failover

    async def complete(self, request: LLMRequest) -> LLMResponse:
        first: Exception
        try:
            return await self._primary.complete(request)
        except _FAILOVER_ERRORS as exc:
            first = exc
        self._report(_failover_reason(first))
        try:
            return await self._fallback.complete(request)
        except Exception as second:
            if (
                isinstance(first, CircuitOpenError)
                and isinstance(second, CircuitOpenError)
                and first.retry_after_seconds < second.retry_after_seconds
            ):
                raise first from second
            raise second from first

    def _report(self, reason: FailoverReason) -> None:
        if self._on_failover is None:
            return
        try:
            self._on_failover(reason)
        except Exception:
            logger.warning("model failover: on_failover failed", exc_info=True)


def _failover_reason(error: Exception) -> FailoverReason:
    if isinstance(error, ContentRefusedError):
        return FailoverReason.CONTENT_REFUSED
    if isinstance(error, CircuitOpenError):
        return FailoverReason.CIRCUIT_OPEN
    match _failure_kind(error)[0]:
        case FailureKind.ENDPOINT_ERROR:
            return FailoverReason.ENDPOINT_ERROR
        case FailureKind.SERVER_WAIT:
            return FailoverReason.RATE_LIMITED
        case FailureKind.TRANSIENT:
            return FailoverReason.TRANSIENT


# ---------------------------------------------------------------------------- construction

GMAIL, CALENDAR, LLM, LLM_FALLBACK = "gmail", "calendar", "llm", "llm_fallback"


class Breakers(Mapping[str, CircuitBreaker]):
    """The application's breakers by name, for wiring the ports and exposing their state."""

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


def build_breakers(
    settings: Settings, store: BreakerStore, *, on_change: OnChange | None = None
) -> Breakers:
    """The breakers ``gmail``, ``calendar``, ``llm`` and ``llm_fallback``.

    Their state is in the store, so these model breakers and the ones inside
    ``build_resilient_llm`` act as one; each transition is reported by whichever made it.
    """
    google = BreakerPolicy.from_settings(settings, call_timeout_seconds=GOOGLE_CALL_TIMEOUT_SECONDS)
    model = _model_policy(settings)
    policies = {GMAIL: google, CALENDAR: google, LLM: model, LLM_FALLBACK: model}
    return Breakers(
        [
            CircuitBreaker(name, store, policy, on_change=on_change)
            for name, policy in policies.items()
        ],
        store,
    )


def build_resilient_llm(
    settings: Settings,
    store: BreakerStore,
    *,
    build: Callable[[Settings], LLMClient] = build_llm_client,
    on_change: OnChange | None = None,
    on_failover: Callable[[str], None] | None = None,
) -> LLMClient:
    """The configured model behind its breaker, with failover when a fallback is configured.

    A configuration error in either model is raised here, naming the variable, so it shows
    at start-up and not at the first outage.
    """
    policy = _model_policy(settings)
    primary = GuardedLLM(build(settings), CircuitBreaker(LLM, store, policy, on_change=on_change))
    try:
        fallback_settings = settings.fallback_llm()
    except ValueError as exc:
        raise PermanentError(f"LLM_FALLBACK_PROVIDER is not usable: {exc}") from exc
    if fallback_settings is None:
        return primary
    if not fallback_settings.llm_model.strip():
        raise PermanentError("LLM_FALLBACK_MODEL must be set when LLM_FALLBACK_PROVIDER is set")
    try:
        fallback_model = build(fallback_settings)
    except PermanentError as exc:
        raise PermanentError(
            f"the failover model is misconfigured: {exc} "
            "(LLM_FALLBACK_API_KEY and LLM_FALLBACK_ENDPOINT override the provider's own "
            "variables)"
        ) from exc
    fallback = GuardedLLM(
        fallback_model, CircuitBreaker(LLM_FALLBACK, store, policy, on_change=on_change)
    )
    return FailoverLLM(primary, fallback, on_failover=on_failover)


def _model_policy(settings: Settings) -> BreakerPolicy:
    return BreakerPolicy.from_settings(settings, call_timeout_seconds=settings.llm_timeout_seconds)


def _positive(value: float) -> bool:
    return math.isfinite(value) and value > 0
