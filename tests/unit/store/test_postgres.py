"""PostgreSQL-only behaviour: races forced with a second connection, error mapping."""

from __future__ import annotations

import asyncio

import psycopg
import pytest

from assistant.domain.models import LedgerState
from assistant.ports import PermanentError
from assistant.store.postgres import PostgresStore
from tests.unit.store.builders import approval, audit_entry
from tests.unit.store.support import execute, fetch

pytestmark = pytest.mark.postgres


async def wait_until_blocked_by(dsn: str, blocker_pid: int) -> None:
    """Return once some backend waits on a lock held by ``blocker_pid``."""
    async with (
        await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn,
        asyncio.timeout(10),
    ):
        while True:
            cursor = await conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
                (blocker_pid,),
            )
            row = await cursor.fetchone()
            if row is not None and row[0] > 0:
                return


@pytest.mark.parametrize(
    ("holder_commits", "expected"),
    [
        pytest.param(True, LedgerState.IN_FLIGHT, id="holder-commits"),
        pytest.param(False, LedgerState.NEW, id="holder-rolls-back"),
    ],
)
async def test_a_begin_waiting_on_an_uncommitted_intent_sees_how_it_ends(
    postgres_store: PostgresStore,
    migrated_dsn: str,
    holder_commits: bool,
    expected: LedgerState,
) -> None:
    # Another worker has inserted the intent but not committed yet. A single-statement
    # insert-or-select would miss its row (the statement's snapshot predates the commit).
    async with await psycopg.AsyncConnection.connect(migrated_dsn) as holder:
        await holder.execute("INSERT INTO ledger (key, kind) VALUES ('msg-1:send', 'send')")
        begin = asyncio.create_task(postgres_store.ledger_begin("msg-1:send", "send"))
        await wait_until_blocked_by(migrated_dsn, holder.info.backend_pid)

        if holder_commits:
            await holder.commit()
        else:
            await holder.rollback()
        entry = await begin

    assert entry.state is expected


async def test_approval_columns_are_not_repeated_in_the_payload(
    postgres_store: PostgresStore, migrated_dsn: str
) -> None:
    await postgres_store.save_approval(approval(approval_thread_id="thread-9"))

    [(payload,)] = await fetch(migrated_dsn, "SELECT payload FROM approvals")

    assert set(payload) == {"summary", "actions", "draft_subject", "draft_body", "event"}


async def test_audit_columns_are_not_repeated_in_the_payload(
    postgres_store: PostgresStore, migrated_dsn: str
) -> None:
    await postgres_store.upsert_audit(audit_entry())

    [(payload,)] = await fetch(migrated_dsn, "SELECT payload FROM audit")

    assert set(payload) == {
        "thread_id",
        "workflow_id",
        "from_address",
        "subject",
        "labels",
        "urgent",
        "actions",
        "model_usage",
        "summary",
        "error",
    }


async def test_a_stored_request_that_no_longer_validates_is_a_permanent_error(
    postgres_store: PostgresStore, migrated_dsn: str
) -> None:
    await postgres_store.save_approval(approval(token="secret-token-123"))
    await execute(migrated_dsn, "UPDATE approvals SET payload = payload - 'summary'")

    with pytest.raises(PermanentError, match="summary") as raised:
        await postgres_store.get_approval("req-1")

    assert "secret-token-123" not in str(raised.value)
