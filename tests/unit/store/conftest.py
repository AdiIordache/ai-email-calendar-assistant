"""Fixtures for the store tests.

PostgreSQL tests read ``TEST_DATABASE_URL`` and are skipped when it is unset. Every schema
they use is created with a random name and dropped afterwards.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo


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
