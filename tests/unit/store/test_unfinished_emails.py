"""Emails that have a run but no audit entry yet: what the assistant is working on."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from assistant.domain import action_names, ids
from assistant.ports import PermanentError, Store
from assistant.store.memory import MemoryStore
from tests.unit.store.builders import audit_entry

DAY = timedelta(days=1)


async def _routed(store: Store, message_id: str, result: dict[str, Any] | None = None) -> None:
    key = ids.ledger_key(message_id, action_names.ROUTE)
    await store.ledger_begin(key, "route")
    await store.ledger_complete(key, {"kind": "started"} if result is None else result)


async def _unfinished(store: Store, limit: int = 10) -> list[datetime]:
    return await store.unfinished_since(datetime.now(UTC) - DAY, limit)


async def test_an_email_is_unfinished_until_it_has_an_audit_entry(store: Store) -> None:
    before = datetime.now(UTC) - timedelta(minutes=1)  # two clocks: the database's and ours
    await _routed(store, "msg-1")
    await _routed(store, "msg:2")

    found = await _unfinished(store)
    assert len(found) == 2
    assert found == sorted(found)
    assert all(before < at < before + timedelta(minutes=2) for at in found)
    assert all(at.utcoffset() == timedelta(0) for at in found)

    await store.upsert_audit(audit_entry("msg:2"))
    assert await _unfinished(store) == found[:1]


async def test_only_messages_that_started_a_run_count(store: Store) -> None:
    await _routed(store, "own-mail", {"kind": "ignored", "reason": "own_mail"})
    await _routed(store, "not-routable", {"failed": True})
    await store.ledger_begin(ids.ledger_key("under-way", action_names.ROUTE), "route")
    await store.ledger_begin("msg-1:archive", "archive")
    await store.ledger_complete("msg-1:archive", {"kind": "started"})

    assert await _unfinished(store) == []


async def test_only_so_far_back_and_only_so_many(store: Store) -> None:
    for number in range(3):
        await _routed(store, f"msg-{number}")
    everything = await _unfinished(store)

    assert await _unfinished(store, limit=2) == everything[:2]  # the oldest
    assert await store.unfinished_since(datetime.now(UTC) + DAY, 10) == []


async def test_a_naive_time_and_a_negative_limit_are_refused(store: Store) -> None:
    with pytest.raises(PermanentError):
        await store.unfinished_since(datetime(2026, 3, 2), 10)
    with pytest.raises(PermanentError):
        await store.unfinished_since(datetime.now(UTC), -1)


async def test_the_store_in_memory_takes_the_time_from_its_clock() -> None:
    now = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
    store = MemoryStore(clock=lambda: now)
    await _routed(store, "msg-1")

    assert await store.unfinished_since(now - DAY, 10) == [now]
