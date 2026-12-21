"""Processed messages: the first caller for a message id wins, every later one is told no."""

from __future__ import annotations

import asyncio

from assistant.ports import Store
from tests.unit.store.conftest import CONCURRENCY


async def test_a_message_is_recorded_only_the_first_time(store: Store) -> None:
    assert await store.mark_processed("msg-1") is True
    assert await store.mark_processed("msg-1") is False


async def test_messages_are_recorded_independently(store: Store) -> None:
    assert await store.mark_processed("msg-1") is True
    assert await store.mark_processed("msg-2") is True


async def test_exactly_one_of_many_concurrent_callers_records_the_message(store: Store) -> None:
    results = await asyncio.gather(*(store.mark_processed("msg-1") for _ in range(CONCURRENCY)))

    assert results.count(True) == 1
