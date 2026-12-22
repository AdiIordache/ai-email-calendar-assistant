"""The workflow test server and a pool on a migrated schema of its own."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio

from assistant.store.migrate import migrate
from assistant.store.postgres import Pool, create_pool
from tests.unit.store.support import ScratchSchema, scratch_schema
from tests.workflow.conftest import temporal

__all__ = ["temporal"]


@pytest.fixture(scope="session")
def workflow_schema() -> Iterator[ScratchSchema]:
    with scratch_schema() as schema:
        yield schema


@pytest_asyncio.fixture(loop_scope="session")
async def dsn(workflow_schema: ScratchSchema) -> str:
    dsn = workflow_schema.dsn()
    await migrate(dsn)
    return dsn


@pytest_asyncio.fixture(loop_scope="session")
async def pool(dsn: str) -> AsyncIterator[Pool]:
    pool = await create_pool(dsn)
    async with pool.connection() as conn:
        await conn.execute(
            "TRUNCATE circuit_breakers, approvals, ledger, audit, auto_reply_log, "
            "notice_log, slot_holds"
        )
    try:
        yield pool
    finally:
        await pool.close()
