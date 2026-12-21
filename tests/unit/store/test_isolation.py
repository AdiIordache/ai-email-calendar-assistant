"""Every pooled connection runs READ COMMITTED, whatever the server's default is.

Under REPEATABLE READ the losers of a race get a serialization failure instead of the plain
answer ("already there", "already decided"), so ``create_pool`` pins the isolation level.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta

import psycopg
import pytest
import pytest_asyncio
from psycopg import sql
from psycopg.conninfo import make_conninfo

from assistant.domain.models import ApprovalStatus
from assistant.store.postgres import PostgresStore, create_pool
from tests.unit.store.builders import NOW, approval
from tests.unit.store.support import CONCURRENCY, ScratchSchema

pytestmark = pytest.mark.postgres


@pytest.fixture
def repeatable_read_dsn(session_schema: ScratchSchema, migrated_dsn: str) -> Iterator[str]:
    """The test schema through a throwaway role whose server default is REPEATABLE READ."""
    role = sql.Identifier(f"store_test_{secrets.token_hex(6)}")
    password = secrets.token_hex(8)
    schema = sql.Identifier(session_schema.name)
    with psycopg.connect(session_schema.url, autocommit=True) as admin:
        for statement in (
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(role, sql.Literal(password)),
            sql.SQL("ALTER ROLE {} SET default_transaction_isolation = 'repeatable read'").format(
                role
            ),
            sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, role),
            sql.SQL("GRANT ALL ON ALL TABLES IN SCHEMA {} TO {}").format(schema, role),
        ):
            admin.execute(statement)
    try:
        yield make_conninfo(migrated_dsn, user=role.as_string().strip('"'), password=password)
    finally:
        with psycopg.connect(session_schema.url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP OWNED BY {}").format(role))
            admin.execute(sql.SQL("DROP ROLE {}").format(role))


@pytest_asyncio.fixture
async def pinned(
    postgres_store: PostgresStore, repeatable_read_dsn: str
) -> AsyncIterator[PostgresStore]:
    """A store connected as that role (``postgres_store`` truncates the tables)."""
    pool = await create_pool(repeatable_read_dsn, min_size=CONCURRENCY, max_size=CONCURRENCY)
    try:
        yield PostgresStore(pool)
    finally:
        await pool.close()


async def test_the_role_really_defaults_to_repeatable_read(repeatable_read_dsn: str) -> None:
    async with await psycopg.AsyncConnection.connect(repeatable_read_dsn) as conn:
        cursor = await conn.execute("SHOW transaction_isolation")
        assert await cursor.fetchone() == ("repeatable read",)


async def test_losers_of_a_race_get_an_answer_not_an_error(pinned: PostgresStore) -> None:
    for round_ in range(20):
        marks = await asyncio.gather(
            *(pinned.mark_processed(f"msg-{round_}") for _ in range(CONCURRENCY))
        )
        assert marks.count(True) == 1

        first = round_ * CONCURRENCY + 1
        values = range(first, first + CONCURRENCY)
        await asyncio.gather(*(pinned.set_cursor(str(value)) for value in values))
        assert await pinned.get_cursor() == str(values[-1])

        request_id = f"req-{round_}"
        await pinned.save_approval(approval(request_id))
        await asyncio.gather(
            *(
                pinned.set_approval_status(
                    request_id, ApprovalStatus.APPROVED, NOW + timedelta(seconds=n)
                )
                for n in range(CONCURRENCY)
            )
        )
        stored = await pinned.get_approval(request_id)
        assert stored is not None
        assert stored.status is ApprovalStatus.APPROVED
