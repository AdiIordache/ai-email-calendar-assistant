"""Fixtures for the store tests.

The ``store`` fixture runs each behavioural test against both ``MemoryStore`` and
``PostgresStore``, so the fake cannot drift from the real store.

PostgreSQL tests read ``TEST_DATABASE_URL`` and are skipped when it is unset. The session
works in its own randomly named schema, dropped at the end; tables are truncated before
each test. Migration tests get an empty schema each.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg
import pytest
import pytest_asyncio
from psycopg import sql
from psycopg.conninfo import make_conninfo

from assistant.ports import Store
from assistant.store.memory import MemoryStore
from assistant.store.migrate import migrate
from assistant.store.postgres import PostgresStore, create_pool

# Concurrent callers in the race tests, and connections in the test pool, so each caller
# really runs on a connection of its own.
CONCURRENCY = 8

TABLES = ("kv", "processed_messages", "ledger", "approvals", "audit", "auto_replies")


@dataclass(frozen=True)
class ScratchSchema:
    """A throwaway schema in the test database."""

    url: str
    name: str

    def dsn(self, *settings: str) -> str:
        """A DSN whose search_path is this schema, plus extra ``name=value`` settings."""
        options = " ".join(f"-c {s}" for s in (f"search_path={self.name}", *settings))
        return make_conninfo(self.url, options=options)


def database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set: start a PostgreSQL and export it to run this")
    return url


@contextmanager
def scratch_schema() -> Iterator[ScratchSchema]:
    url = database_url()
    name = f"store_test_{secrets.token_hex(6)}"
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
    try:
        yield ScratchSchema(url=url, name=name)
    finally:
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


@pytest.fixture
def fresh_schema() -> Iterator[ScratchSchema]:
    """An empty schema of its own for one test."""
    with scratch_schema() as schema:
        yield schema


@pytest.fixture(scope="session")
def session_schema() -> Iterator[ScratchSchema]:
    with scratch_schema() as schema:
        yield schema


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def migrated_dsn(session_schema: ScratchSchema) -> str:
    dsn = session_schema.dsn()
    await migrate(dsn)
    return dsn


@pytest_asyncio.fixture
async def postgres_store(migrated_dsn: str) -> AsyncIterator[PostgresStore]:
    pool = await create_pool(migrated_dsn, min_size=CONCURRENCY, max_size=CONCURRENCY)
    try:
        async with pool.connection() as conn:
            tables = sql.SQL(", ").join(sql.Identifier(t) for t in TABLES)
            await conn.execute(sql.SQL("TRUNCATE {}").format(tables))
        yield PostgresStore(pool)
    finally:
        await pool.close()


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.postgres)])
def store(request: pytest.FixtureRequest) -> Store:
    """Each implementation in turn: the behaviour under test must hold for both."""
    if request.param == "memory":
        return MemoryStore()
    postgres: Store = request.getfixturevalue("postgres_store")
    return postgres
