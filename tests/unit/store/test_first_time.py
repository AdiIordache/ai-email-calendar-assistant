"""Named times of which the first one stays, such as the assistant's first start."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone

import pytest

from assistant.ports import PermanentError, Store

AT = datetime(2027, 1, 11, 8, 30, 15, 123456, tzinfo=UTC)


async def test_the_first_time_is_stored_and_handed_back(store: Store) -> None:
    assert await store.first_time("first_start", AT) == AT


async def test_a_later_or_earlier_call_does_not_change_it(store: Store) -> None:
    await store.first_time("first_start", AT)

    assert await store.first_time("first_start", AT + timedelta(days=9)) == AT
    assert await store.first_time("first_start", AT - timedelta(days=9)) == AT


async def test_each_name_has_a_time_of_its_own(store: Store) -> None:
    await store.first_time("one", AT)

    assert await store.first_time("two", AT + timedelta(hours=1)) == AT + timedelta(hours=1)


async def test_the_time_comes_back_in_utc(store: Store) -> None:
    berlin = AT.astimezone(timezone(timedelta(hours=1)))

    stored = await store.first_time("first_start", berlin)

    assert stored == AT
    assert stored.utcoffset() == timedelta(0)
    assert await store.first_time("first_start", AT) == AT


async def test_a_time_does_not_disturb_the_cursor(store: Store) -> None:
    await store.set_cursor("100")
    await store.first_time("gmail_history_cursor", AT)

    assert await store.get_cursor() == "100"
    assert await store.first_time("gmail_history_cursor", AT + timedelta(days=1)) == AT


async def test_concurrent_calls_agree_on_one_time(store: Store) -> None:
    moments = [AT + timedelta(seconds=n) for n in range(20)]

    seen = await asyncio.gather(*(store.first_time("first_start", m) for m in moments))

    assert len(set(seen)) == 1


async def test_a_naive_time_is_refused(store: Store) -> None:
    with pytest.raises(PermanentError):
        await store.first_time("first_start", datetime(2027, 1, 11))
