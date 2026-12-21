"""The auto-reply rate limit: the latest automatic reply per address, any letter case."""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta

import pytest

from assistant.ports import PermanentError, Store
from tests.unit.store.builders import BERLIN, NOW


async def test_an_address_never_replied_to_has_no_time(store: Store) -> None:
    assert await store.last_auto_reply_at("dana@example.com") is None


async def test_the_recorded_time_reads_back(store: Store) -> None:
    await store.record_auto_reply("dana@example.com", NOW)

    assert await store.last_auto_reply_at("dana@example.com") == NOW


async def test_a_later_reply_replaces_the_time(store: Store) -> None:
    await store.record_auto_reply("dana@example.com", NOW)

    await store.record_auto_reply("dana@example.com", NOW + timedelta(days=1))

    assert await store.last_auto_reply_at("dana@example.com") == NOW + timedelta(days=1)


async def test_an_earlier_time_never_replaces_a_later_one(store: Store) -> None:
    await store.record_auto_reply("dana@example.com", NOW)

    await store.record_auto_reply("dana@example.com", NOW - timedelta(days=1))

    assert await store.last_auto_reply_at("dana@example.com") == NOW


async def test_times_in_other_zones_compare_as_instants(store: Store) -> None:
    # 10:30 in Berlin (UTC+1 in March) is 09:30 UTC: later than NOW (09:00 UTC).
    later_in_berlin = datetime(2026, 3, 2, 10, 30, tzinfo=BERLIN)
    await store.record_auto_reply("dana@example.com", NOW)

    await store.record_auto_reply("dana@example.com", later_in_berlin)

    assert await store.last_auto_reply_at("dana@example.com") == later_in_berlin


async def test_addresses_are_compared_without_regard_to_case(store: Store) -> None:
    await store.record_auto_reply("Dana@Example.COM", NOW)
    await store.record_auto_reply("dana@example.com", NOW - timedelta(days=1))

    assert await store.last_auto_reply_at("DANA@example.com") == NOW


async def test_addresses_are_kept_apart(store: Store) -> None:
    await store.record_auto_reply("dana@example.com", NOW)

    assert await store.last_auto_reply_at("sam@example.com") is None


async def test_concurrent_records_keep_the_latest_time(store: Store) -> None:
    times = [NOW + timedelta(minutes=m) for m in random.Random(3).sample(range(20), 20)]

    await asyncio.gather(*(store.record_auto_reply("dana@example.com", at) for at in times))

    assert await store.last_auto_reply_at("dana@example.com") == max(times)


async def test_a_naive_time_is_a_permanent_error(store: Store) -> None:
    with pytest.raises(PermanentError):
        await store.record_auto_reply("dana@example.com", datetime(2026, 3, 2, 9, 0))
