"""QA review of slice 9: two meeting requests for the same time."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from assistant.domain.models import ApprovalStatus, BusyEvent, SlotStatus
from assistant.pipeline import Decided, Drafted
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

MEETING = make_classification(
    primary_label="MEETING_REQUEST",
    meeting=make_meeting(proposed("2027-01-13T10:00", "Wednesday 13 January at 10:00")),
)


class SlowCalendar(ObservedCalendar):
    """Answers over a network: other work runs between the list and the insert."""

    async def list_events(self, start: datetime, end: datetime) -> list[BusyEvent]:
        found = await super().list_events(start, end)
        await asyncio.sleep(0.01)
        return found


async def book_both(world: World, first: Activities, second: Activities) -> list[Booking]:
    """Two senders asked for the same time, and the manager approved both at once."""
    run = world.env.run
    for name in ("one", "two"):
        email = world.deliver(message_id=name, thread_id=name)
        # Decided apart, so that neither knows of the other: a hold that ran out does the same.
        decided = await run(World().activities.decide, email, make_signals(), MEETING)
        drafted = Drafted(draft=make_draft(), usage=usage("draft"))
        request = await run(first.prepare_approval, email, decided, drafted, name)
        await run(first.send_approval_request, request, email, decided)
        await run(first.record_decision, name, ApprovalStatus.APPROVED, world.clock())
    return list(await asyncio.gather(run(first.book_event, "one"), run(second.book_event, "two")))


def slow_world(**kwargs: Any) -> World:
    world = World(**kwargs)
    calendar = SlowCalendar()
    object.__setattr__(world.deps, "calendar", calendar)
    world.calendar = calendar
    return world


async def test_two_approvals_for_one_time_book_it_once() -> None:
    world = slow_world()

    bookings = await book_both(world, world.activities, world.activities)

    assert sorted(booking.booked for booking in bookings) == [False, True]
    assert len(world.calendar.created) == 1


async def test_two_workers_book_one_time_once() -> None:
    world = slow_world()

    await book_both(world, world.activities, Activities(world.deps))

    assert len(world.calendar.created) == 1


# --------------------------------------------------------------------------- pending requests


async def _decide(world: World, name: str) -> Decided:
    email = world.deliver(message_id=name, thread_id=name)
    return await world.env.run(world.activities.decide, email, make_signals(), MEETING)


async def _ask(world: World, name: str, decided: Decided) -> None:
    run, activities, email = world.env.run, world.activities, await world.gmail.get_message(name)
    drafted = Drafted(draft=make_draft(), usage=usage("draft"))
    request = await run(activities.prepare_approval, email, decided, drafted, name)
    await run(activities.send_approval_request, request, email, decided)


def _status(decided: Decided) -> SlotStatus:
    assert decided.proposal is not None
    return decided.proposal.status


FREE, COUNTER = SlotStatus.PROPOSED_FREE, SlotStatus.COUNTER_PROPOSAL


async def test_a_time_that_waits_for_approval_is_not_proposed_again() -> None:
    world = World()
    first = await _decide(world, "one")
    await _ask(world, "one", first)

    second = await _decide(world, "two")

    assert (_status(first), _status(second)) == (FREE, COUNTER)
    assert second.proposal is not None
    assert "another meeting that waits for your approval holds a requested time" in (
        second.proposal.notes
    )
    again = await world.env.run(
        world.activities.decide, await world.gmail.get_message("one"), make_signals(), MEETING
    )
    assert _status(again) is FREE  # its own request does not block it


async def test_two_requests_decided_together_get_different_proposals() -> None:
    world = slow_world()

    decided = await asyncio.gather(_decide(world, "one"), _decide(world, "two"))

    assert sorted(_status(d) for d in decided) == sorted([FREE, COUNTER])


@pytest.mark.parametrize("status", [ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED])
async def test_a_request_that_is_over_holds_nothing(status: ApprovalStatus) -> None:
    world = World()
    await _ask(world, "one", await _decide(world, "one"))
    await world.store.set_approval_status("one", status, world.clock())

    assert _status(await _decide(world, "two")) is FREE


async def test_a_pending_request_past_its_expiry_holds_nothing() -> None:
    world = World(approval_expiry_hours=1)
    await _ask(world, "one", await _decide(world, "one"))
    world.clock.advance(hours=1)  # type: ignore[attr-defined]

    assert _status(await _decide(world, "two")) is FREE


async def test_a_run_that_never_asked_releases_its_time() -> None:
    world = World()
    await _decide(world, "one")
    world.clock.advance(minutes=16)  # type: ignore[attr-defined]

    assert _status(await _decide(world, "two")) is FREE


async def test_the_held_time_can_be_booked_by_the_request_that_holds_it() -> None:
    world = World()
    await _ask(world, "one", await _decide(world, "one"))
    await world.env.run(
        world.activities.record_decision, "one", ApprovalStatus.APPROVED, world.clock()
    )

    assert (await world.env.run(world.activities.book_event, "one")).booked
