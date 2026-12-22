"""A Temporal test server and a migrated, emptied PostgreSQL schema for the whole stack."""

from __future__ import annotations

from collections.abc import AsyncIterator
from functools import partial

import pytest
import pytest_asyncio
from temporalio.worker import Worker

from assistant.store.postgres import Pool, create_pool
from tests.integration.workflow.conftest import dsn, workflow_schema
from tests.workflow.poller.conftest import _no_open_runs, temporal

__all__ = ["_no_open_runs", "dsn", "temporal", "workflow_schema"]


@pytest_asyncio.fixture(loop_scope="session")
async def pool(dsn: str) -> AsyncIterator[Pool]:
    pool = await create_pool(dsn)
    async with pool.connection() as conn:
        await conn.execute(
            "TRUNCATE kv, processed_messages, circuit_breakers, approvals, ledger, audit, "
            "auto_reply_log, notice_log, slot_holds, llm_bridge_requests"
        )
    try:
        yield pool
    finally:
        await pool.close()


@pytest.fixture(autouse=True)
def _no_workflow_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every step replays the history. It also leaves nothing bound to a killed worker, for
    which the test server would wait."""
    monkeypatch.setattr("assistant.worker.process.Worker", partial(Worker, max_cached_workflows=0))
