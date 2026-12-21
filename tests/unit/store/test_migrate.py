"""The migration runner: order, idempotency, failure handling, concurrent starts."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import psycopg
import pytest

from assistant.ports import PermanentError
from assistant.store.migrate import migrate
from tests.unit.store.conftest import ScratchSchema

pytestmark = pytest.mark.postgres

SETS = Path(__file__).parent / "migration_sets"
ORDERED = SETS / "ordered"
BROKEN = SETS / "broken"
ORDERED_NAMES = ["0001_create.sql", "0002_add_name.sql", "0010_seed.sql"]
APPLICATION_TABLES = {"kv", "processed_messages", "ledger", "approvals", "audit", "auto_replies"}


async def fetch(dsn: str, query: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        cursor = await conn.execute(query, params)
        return await cursor.fetchall()


async def execute(dsn: str, query: str) -> None:
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        await conn.execute(query)


async def recorded_names(dsn: str) -> list[str]:
    rows = await fetch(dsn, "SELECT name FROM schema_migrations ORDER BY name")
    return [name for (name,) in rows]


async def test_applies_only_sql_files_in_name_order_and_returns_their_names(
    fresh_schema: ScratchSchema,
) -> None:
    dsn = fresh_schema.dsn()

    applied = await migrate(dsn, directory=ORDERED)

    assert applied == ORDERED_NAMES
    assert await fetch(dsn, "SELECT id, name FROM widgets") == [(1, "first")]


async def test_records_each_applied_file_with_an_aware_time(fresh_schema: ScratchSchema) -> None:
    dsn = fresh_schema.dsn()

    await migrate(dsn, directory=ORDERED)

    rows = await fetch(dsn, "SELECT name, applied_at FROM schema_migrations ORDER BY name")
    assert [name for name, _ in rows] == ORDERED_NAMES
    assert all(applied_at.tzinfo is not None for _, applied_at in rows)


async def test_a_second_run_applies_nothing(fresh_schema: ScratchSchema) -> None:
    dsn = fresh_schema.dsn()
    await migrate(dsn, directory=ORDERED)

    assert await migrate(dsn, directory=ORDERED) == []
    assert await fetch(dsn, "SELECT id, name FROM widgets") == [(1, "first")]


async def test_files_already_recorded_are_skipped(fresh_schema: ScratchSchema) -> None:
    dsn = fresh_schema.dsn()
    # A database where an earlier release applied 0001: running it again would fail.
    await execute(
        dsn,
        "CREATE TABLE schema_migrations (name text PRIMARY KEY, applied_at timestamptz NOT NULL);"
        "CREATE TABLE widgets (id integer PRIMARY KEY);"
        "INSERT INTO schema_migrations VALUES ('0001_create.sql', now());",
    )

    assert await migrate(dsn, directory=ORDERED) == ["0002_add_name.sql", "0010_seed.sql"]
    assert await recorded_names(dsn) == ORDERED_NAMES


async def test_a_failing_file_is_rolled_back_whole_and_not_recorded(
    fresh_schema: ScratchSchema,
) -> None:
    dsn = fresh_schema.dsn()

    with pytest.raises(PermanentError, match=re.escape("0002_fails_halfway.sql")):
        await migrate(dsn, directory=BROKEN)

    assert await recorded_names(dsn) == ["0001_create.sql"]
    assert await fetch(dsn, "SELECT to_regclass('half_done')") == [(None,)]


async def test_concurrent_runs_apply_each_file_exactly_once(fresh_schema: ScratchSchema) -> None:
    dsn = fresh_schema.dsn()

    results = await asyncio.gather(*(migrate(dsn, directory=ORDERED) for _ in range(4)))

    assert sorted(name for applied in results for name in applied) == ORDERED_NAMES
    assert await recorded_names(dsn) == ORDERED_NAMES
    assert await fetch(dsn, "SELECT id, name FROM widgets") == [(1, "first")]


async def test_default_directory_creates_the_application_tables(
    fresh_schema: ScratchSchema,
) -> None:
    dsn = fresh_schema.dsn()

    applied = await migrate(dsn)

    assert applied[0] == "0001_init.sql"
    assert applied == sorted(applied)
    rows = await fetch(
        dsn,
        "SELECT table_name FROM information_schema.tables WHERE table_schema = %s",
        (fresh_schema.name,),
    )
    assert {name for (name,) in rows} >= APPLICATION_TABLES
    assert await migrate(dsn) == []


def test_running_the_module_migrates_the_database_from_settings(
    fresh_schema: ScratchSchema,
) -> None:
    env = {**os.environ, "DATABASE_URL": fresh_schema.dsn()}

    result = subprocess.run(
        [sys.executable, "-m", "assistant.store.migrate"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "0001_init.sql" in result.stdout
