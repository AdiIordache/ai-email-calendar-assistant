"""Helpers for the PostgreSQL side of the store tests.

They read ``TEST_DATABASE_URL`` and skip the calling test when it is unset. Every schema
is created with a random name and dropped afterwards.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

# Concurrent callers in the race tests, and connections in the test pool, so each caller
# really runs on a connection of its own.
CONCURRENCY = 8

TABLES = (
    "kv",
    "processed_messages",
    "ledger",
    "approvals",
    "audit",
    "auto_replies",
    "auto_reply_log",
    "notice_log",
    "slot_holds",
)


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


async def fetch(dsn: str, query: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """Run one query on a connection of its own and return every row."""
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        cursor = await conn.execute(query, params)
        return await cursor.fetchall()


async def execute(dsn: str, query: str) -> None:
    """Run statements (no parameters) on a connection of its own, committed."""
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        await conn.execute(query)
