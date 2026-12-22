"""The limit on urgent notifications to the manager: per sender, in any 24 hours."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from assistant.ports import PermanentError, Store
from tests.unit.store.builders import NOW

DAY = timedelta(days=1)


async def _reserve(
    store: Store, key: str, at: datetime = NOW, *, sender: str = "ops@example.com", limit: int = 2
) -> bool:
    return await store.reserve_notice(key, sender, at, since=at - DAY, limit=limit)


async def test_no_notice_is_reserved_above_the_limit(store: Store) -> None:
    assert await _reserve(store, "msg-1")
    assert await _reserve(store, "msg-2", sender="Ops@Example.com")
    assert not await _reserve(store, "msg-3")
    assert await _reserve(store, "msg-4", sender="other@example.com")
    assert await _reserve(store, "msg-3", NOW + DAY)  # the first two are a day old


async def test_a_repeated_reservation_holds_and_counts_once(store: Store) -> None:
    for _ in range(3):
        assert await _reserve(store, "msg-1", limit=1)
    assert not await _reserve(store, "msg-2", limit=1)


async def test_notices_and_automatic_replies_are_counted_apart(store: Store) -> None:
    assert await _reserve(store, "msg-1", limit=1)
    assert await store.count_auto_replies("ops@example.com", NOW - DAY) == 0
    assert await store.reserve_auto_reply("msg-1", "ops@example.com", NOW, since=NOW - DAY, limit=1)
    assert not await _reserve(store, "msg-2", limit=1)


async def test_concurrent_reservations_stop_at_the_limit(store: Store) -> None:
    given = await asyncio.gather(*(_reserve(store, f"msg-{n}", limit=3) for n in range(8)))
    assert given.count(True) == 3


@pytest.mark.parametrize("sender", ["", "a" * 1001 + "@example.com"])
async def test_an_address_the_store_cannot_hold_is_refused(store: Store, sender: str) -> None:
    with pytest.raises(PermanentError):
        await _reserve(store, "msg-1", sender=sender)
