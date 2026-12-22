"""Races on PostgreSQL, repeated many rounds, every caller on a connection of its own.

The store is what makes "never processed twice, never executed twice" true, so each race
runs ``ROUNDS`` times: a race that is lost one time in fifty is still lost in production.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import sys
from collections import Counter
from collections.abc import AsyncIterator
from datetime import UTC, timedelta, timezone
from typing import Any, Literal

import psycopg
import pytest
import pytest_asyncio

from assistant.domain.models import ApprovalStatus, LedgerState
from assistant.ports import PermanentError
from assistant.store.postgres import PostgresStore, create_pool
from tests.unit.store.builders import BERLIN, NOW, approval, audit_entry
from tests.unit.store.support import fetch

pytestmark = pytest.mark.postgres

ROUNDS = 50
CALLERS = 16
WAITERS = 8


@pytest_asyncio.fixture
async def wide(postgres_store: PostgresStore, migrated_dsn: str) -> AsyncIterator[PostgresStore]:
    """A store whose pool holds a connection for every concurrent caller (tables truncated)."""
    pool = await create_pool(migrated_dsn, min_size=CALLERS, max_size=CALLERS)
    try:
        yield PostgresStore(pool)
    finally:
        await pool.close()


async def wait_until_blocked(dsn: str, blocker_pid: int, count: int) -> None:
    """Return once ``count`` backends wait on a lock held by ``blocker_pid``."""
    async with (
        await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn,
        asyncio.timeout(20),
    ):
        while True:
            cursor = await conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
                (blocker_pid,),
            )
            row = await cursor.fetchone()
            if row is not None and row[0] >= count:
                return
            await asyncio.sleep(0.005)


# --------------------------------------------------------------------------- ledger


async def test_exactly_one_begin_is_new_in_every_round(wide: PostgresStore) -> None:
    for round_ in range(ROUNDS):
        key = f"msg-{round_}:send_template_reply"

        entries = await asyncio.gather(*(wide.ledger_begin(key, "send") for _ in range(CALLERS)))

        states = Counter(entry.state for entry in entries)
        assert states == {LedgerState.NEW: 1, LedgerState.IN_FLIGHT: CALLERS - 1}, round_


async def test_begins_racing_a_completion_never_see_new(wide: PostgresStore) -> None:
    result = {"gmail_id": "18c2f", "thread_id": "18c2e"}
    for round_ in range(ROUNDS):
        key = f"msg-{round_}:send"
        assert (await wide.ledger_begin(key, "send")).state is LedgerState.NEW

        outcomes = await asyncio.gather(
            *(wide.ledger_begin(key, "send") for _ in range(CALLERS // 2)),
            wide.ledger_complete(key, result),
            *(wide.ledger_begin(key, "send") for _ in range(CALLERS // 2 - 1)),
        )

        entries = [o for o in outcomes if o is not None]
        assert all(e.state in (LedgerState.IN_FLIGHT, LedgerState.DONE) for e in entries), round_
        assert all(e.result == result for e in entries if e.state is LedgerState.DONE), round_
        final = await wide.ledger_get(key)
        assert final is not None
        assert (final.state, final.result) == (LedgerState.DONE, result)


@pytest.mark.parametrize("ending", ["commit", "rollback", "crash"])
async def test_waiters_on_an_uncommitted_intent_see_how_it_ends(
    wide: PostgresStore, migrated_dsn: str, ending: Literal["commit", "rollback", "crash"]
) -> None:
    for round_ in range(10):
        key = f"msg-{round_}:create_calendar_event"
        holder = await psycopg.AsyncConnection.connect(migrated_dsn)
        try:
            await holder.execute(
                "INSERT INTO ledger (key, kind) VALUES (%s, 'create_event')", (key,)
            )
            waiters = [
                asyncio.create_task(wide.ledger_begin(key, "create_event")) for _ in range(WAITERS)
            ]
            await wait_until_blocked(migrated_dsn, holder.info.backend_pid, WAITERS)

            if ending == "commit":
                await holder.commit()
            elif ending == "rollback":
                await holder.rollback()
            else:  # the worker holding the intent dies before committing
                await fetch(
                    migrated_dsn, "SELECT pg_terminate_backend(%s)", (holder.info.backend_pid,)
                )
            entries = await asyncio.gather(*waiters)
        finally:
            await holder.close()

        states = Counter(entry.state for entry in entries)
        if ending == "commit":
            assert states == {LedgerState.IN_FLIGHT: WAITERS}, round_
        else:
            assert states == {LedgerState.NEW: 1, LedgerState.IN_FLIGHT: WAITERS - 1}, round_


_CRASH_AFTER_BEGIN = """
import asyncio, os, sys
from assistant.store.postgres import PostgresStore, create_pool

