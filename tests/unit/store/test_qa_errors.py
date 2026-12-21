"""QA: driver errors are classified for retrying, and no message carries a secret.

Transient: connection loss, timeouts, serialization failures, deadlocks. Permanent:
constraint violations and bad input. Messages never hold a token, mail text or the
DSN's password.
"""

from __future__ import annotations

import asyncio
import logging
import socket

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from assistant.ports import PermanentError, TransientError
from assistant.store.postgres import Pool, PostgresStore, create_pool, database_error
from tests.unit.store.builders import approval, audit_entry
from tests.unit.store.support import ScratchSchema, execute, fetch

pytestmark = pytest.mark.postgres

PASSWORD = "Pw-Never-Print-7f3a"


async def wait_until_blocked(dsn: str, blocker_pid: int) -> int:
    """The pid of the first backend that waits on ``blocker_pid``."""
    async with (
        await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn,
        asyncio.timeout(10),
    ):
        while True:
            cursor = await conn.execute(
                "SELECT pid FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
                (blocker_pid,),
            )
            row = await cursor.fetchone()
            if row is not None:
                pid: int = row[0]
                return pid
            await asyncio.sleep(0.005)


@pytest.mark.usefixtures("postgres_store")  # for its truncated tables
async def test_qa_a_statement_timeout_is_transient(
    session_schema: ScratchSchema, migrated_dsn: str
) -> None:
    await execute(migrated_dsn, "INSERT INTO kv VALUES ('gmail_history_cursor', '100')")
    pool = await create_pool(session_schema.dsn("statement_timeout=100"))
    try:
        async with await psycopg.AsyncConnection.connect(migrated_dsn) as holder:
            await holder.execute("SELECT value FROM kv FOR UPDATE")

            with pytest.raises(TransientError, match="QueryCanceled"):
                await PostgresStore(pool).set_cursor("200")
    finally:
        await pool.close()


@pytest.mark.usefixtures("postgres_store")
async def test_qa_a_serialization_failure_is_transient(
    session_schema: ScratchSchema, migrated_dsn: str
) -> None:
    # A pool that does not pin READ COMMITTED (create_pool does), on a REPEATABLE READ
    # default: the row changes under the statement while it waits for the lock.
    await execute(migrated_dsn, "INSERT INTO kv VALUES ('gmail_history_cursor', '100')")
    pool: Pool = AsyncConnectionPool(
        session_schema.dsn("default_transaction_isolation=repeatable\\ read"), open=False
    )
    await pool.open(wait=True)
    try:
        async with await psycopg.AsyncConnection.connect(migrated_dsn) as holder:
            await holder.execute("UPDATE kv SET value = '150'")
            update = asyncio.create_task(PostgresStore(pool).set_cursor("200"))
            await wait_until_blocked(migrated_dsn, holder.info.backend_pid)
            await holder.commit()

            with pytest.raises(TransientError, match="SerializationFailure"):
                await update
    finally:
        await pool.close()


@pytest.mark.usefixtures("postgres_store")
async def test_qa_a_real_deadlock_is_classified_transient(migrated_dsn: str) -> None:
    await execute(migrated_dsn, "INSERT INTO kv VALUES ('a', '1'), ('b', '1')")
    first = await psycopg.AsyncConnection.connect(migrated_dsn)
    second = await psycopg.AsyncConnection.connect(migrated_dsn)
    try:
        await first.execute("UPDATE kv SET value = '2' WHERE key = 'a'")
        await second.execute("UPDATE kv SET value = '2' WHERE key = 'b'")
        crossing = asyncio.create_task(first.execute("UPDATE kv SET value = '3' WHERE key = 'b'"))
        await wait_until_blocked(migrated_dsn, second.info.backend_pid)
        outcomes = await asyncio.gather(
            crossing,
            second.execute("UPDATE kv SET value = '3' WHERE key = 'a'"),
            return_exceptions=True,
        )
    finally:
        await first.close()
        await second.close()

    [deadlock] = [o for o in outcomes if isinstance(o, psycopg.Error)]
    assert isinstance(deadlock, psycopg.errors.DeadlockDetected)
    assert isinstance(database_error(deadlock, "op"), TransientError)


@pytest.mark.usefixtures("postgres_store")
async def test_qa_a_connection_killed_mid_query_is_transient_and_the_pool_recovers(
    migrated_dsn: str,
) -> None:
    await execute(migrated_dsn, "INSERT INTO kv VALUES ('gmail_history_cursor', '100')")
    pool = await create_pool(migrated_dsn, min_size=1, max_size=1)
    store = PostgresStore(pool)
    try:
        async with await psycopg.AsyncConnection.connect(migrated_dsn) as holder:
            await holder.execute("SELECT value FROM kv FOR UPDATE")
            update = asyncio.create_task(store.set_cursor("200"))
            victim = await wait_until_blocked(migrated_dsn, holder.info.backend_pid)
            await fetch(migrated_dsn, "SELECT pg_terminate_backend(%s)", (victim,))

            with pytest.raises(TransientError):
                await update

        await store.set_cursor("300")
        assert await store.get_cursor() == "300"
    finally:
        await pool.close()


async def test_qa_a_unique_violation_is_permanent_and_quotes_no_token(
    postgres_store: PostgresStore,
) -> None:
    # The update path: an existing pending request saved again with another's token.
    await postgres_store.save_approval(approval("req-1", token="tok-req-1-secret"))
    await postgres_store.save_approval(approval("req-2", token="tok-req-2-secret"))

    with pytest.raises(PermanentError) as raised:
        await postgres_store.save_approval(approval("req-2", token="tok-req-1-secret"))

    assert "tok-req-1-secret" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__
    stored = await postgres_store.get_approval("req-2")
    assert stored is not None
    assert stored.token == "tok-req-2-secret"


async def test_qa_refused_text_never_quotes_the_mail(postgres_store: PostgresStore) -> None:
    body = "Dear Dana, the wire code is 4411-SECRET\x00 please confirm"

    with pytest.raises(PermanentError) as audit_error:
        await postgres_store.upsert_audit(audit_entry(summary=body))
    with pytest.raises(PermanentError) as approval_error:
        await postgres_store.save_approval(approval(draft_body=body))
    await postgres_store.ledger_begin("k", "send")
    with pytest.raises(PermanentError) as ledger_error:
        await postgres_store.ledger_complete("k", {"body": body, "n": float("nan")})

    for raised in (audit_error, approval_error, ledger_error):
        assert "4411-SECRET" not in str(raised.value)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


async def test_qa_a_wrong_password_is_never_printed(
    migrated_dsn: str, caplog: pytest.LogCaptureFixture
) -> None:
    info = psycopg.conninfo.conninfo_to_dict(migrated_dsn)
    wrong = psycopg.conninfo.make_conninfo(migrated_dsn, password=PASSWORD)
    unreachable = psycopg.conninfo.make_conninfo(
        "", host="127.0.0.1", port=str(_free_port()), user=str(info["user"]), password=PASSWORD
    )
    caplog.set_level(logging.DEBUG)

    for dsn in (wrong, unreachable):
        with pytest.raises(TransientError) as raised:
            await create_pool(dsn, timeout=0.5)
        assert PASSWORD not in str(raised.value)

    assert PASSWORD not in caplog.text
