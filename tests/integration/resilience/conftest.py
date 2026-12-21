"""A migrated schema of its own on ``TEST_DATABASE_URL``, emptied before each test."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator

import psycopg
import pytest
import pytest_asyncio

from assistant.store.migrate import migrate
from tests.unit.store.support import ScratchSchema, scratch_schema


@pytest.fixture(scope="session")
def integration_schema() -> Iterator[ScratchSchema]:
    with scratch_schema() as schema:
        yield schema


@pytest_asyncio.fixture
async def dsn(integration_schema: ScratchSchema) -> AsyncIterator[str]:
    dsn = integration_schema.dsn()
    await migrate(dsn)
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        await conn.execute("TRUNCATE circuit_breakers")
    yield dsn
