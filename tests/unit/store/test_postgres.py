"""PostgreSQL-only behaviour: races forced with a second connection, error mapping."""

from __future__ import annotations

import asyncio

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from assistant.domain.models import LedgerState
from assistant.ports import PermanentError, TransientError
from assistant.store.postgres import PostgresStore, create_pool
from tests.unit.store.builders import approval, audit_entry
from tests.unit.store.support import ScratchSchema, execute, fetch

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
        "block_reasons",
        "retried_steps",
        "overrides",
    }


async def test_an_audit_entry_stored_before_overrides_were_recorded_still_loads(
    postgres_store: PostgresStore, migrated_dsn: str
) -> None:
    await postgres_store.upsert_audit(audit_entry(overrides=["urgent cleared"]))
    await execute(migrated_dsn, "UPDATE audit SET payload = payload - 'overrides'")

    assert await postgres_store.get_audit("msg-1") == audit_entry()


async def test_a_stored_request_that_no_longer_validates_is_a_permanent_error(
    postgres_store: PostgresStore, migrated_dsn: str
) -> None:
    await postgres_store.save_approval(approval(token="secret-token-123"))
    await execute(migrated_dsn, "UPDATE approvals SET payload = payload - 'summary'")

    with pytest.raises(PermanentError, match="summary") as raised:
        await postgres_store.get_approval("req-1")

    assert "secret-token-123" not in str(raised.value)


async def test_waiting_too_long_for_a_pooled_connection_is_transient(migrated_dsn: str) -> None:
    pool: AsyncConnectionPool[psycopg.AsyncConnection[object]] = AsyncConnectionPool(
        migrated_dsn, min_size=1, max_size=1, timeout=0.2, open=False
    )
    await pool.open(wait=True)
    try:
        store = PostgresStore(pool)
        async with pool.connection():  # the only connection is busy
            with pytest.raises(TransientError, match="PoolTimeout"):
                await store.get_cursor()
    finally:
        await pool.close()


async def test_a_server_side_operational_error_is_transient(
    postgres_store: PostgresStore, session_schema: ScratchSchema, migrated_dsn: str
) -> None:
    await postgres_store.set_cursor("100")
    impatient = await create_pool(session_schema.dsn("lock_timeout=50"))
    try:
        async with await psycopg.AsyncConnection.connect(migrated_dsn) as holder:
            await holder.execute("SELECT value FROM kv FOR UPDATE")  # row locked until rollback

            with pytest.raises(TransientError, match="LockNotAvailable"):
                await PostgresStore(impatient).set_cursor("200")
    finally:
        await impatient.close()

    assert await postgres_store.get_cursor() == "100"


@pytest.mark.usefixtures("postgres_store")  # for its truncated tables
async def test_a_connection_the_server_dropped_is_replaced(migrated_dsn: str) -> None:
    pool = await create_pool(migrated_dsn, min_size=1, max_size=1)
    try:
        async with pool.connection() as conn:
            pid = conn.info.backend_pid
        await fetch(migrated_dsn, "SELECT pg_terminate_backend(%s, 5000)", (pid,))

        assert await PostgresStore(pool).get_cursor() is None
    finally:
        await pool.close()


@pytest.mark.usefixtures("postgres_store")  # for its truncated tables
@pytest.mark.parametrize(
    ("query", "value", "index"),
    [
        pytest.param(
            "EXPLAIN SELECT * FROM approvals WHERE status = %s"
            " ORDER BY created_at DESC, request_id DESC",
            "pending",
            "approvals_pending_newest_idx",
            id="pending",
        ),
        pytest.param(
            "EXPLAIN SELECT * FROM approvals WHERE message_id = %s"
            " ORDER BY created_at DESC, request_id DESC",
            "msg-7",
            "approvals_message_idx",
            id="of-one-message",
        ),
    ],
)
async def test_listing_a_few_requests_reads_only_their_index(
    postgres_store: PostgresStore, migrated_dsn: str, query: str, value: str, index: str
) -> None:
    del postgres_store  # it empties the tables
    await execute(
        migrated_dsn,
        "INSERT INTO approvals (request_id, token, message_id, workflow_id, status, payload,"
        " created_at, expires_at)"
        " SELECT 'req-' || n, 'tok-' || n, 'msg-' || n / 2, 'wf',"
        " CASE WHEN n % 100 = 0 THEN 'pending' ELSE 'approved' END, '{}',"
        " now() - n * interval '1 minute', now() FROM generate_series(1, 5000) n;"
        " ANALYZE approvals",
    )

    plan = await fetch(migrated_dsn, query, (value,))

    lines = [line for (line,) in plan]
    assert any(index in line for line in lines), lines
    assert not any("Seq Scan" in line for line in lines), lines