async def main():
    pool = await create_pool(sys.argv[1])
    entry = await PostgresStore(pool).ledger_begin(sys.argv[2], "send")
    print(entry.state.value, flush=True)
    os._exit(9)  # the process dies before ledger_complete, closing nothing

asyncio.run(main())
"""


async def test_a_process_that_dies_after_begin_leaves_the_intent_in_flight(
    wide: PostgresStore, migrated_dsn: str
) -> None:
    key = "msg-1:send_template_reply"

    crashed = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        _CRASH_AFTER_BEGIN,
        migrated_dsn,
        key,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    async with asyncio.timeout(60):
        stdout, stderr = await crashed.communicate()

    assert crashed.returncode == 9, stderr.decode()
    assert stdout.decode().strip() == "new"
    entries = await asyncio.gather(*(wide.ledger_begin(key, "send") for _ in range(CALLERS)))
    assert {entry.state for entry in entries} == {LedgerState.IN_FLIGHT}


async def test_a_cancelled_begin_leaves_no_intent_and_no_open_transaction(
    wide: PostgresStore, migrated_dsn: str
) -> None:
    # An activity timeout cancels the task while its insert waits on another worker.
    key = "msg-1:send"
    async with await psycopg.AsyncConnection.connect(migrated_dsn) as holder:
        await holder.execute("INSERT INTO ledger (key, kind) VALUES (%s, 'send')", (key,))
        cancelled = asyncio.create_task(wide.ledger_begin(key, "send"))
        await wait_until_blocked(migrated_dsn, holder.info.backend_pid, 1)
        cancelled.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cancelled
        await holder.rollback()

    entries = await asyncio.gather(*(wide.ledger_begin(key, "send") for _ in range(CALLERS)))

    states = Counter(entry.state for entry in entries)
    assert states == {LedgerState.NEW: 1, LedgerState.IN_FLIGHT: CALLERS - 1}
    open_transactions = await fetch(
        migrated_dsn,
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE datname = current_database() AND state LIKE 'idle in transaction%%'",
    )
    assert open_transactions == [(0,)]


async def test_concurrent_completions_keep_one_result_for_good(wide: PostgresStore) -> None:
    for round_ in range(ROUNDS):
        key = f"msg-{round_}:send"
        await wide.ledger_begin(key, "send")
        results: list[dict[str, Any]] = [{"gmail_id": f"id-{n}"} for n in range(CALLERS)]

        await asyncio.gather(*(wide.ledger_complete(key, r) for r in results))
        first = await wide.ledger_get(key)
        await wide.ledger_complete(key, {"gmail_id": "late"})  # a different result
        await wide.ledger_complete(key, results[0])  # the same result again

        again = await wide.ledger_get(key)
        assert first is not None
        assert first.result in results, round_
        assert again == first, round_


# --------------------------------------------------------------------------- processed, cursor


async def test_exactly_one_caller_marks_a_message_in_every_round(wide: PostgresStore) -> None:
    for round_ in range(ROUNDS):
        results = await asyncio.gather(
            *(wide.mark_processed(f"msg-{round_}") for _ in range(CALLERS))
        )

        assert results.count(True) == 1, round_


@pytest.mark.parametrize("base", [0, 2**63 - 8, 2**64 - 8, 10**30], ids=str)
async def test_the_cursor_ends_at_the_largest_value_in_every_round(
    wide: PostgresStore, base: int
) -> None:
    rng = random.Random(base)
    largest = 0
    for round_ in range(ROUNDS):
        values = [base + round_ * 100 + v for v in rng.sample(range(1, 100), CALLERS)]
        largest = max(largest, *values)

        await asyncio.gather(*(wide.set_cursor(str(v)) for v in values))

        assert await wide.get_cursor() == str(largest), round_


# --------------------------------------------------------------------------- approvals


async def test_exactly_one_decision_wins_and_only_a_read_tells_the_loser(
    wide: PostgresStore,
) -> None:
    statuses = [ApprovalStatus.APPROVED, ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED]
    for round_ in range(ROUNDS):
        request_id = f"req-{round_}"
        await wide.save_approval(approval(request_id))
        decisions = [(statuses[n % 3], NOW + timedelta(seconds=n + 1)) for n in range(CALLERS)]

        await asyncio.gather(*(wide.set_approval_status(request_id, s, at) for s, at in decisions))
        await wide.save_approval(approval(request_id))  # a retried save after the decision

        stored = await wide.get_approval(request_id)
        assert stored is not None
        winners = [d for d in decisions if d == (stored.status, stored.decided_at)]
        assert len(winners) == 1, round_


async def test_concurrent_saves_of_one_request_with_different_content_store_one(
    wide: PostgresStore,
) -> None:
    for round_ in range(ROUNDS):
        request_id = f"req-{round_}"
        versions = [approval(request_id, summary=f"version {n}") for n in range(CALLERS)]

        await asyncio.gather(*(wide.save_approval(v) for v in versions))

        assert await wide.get_approval(request_id) in versions, round_


async def test_two_new_requests_with_one_token_store_exactly_one(wide: PostgresStore) -> None:
    for round_ in range(ROUNDS):
        token = f"shared-token-{round_}"
        requests = [approval(f"req-{round_}-{n}", token=token) for n in range(CALLERS)]

        outcomes = await asyncio.gather(
            *(wide.save_approval(r) for r in requests), return_exceptions=True
        )

        errors = [o for o in outcomes if isinstance(o, BaseException)]
        assert len(errors) == CALLERS - 1, round_
        assert all(isinstance(e, PermanentError) for e in errors), errors
        assert all(token not in str(e) for e in errors)
        [stored] = [r for r in await wide.list_approvals() if r.token == token]
        assert stored in requests, round_


async def test_a_retried_save_racing_the_thread_update_keeps_the_thread(
    wide: PostgresStore,
) -> None:
    for round_ in range(ROUNDS):
        request_id = f"req-{round_}"
        await wide.save_approval(approval(request_id))

        await asyncio.gather(
            wide.save_approval(approval(request_id, summary="retried")),
            wide.set_approval_thread(request_id, f"thread-{round_}"),
            wide.save_approval(approval(request_id, summary="retried")),
        )

        found = await wide.get_approval_by_thread(f"thread-{round_}")
        assert found is not None, round_
        assert found.request_id == request_id


# --------------------------------------------------------------------------- audit, auto-reply


async def test_concurrent_audit_upserts_of_one_message_keep_the_newest(
    wide: PostgresStore,
) -> None:
    for round_ in range(ROUNDS):
        message_id = f"msg-{round_}"
        versions = [
            audit_entry(message_id, summary=f"v{n}", updated_at=NOW + timedelta(seconds=n))
            for n in range(CALLERS)
        ]
        shuffled = random.Random(round_).sample(versions, CALLERS)

        await asyncio.gather(*(wide.upsert_audit(v) for v in shuffled))

        assert await wide.get_audit(message_id) == versions[-1], round_
    assert len(await wide.list_audit(limit=ROUNDS * 2)) == ROUNDS


async def test_concurrent_auto_replies_in_any_case_and_zone_all_count_at_their_times(
    wide: PostgresStore,
) -> None:
    zones = [UTC, BERLIN, timezone(timedelta(hours=-11)), timezone(timedelta(hours=14))]
    for round_ in range(ROUNDS):
        rng = random.Random(round_)
        address = f"dana{round_}@example.com"
        spellings = [address, address.upper(), address.title()]
        times = [
            (NOW + timedelta(minutes=minute)).astimezone(rng.choice(zones))
            for minute in rng.sample(range(10_000), CALLERS)
        ]

        await asyncio.gather(
            *(
                wide.reserve_auto_reply(
                    f"msg-{round_}-{n}", rng.choice(spellings), at, since=NOW, limit=CALLERS
                )
                for n, at in enumerate(times)
            )
        )

        latest = max(times)
        just_before = latest - timedelta(microseconds=1)
        assert await wide.count_auto_replies(address.upper(), NOW - timedelta(days=1)) == CALLERS
        assert await wide.count_auto_replies(address, just_before) == 1, round_
        assert await wide.count_auto_replies(address, latest) == 0, round_
