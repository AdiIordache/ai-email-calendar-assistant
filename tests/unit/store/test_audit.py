"""Audit entries: one per message, replaced on upsert, listed newest first."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from assistant.domain.models import ActionStatus, Outcome
from assistant.ports import PermanentError, Store
from tests.unit.store.builders import NOW, audit_entry


async def test_a_saved_entry_reads_back_equal(store: Store) -> None:
    entry = audit_entry(error="calendar unavailable", urgent=True)

    await store.upsert_audit(entry)

    assert await store.get_audit("msg-1") == entry


async def test_an_unknown_message_has_no_entry(store: Store) -> None:
    assert await store.get_audit("msg-1") is None


async def test_an_upsert_replaces_the_entry_for_the_message(store: Store) -> None:
    await store.upsert_audit(audit_entry())
    finished = audit_entry(
        outcome=Outcome.COMPLETED,
        actions=[
            record.model_copy(update={"status": ActionStatus.APPROVED})
            for record in audit_entry().actions
        ],
        received_at=NOW - timedelta(minutes=6),
        updated_at=NOW + timedelta(hours=3),
    )

    await store.upsert_audit(finished)

    assert await store.get_audit("msg-1") == finished
    assert await store.list_audit() == [finished]


async def test_listing_is_newest_first_by_update_time(store: Store) -> None:
    # Received order and update order differ: the list follows the update.
    await store.upsert_audit(audit_entry("msg-a", received_at=NOW, updated_at=NOW))
    await store.upsert_audit(
        audit_entry(
            "msg-b", received_at=NOW - timedelta(hours=1), updated_at=NOW + timedelta(hours=2)
        )
    )
    await store.upsert_audit(audit_entry("msg-c", updated_at=NOW + timedelta(hours=1)))

    listed = await store.list_audit()

    assert [entry.message_id for entry in listed] == ["msg-b", "msg-c", "msg-a"]


async def test_equal_update_times_are_ordered_by_message_id(store: Store) -> None:
    for message_id in ["msg-b", "msg-c", "msg-a"]:
        await store.upsert_audit(audit_entry(message_id))

    listed = await store.list_audit()

    assert [entry.message_id for entry in listed] == ["msg-c", "msg-b", "msg-a"]


async def test_limit_and_offset_page_through_the_list(store: Store) -> None:
    for minute in range(5):
        await store.upsert_audit(
            audit_entry(f"msg-{minute}", updated_at=NOW + timedelta(minutes=minute))
        )

    first = await store.list_audit(limit=2)
    second = await store.list_audit(limit=2, offset=2)
    last = await store.list_audit(limit=2, offset=4)
    beyond = await store.list_audit(limit=2, offset=5)
    none = await store.list_audit(limit=0)

    assert [e.message_id for e in first] == ["msg-4", "msg-3"]
    assert [e.message_id for e in second] == ["msg-2", "msg-1"]
    assert [e.message_id for e in last] == ["msg-0"]
    assert beyond == []
    assert none == []


async def test_the_default_page_holds_one_hundred_entries(store: Store) -> None:
    for n in range(101):
        await store.upsert_audit(audit_entry(f"msg-{n:03}", updated_at=NOW + timedelta(seconds=n)))

    listed = await store.list_audit()

    assert len(listed) == 100
    assert listed[-1].message_id == "msg-001"


@pytest.mark.parametrize(("limit", "offset"), [(-1, 0), (10, -1)])
async def test_a_negative_limit_or_offset_is_a_permanent_error(
    store: Store, limit: int, offset: int
) -> None:
    with pytest.raises(PermanentError):
        await store.list_audit(limit=limit, offset=offset)


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"received_at": datetime(2026, 3, 2, 8, 55)}, id="received_at"),
        pytest.param({"updated_at": datetime(2026, 3, 2, 9, 0)}, id="updated_at"),
    ],
)
async def test_a_naive_time_is_a_permanent_error(
    store: Store, changes: dict[str, datetime]
) -> None:
    with pytest.raises(PermanentError):
        await store.upsert_audit(audit_entry(**changes))


async def test_text_postgres_cannot_store_is_a_permanent_error(store: Store) -> None:
    with pytest.raises(PermanentError):
        await store.upsert_audit(audit_entry(subject="nul\x00byte"))


async def test_reads_return_copies_not_shared_objects(store: Store) -> None:
    entry = audit_entry()
    await store.upsert_audit(entry)
    entry.labels.append("changed by caller")
    first = await store.get_audit("msg-1")
    assert first is not None
    first.labels.append("changed by reader")

    assert await store.get_audit("msg-1") == audit_entry()
