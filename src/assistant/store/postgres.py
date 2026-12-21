"""The application store on PostgreSQL (psycopg 3, async).

It backs the exactly-once guarantees of DESIGN.md section 5.3, so every write that can
race is a single atomic statement or a short READ COMMITTED transaction. Driver errors
become ``TransientError`` (``OperationalError``: connection loss, pool timeout, deadlock,
server shutdown) or ``PermanentError`` (any other ``psycopg.Error``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import psycopg
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from assistant.ports import PermanentError, Store, TransientError

type Pool = AsyncConnectionPool[AsyncConnection[Any]]

CURSOR_KEY = "gmail_history_cursor"

# One statement, so concurrent writers serialise on the row. The CASE guards the casts:
# PostgreSQL does not promise to evaluate AND left to right. numeric fits 64-bit ids.
_SET_CURSOR = """
INSERT INTO kv (key, value) VALUES (%(key)s, %(value)s)
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
WHERE CASE
    WHEN kv.value ~ '^[0-9]+$' AND EXCLUDED.value ~ '^[0-9]+$'
        THEN EXCLUDED.value::numeric > kv.value::numeric
    ELSE true
END
"""


async def create_pool(
    dsn: str,
    *,
    min_size: int = 1,
    max_size: int = 5,
    timeout: float = 30.0,  # noqa: ASYNC109 (a pool setting: how long a caller waits for a connection)
) -> Pool:
    """Open a connection pool for the store, waiting until ``min_size`` connections exist.

    ``timeout`` bounds both that wait and, later, each wait for a free connection. Every
    connection is checked before it is handed out, so one the server dropped is replaced
    instead of failing the next query.
    """
    pool: Pool = AsyncConnectionPool(
        dsn,
        min_size=min_size,
        max_size=max_size,
        timeout=timeout,
        open=False,
        check=AsyncConnectionPool.check_connection,
    )
    try:
        await pool.open(wait=True, timeout=timeout)
    except psycopg.Error as exc:
        raise database_error(exc, "create_pool") from None
    return pool


def database_error(exc: psycopg.Error, operation: str) -> TransientError | PermanentError:
    """Classify a driver error: OperationalError is transient, anything else permanent.

    The message keeps the primary text only. The DETAIL part can quote row values, such
    as an approval token, so raise the result ``from None`` to keep it out of logs too.
    """
    primary = exc.diag.message_primary or str(exc).partition("\n")[0]
    message = f"{operation} failed: {type(exc).__name__}: {primary}"
    if isinstance(exc, psycopg.OperationalError):
        return TransientError(message)
    return PermanentError(message)


class PostgresStore(Store):
    """``Store`` on a psycopg connection pool (see ``create_pool``)."""

    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    # ------------------------------------------------------------------ cursor

    async def get_cursor(self) -> str | None:
        row = await self._fetch_one(
            "get_cursor", "SELECT value FROM kv WHERE key = %(key)s", {"key": CURSOR_KEY}
        )
        return None if row is None else str(row["value"])

    async def set_cursor(self, cursor: str) -> None:
        await self._execute("set_cursor", _SET_CURSOR, {"key": CURSOR_KEY, "value": cursor})

    # ------------------------------------------------------------------ processed messages

    async def mark_processed(self, message_id: str) -> bool:
        row = await self._fetch_one(
            "mark_processed",
            "INSERT INTO processed_messages (message_id) VALUES (%(id)s)"
            " ON CONFLICT (message_id) DO NOTHING RETURNING message_id",
            {"id": message_id},
        )
        return row is not None

    # ------------------------------------------------------------------ plumbing

    @asynccontextmanager
    async def _connection(self, operation: str) -> AsyncIterator[AsyncConnection[Any]]:
        """A pooled connection; the transaction commits when the block exits cleanly."""
        try:
            async with self._pool.connection() as conn:
                yield conn
        except psycopg.Error as exc:
            raise database_error(exc, operation) from None

    async def _execute(self, operation: str, query: str, params: dict[str, Any]) -> None:
        async with self._connection(operation) as conn:
            await conn.execute(query, params)

    async def _fetch_one(
        self, operation: str, query: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        async with (
            self._connection(operation) as conn,
            conn.cursor(row_factory=dict_row) as cursor,
        ):
            await cursor.execute(query, params)
            return await cursor.fetchone()
