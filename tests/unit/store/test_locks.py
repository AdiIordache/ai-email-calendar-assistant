"""The named lock: one holder at a time, a bounded wait, and nothing left behind by a crash."""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time

import pytest

from assistant.ports import PermanentError, Store, TransientError
from assistant.store.postgres import PostgresStore, create_pool

NAME = "calendar:primary"


async def _overlap(first: Store, second: Store, *, other: str = NAME) -> int:
    """The most holders seen inside at one moment."""
    inside = most = 0

    async def hold(store: Store, name: str) -> None:
        nonlocal inside, most
        async with store.lock(name):
            inside += 1
            most = max(most, inside)
            await asyncio.sleep(0.02)
            inside -= 1

    await asyncio.gather(*(hold(s, n) for s, n in [(first, NAME), (second, other)] * 4))
    return most


async def test_one_caller_holds_the_lock_at_a_time(store: Store) -> None:
    assert await _overlap(store, store) == 1


async def test_locks_with_other_names_do_not_wait_for_each_other(store: Store) -> None:
    assert await _overlap(store, store, other="calendar:other") == 2


async def test_a_wait_that_takes_too_long_is_transient(store: Store) -> None:
    async with store.lock(NAME):
        started = time.monotonic()
        with pytest.raises(TransientError, match="busy"):
            async with store.lock(NAME, wait_seconds=0.3):
                pass
        assert 0.25 < time.monotonic() - started < 2
    async with store.lock(NAME, wait_seconds=0.3):  # and free again
        pass


async def test_the_lock_is_released_after_an_error_and_passes_it_on(store: Store) -> None:
    with pytest.raises(ZeroDivisionError):
        async with store.lock(NAME):
            raise ZeroDivisionError
    async with store.lock(NAME, wait_seconds=0.3):
        pass


async def test_the_lock_is_released_when_its_holder_is_cancelled(store: Store) -> None:
    held = asyncio.Event()

    async def hold() -> None:
        async with store.lock(NAME):
            held.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(hold())
    async with asyncio.timeout(10):
        await held.wait()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    async with store.lock(NAME, wait_seconds=1):
        pass


async def test_a_name_the_database_cannot_take_is_refused(store: Store) -> None:
    with pytest.raises(PermanentError):
        async with store.lock("calendar\x00"):
            pass


@pytest.mark.postgres
async def test_stores_on_separate_pools_share_the_lock(
    postgres_store: PostgresStore, migrated_dsn: str
) -> None:
    pool = await create_pool(migrated_dsn)
    try:
        assert await _overlap(postgres_store, PostgresStore(pool)) == 1
    finally:
        await pool.close()


@pytest.mark.postgres
async def test_waiting_callers_leave_connections_for_the_holder(migrated_dsn: str) -> None:
    """The holder's own statements need a connection: waiters must not take them all."""
    pool = await create_pool(migrated_dsn, max_size=2, timeout=1)
    store = PostgresStore(pool)

    async def book() -> None:
        async with store.lock(NAME):
            await store.ledger_get("some-key")

    try:
        await asyncio.gather(*(book() for _ in range(10)))
    finally:
        await pool.close()


_HOLD = """
import asyncio, sys
from assistant.store.postgres import PostgresStore, create_pool

async def main():
    store = PostgresStore(await create_pool(sys.argv[1]))
    async with store.lock(sys.argv[2]):
        print("held", flush=True)
        await asyncio.sleep(60)

asyncio.run(main())
"""


@pytest.mark.postgres
async def test_another_process_holds_the_lock_until_it_is_killed(
    postgres_store: PostgresStore, migrated_dsn: str
) -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _HOLD, migrated_dsn, NAME, stdout=asyncio.subprocess.PIPE
    )
    try:
        assert process.stdout is not None
        async with asyncio.timeout(30):
            assert await process.stdout.readline() == b"held\n"
        with pytest.raises(TransientError):
            async with postgres_store.lock(NAME, wait_seconds=0.5):
                pass
    finally:
        process.kill()
        await process.wait()
    async with postgres_store.lock(NAME, wait_seconds=5):
        pass
