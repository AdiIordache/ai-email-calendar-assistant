"""Where the circuit breakers keep their state: in memory, or in the application database.

Both apply the rules of ``assistant.breakers`` to one stored row, so they cannot behave
differently.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from dataclasses import replace
from datetime import datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row

from assistant import breakers
from assistant.bounded_wait import answer_in_time
from assistant.breakers import (
    Admission,
    BreakerMode,
    BreakerPolicy,
    BreakerStatus,
    BreakerStore,
    CircuitState,
    FailureKind,
    Transition,
)
from assistant.ports import TransientError
from assistant.store.postgres import Pool, database_error
from assistant.store.rules import require_aware, require_text


class MemoryBreakerStore(BreakerStore):
    """``BreakerStore`` in process memory: for tests, and to try out settings without a database."""

    def __init__(self) -> None:
        self._rows: dict[str, BreakerStatus] = {}

    async def admit(self, name: str, *, now: datetime, policy: BreakerPolicy) -> Admission:
        self._rows[name], admission = breakers.admit(self._row(name, now), now, policy)
        return admission

    async def record_success(
        self, name: str, *, now: datetime, trial_started_at: datetime | None
    ) -> Transition | None:
        self._rows[name], transition = breakers.succeeded(
            self._row(name, now), now, trial_started_at
        )
        return transition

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
        current = self._row(name, now)
        self._rows[name], transition = breakers.failed(
            current, now, policy, trial_started_at, kind, wait_seconds, reason
        )
        return transition

    async def release_trial(self, name: str, *, now: datetime, trial_started_at: datetime) -> None:
        require_aware(trial_started_at=trial_started_at)
        self._rows[name] = breakers.released(self._row(name, now), now, trial_started_at)

    async def end_endpoint_error_wait(self, name: str, *, now: datetime) -> bool:
        self._rows[name], ended = breakers.endpoint_wait_ended(self._row(name, now), now)
        return ended

    async def snapshot(self) -> dict[str, BreakerStatus]:
        return dict(self._rows)

    def set_mode(self, name: str, mode: BreakerMode, *, now: datetime) -> None:
        """What the operator's SQL statement does to a PostgreSQL row (docs/resilience.md)."""
        self._rows[name] = replace(self._row(name, now), mode=mode, updated_at=now)

    def _row(self, name: str, now: datetime) -> BreakerStatus:
        require_text(name=name)
        require_aware(now=now)
        return self._rows.setdefault(name, breakers.new_row(now))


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
       open_seconds, trial_started_at, updated_at, open_reason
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
    updated_at = %(updated_at)s,
    open_reason = %(open_reason)s
WHERE name = %(name)s
"""

_SELECT_BREAKERS = """
SELECT name, state, mode, consecutive_failures, last_failure_at, opened_at, open_until,
       open_seconds, trial_started_at, updated_at, open_reason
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
        breakers.require(breakers.is_positive(timeout_seconds), "timeout_seconds must be positive")
        self._pool = pool
        self._timeout = timeout_seconds

    async def admit(self, name: str, *, now: datetime, policy: BreakerPolicy) -> Admission:
        return await self._change("admit", name, now, lambda row: breakers.admit(row, now, policy))

    async def record_success(
        self, name: str, *, now: datetime, trial_started_at: datetime | None
    ) -> Transition | None:
        return await self._change(
            "record_success", name, now, lambda row: breakers.succeeded(row, now, trial_started_at)
        )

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
        return await self._change(
            "record_failure",
            name,
            now,
            lambda row: breakers.failed(
                row, now, policy, trial_started_at, kind, wait_seconds, reason
            ),
        )

    async def release_trial(self, name: str, *, now: datetime, trial_started_at: datetime) -> None:
        require_aware(trial_started_at=trial_started_at)
        await self._change(
            "release_trial",
            name,
            now,
            lambda row: (breakers.released(row, now, trial_started_at), None),
        )

    async def end_endpoint_error_wait(self, name: str, *, now: datetime) -> bool:
        return await self._change(
            "end_endpoint_error_wait", name, now, lambda row: breakers.endpoint_wait_ended(row, now)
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
        """Run ``work`` for at most the timeout, its driver errors classified."""
        too_late = f"{operation}: no answer from the database in {self._timeout:g} s"
        try:
            return await answer_in_time(work, self._timeout, too_late=too_late)
        except psycopg.Error as exc:
            raise database_error(exc, operation) from None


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
        open_reason=row["open_reason"],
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
        "open_reason": row.open_reason,
    }
