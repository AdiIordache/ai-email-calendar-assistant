"""QA review of slice 9: two approvals for the same time."""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

from assistant.domain.models import ApprovalStatus, BusyEvent
from assistant.pipeline import Drafted
from assistant.workflows.activities import Activities, Booking
from tests.unit.pipeline.support import (
    make_classification,
    make_draft,
    make_meeting,
    make_signals,
    proposed,
    usage,
)

from .support import ObservedCalendar, World


class SlowCalendar(ObservedCalendar):
    """Answers over a network: other work runs between the list and the insert."""

    async def list_events(self, start: datetime, end: datetime) -> list[BusyEvent]:
        found = await super().list_events(start, end)
        await asyncio.sleep(0.01)
        return found


async def _book_both(world: World, first: Activities, second: Activities) -> list[Booking]:
    """Two senders asked for the same time, and the manager approved both at once."""
    run = world.env.run
    classification = make_classification(
        primary_label="MEETING_REQUEST",
        meeting=make_meeting(proposed("2027-01-13T10:00", "Wednesday 13 January at 10:00")),
    )
    for name in ("one", "two"):
        email = world.deliver(message_id=name, thread_id=name)
        decided = await run(first.decide, email, make_signals(), classification)
        drafted = Drafted(draft=make_draft(), usage=usage("draft"))
        request = await run(first.prepare_approval, email, decided, drafted, name)
        await run(first.send_approval_request, request, email, decided)
        await run(first.record_decision, name, ApprovalStatus.APPROVED, world.clock())
    return list(await asyncio.gather(run(first.book_event, "one"), run(second.book_event, "two")))


def _world() -> World:
    world = World()
    calendar = SlowCalendar()
    object.__setattr__(world.deps, "calendar", calendar)
    world.calendar = calendar
    return world


async def test_two_approvals_for_one_time_book_it_once() -> None:
    world = _world()

    bookings = await _book_both(world, world.activities, world.activities)

    assert sorted(booking.booked for booking in bookings) == [False, True]
    assert len(world.calendar.created) == 1


@pytest.mark.xfail(
    strict=True,
    reason="open decision: nothing locks the calendar between two worker processes; "
    "needs a lock in the store (for example a PostgreSQL advisory lock)",
)
async def test_two_workers_book_one_time_once() -> None:
    world = _world()

    await _book_both(world, world.activities, Activities(world.deps))

    assert len(world.calendar.created) == 1
