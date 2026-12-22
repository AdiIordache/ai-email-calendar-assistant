"""The auto-reply rate limit: the automatic replies counted per address, any letter case."""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta

import pytest

from assistant.ports import PermanentError, Store
from tests.unit.store.builders import BERLIN, NOW

DAY = timedelta(days=1)
INSTANT = timedelta(microseconds=1)


async def _reply(store: Store, key: str, at: datetime, address: str = "dana@example.com") -> None:
    """One automatic reply, far below any limit."""
    assert await store.reserve_auto_reply(key, address, at, since=at, limit=100)


async def test_an_address_never_replied_to_has_no_replies(store: Store) -> None:
    assert await store.count_auto_replies("dana@example.com", NOW - DAY) == 0


async def test_a_reply_counts_until_exactly_its_own_time(store: Store) -> None:
    await _reply(store, "msg-1", NOW)

    assert await store.count_auto_replies("dana@example.com", NOW - INSTANT) == 1
    assert await store.count_auto_replies("dana@example.com", NOW) == 0


async def test_each_reply_counts_at_its_own_time_in_whatever_order_they_come(store: Store) -> None:
    await _reply(store, "msg-1", NOW)
    await _reply(store, "msg-2", NOW - DAY)
    await _reply(store, "msg-3", NOW + DAY)

    since = [NOW - 2 * DAY, NOW - DAY, NOW, NOW + DAY]
    counts = [await store.count_auto_replies("dana@example.com", moment) for moment in since]
    assert counts == [3, 2, 1, 0]


async def test_times_in_other_zones_compare_as_instants(store: Store) -> None:
    # 10:30 in Berlin (UTC+1 in March) is 09:30 UTC: later than NOW (09:00 UTC).
    later_in_berlin = datetime(2026, 3, 2, 10, 30, tzinfo=BERLIN)
    await _reply(store, "msg-1", later_in_berlin)

    assert await store.count_auto_replies("dana@example.com", NOW) == 1
    assert await store.count_auto_replies("dana@example.com", NOW + timedelta(minutes=30)) == 0
    assert await store.count_auto_replies("dana@example.com", later_in_berlin - INSTANT) == 1


async def test_addresses_are_compared_without_regard_to_case(store: Store) -> None:
    await _reply(store, "msg-1", NOW, "Dana@Example.COM")
    await _reply(store, "msg-2", NOW, "dana@example.com")

    assert await store.count_auto_replies("DANA@example.com", NOW - DAY) == 2


async def test_addresses_are_kept_apart(store: Store) -> None:
    await _reply(store, "msg-1", NOW)

    assert await store.count_auto_replies("sam@example.com", NOW - DAY) == 0


async def test_concurrent_replies_all_count(store: Store) -> None:
    times = [NOW + timedelta(minutes=m) for m in random.Random(3).sample(range(20), 20)]

    await asyncio.gather(*(_reply(store, f"msg-{n}", at) for n, at in enumerate(times)))

    assert await store.count_auto_replies("dana@example.com", NOW - INSTANT) == 20
    assert await store.count_auto_replies("dana@example.com", max(times) - INSTANT) == 1


async def test_a_naive_time_is_a_permanent_error(store: Store) -> None:
    naive = datetime(2026, 3, 2, 9, 0)
    with pytest.raises(PermanentError):
        await store.reserve_auto_reply("msg-1", "dana@example.com", naive, since=NOW, limit=1)
    with pytest.raises(PermanentError):
        await store.count_auto_replies("dana@example.com", naive)


# --------------------------------------------------------------------------- the daily limit


async def _reserve(store: Store, key: str, at: datetime = NOW, *, limit: int = 2) -> bool:
    return await store.reserve_auto_reply(key, "dana@example.com", at, since=at - DAY, limit=limit)


async def test_replies_are_counted_per_address_since_a_moment(store: Store) -> None:
    await _reserve(store, "msg-1", NOW - DAY)
    await _reserve(store, "msg-2", NOW - timedelta(hours=1))
    await _reply(store, "msg-3", NOW, "Dana@Example.com")
    await _reply(store, "msg-4", NOW, "sam@example.com")

    assert await store.count_auto_replies("DANA@example.com", NOW - DAY) == 2
    assert await store.count_auto_replies("dana@example.com", NOW - 2 * DAY) == 3


async def test_no_reply_is_reserved_above_the_limit(store: Store) -> None:
    assert await _reserve(store, "msg-1")
    assert await _reserve(store, "msg-2")
    assert not await _reserve(store, "msg-3")
    assert await store.count_auto_replies("dana@example.com", NOW - DAY) == 2

    assert await _reserve(store, "msg-3", NOW + DAY)  # the first two are a day old


async def test_a_repeated_reservation_holds_and_counts_once(store: Store) -> None:
    for _ in range(3):
        assert await _reserve(store, "msg-1", limit=1)

    assert await store.count_auto_replies("dana@example.com", NOW - DAY) == 1


async def test_concurrent_reservations_stop_at_the_limit(store: Store) -> None:
    given = await asyncio.gather(*(_reserve(store, f"msg-{n}", limit=3) for n in range(8)))

    assert given.count(True) == 3
    assert await store.count_auto_replies("dana@example.com", NOW - DAY) == 3
