"""PostgreSQL helpers for the bridge tests: each test gets its own schema, dropped afterwards."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "src"
    / "assistant"
    / "store"
    / "migrations"
    / "0002_llm_bridge.sql"
)


def database_url_or_skip() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set: the bridge tests need a PostgreSQL database")
    return url


@asynccontextmanager
async def schema_dsn(*, migrate: bool = True) -> AsyncIterator[str]:
    """A DSN whose search_path is a fresh schema (with the bridge table when ``migrate``)."""
    url = database_url_or_skip()
    schema = f"llm_bridge_test_{uuid.uuid4().hex[:12]}"
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
        await conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    dsn = make_conninfo(url, options=f"-c search_path={schema}")
    try:
        if migrate:
            async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
                await conn.execute(MIGRATION.read_bytes())
        yield dsn
    finally:
        async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
            await conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
