"""Two workers on one database: separate pools and separate ``Activities``."""

from __future__ import annotations

import pytest

from assistant.store.postgres import Pool, PostgresStore, create_pool
from assistant.workflows.activities import Activities
from assistant.workflows.deps import Deps
from tests.workflow.support import ObservedPostgresStore
from tests.workflow.test_double_booking import book_both, slow_world

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio(loop_scope="session")]


async def test_two_workers_book_one_time_once(pool: Pool, dsn: str) -> None:
    world = slow_world(store=ObservedPostgresStore(pool))
    other = await create_pool(dsn)
    try:
        deps = Deps(
            gmail=world.gmail,
            calendar=world.calendar,
            llm=world.llm,
            store=PostgresStore(other),
            settings=world.settings,
            clock=world.clock,
        )
        bookings = await book_both(world, world.activities, Activities(deps))
    finally:
        await other.close()

    assert sorted(booking.booked for booking in bookings) == [False, True]
    assert len(world.calendar.created) == 1
