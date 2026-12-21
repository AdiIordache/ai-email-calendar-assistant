"""Apply the SQL migrations the database has not seen yet.

Every ``*.sql`` file in the migrations directory runs once, in file-name order, each in
its own transaction (so a file must not contain transaction control or statements that
cannot run in a transaction). Applied names are recorded in ``schema_migrations``.

Run as ``python -m assistant.store.migrate``; the database is ``DATABASE_URL``.
"""

from __future__ import annotations

import asyncio
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path

import psycopg
from psycopg.rows import TupleRow

from assistant.config import get_settings
from assistant.store.connection import BoundedConnection, answer_limit, bounded_conninfo
from assistant.store.postgres import database_error

# Key of the session advisory lock held for a whole run: concurrent starts queue up.
_LOCK_KEY = int.from_bytes(b"asst-mig", "big")

_CREATE_LOG = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    name       text PRIMARY KEY,
    applied_at timestamptz NOT NULL
)
"""


async def migrate(
    dsn: str,
    *,
    directory: Path | None = None,
    connect_timeout: float = 5.0,
    statement_timeout: float = 300.0,
) -> list[str]:
    """Apply the pending migrations and return their names, in the order applied.

    ``statement_timeout`` (seconds) bounds each file and the wait for another process that is
    migrating. Five minutes, not the pool's seconds: building an index on a large table is
    slow, and giving up halfway would only start it over.
    """
    source = directory if directory is not None else files("assistant.store") / "migrations"
    applied: list[str] = []
    try:
        conninfo = bounded_conninfo(
            dsn, statement_timeout=statement_timeout, connect_timeout=connect_timeout
        )
        async with await BoundedConnection.connect(conninfo, autocommit=True) as conn:
            conn.answer_limit = answer_limit(statement_timeout)
            # Session lock: released when the connection closes, also after a failure.
            await conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_KEY,))
            await conn.execute(_CREATE_LOG)
            cursor = await conn.execute("SELECT name FROM schema_migrations")
            done = {name for (name,) in await cursor.fetchall()}
            for file in _sql_files(source):
                if file.name not in done:
                    await _apply(conn, file)
                    applied.append(file.name)
    except psycopg.Error as exc:
        raise database_error(exc, "migrate") from None
    return applied


def _sql_files(directory: Traversable) -> list[Traversable]:
    found = (f for f in directory.iterdir() if f.is_file() and f.name.endswith(".sql"))
    return sorted(found, key=lambda f: f.name)


async def _apply(conn: psycopg.AsyncConnection[TupleRow], file: Traversable) -> None:
    try:
        async with conn.transaction():
            await conn.execute(file.read_text(encoding="utf-8"))
            await conn.execute(
                "INSERT INTO schema_migrations (name, applied_at) VALUES (%s, now())",
                (file.name,),
            )
    except psycopg.Error as exc:
        raise database_error(exc, f"migration {file.name}") from None


def main() -> None:
    """Entry point of ``python -m assistant.store.migrate``."""
    applied = asyncio.run(migrate(get_settings().database_url))
    for name in applied:
        print(f"applied {name}")
    if not applied:
        print("database schema is up to date")


if __name__ == "__main__":
    main()
