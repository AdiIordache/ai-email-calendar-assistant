"""Times held for a meeting between its decision and its approval request."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from assistant.domain.models import TimeSlot
from assistant.ports import PermanentError, Store
from tests.unit.store.builders import BERLIN, NOW, approval

TEN = datetime(2026, 3, 3, 10, 0, tzinfo=BERLIN)
SLOT = TimeSlot(start=TEN, end=TEN + timedelta(minutes=30))
LATER = TimeSlot(start=TEN + timedelta(hours=2), end=TEN + timedelta(hours=3))
UNTIL = NOW + timedelta(minutes=15)


async def test_a_held_slot_is_listed_until_its_time_is_over(store: Store) -> None:
    await store.hold_slot("msg-1", SLOT, UNTIL)

    assert await store.held_slots(NOW) == {"msg-1": SLOT}
    assert await store.held_slots(UNTIL) == {}


async def test_a_message_holds_one_slot_the_latest(store: Store) -> None:
    await store.hold_slot("msg-1", SLOT, UNTIL)
    await store.hold_slot("msg-1", LATER, UNTIL + timedelta(minutes=5))
    await store.hold_slot("msg-2", SLOT, UNTIL)

    assert await store.held_slots(NOW) == {"msg-1": LATER, "msg-2": SLOT}
    assert await store.held_slots(UNTIL) == {"msg-1": LATER}


async def test_a_hold_ends_when_the_message_has_an_approval_request(store: Store) -> None:
    await store.hold_slot("msg-1", SLOT, UNTIL)
    await store.save_approval(approval(message_id="msg-1"))

    assert await store.held_slots(NOW) == {}


async def test_naive_times_are_refused(store: Store) -> None:
    naive = TimeSlot(start=TEN.replace(tzinfo=None), end=TEN)
    with pytest.raises(PermanentError):
        await store.hold_slot("msg-1", naive, UNTIL)
    with pytest.raises(PermanentError):
        await store.held_slots(NOW.replace(tzinfo=None))
