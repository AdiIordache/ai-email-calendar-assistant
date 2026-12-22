"""Approval requests: lookups, upserts that respect decisions, one decision per request."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from assistant.domain.models import ApprovalStatus
from assistant.ports import PermanentError, Store
from tests.unit.store.builders import NOW, approval
from tests.unit.store.support import CONCURRENCY

DECIDED_AT = NOW + timedelta(hours=2)


async def test_a_saved_request_reads_back_equal(store: Store) -> None:
    request = approval(approval_thread_id="thread-9")

    await store.save_approval(request)

    assert await store.get_approval("req-1") == request


async def test_unknown_requests_are_none(store: Store) -> None:
    assert await store.get_approval("req-1") is None
    assert await store.get_approval_by_thread("thread-9") is None
    assert await store.list_message_approvals("msg-1") == []


async def test_a_request_is_found_by_its_thread_once_the_thread_is_set(store: Store) -> None:
    await store.save_approval(approval())
    assert await store.get_approval_by_thread("thread-9") is None

    await store.set_approval_thread("req-1", "thread-9")

    found = await store.get_approval_by_thread("thread-9")
    assert found == approval(approval_thread_id="thread-9")


async def test_a_thread_lookup_returns_the_most_recent_request(store: Store) -> None:
    await store.save_approval(approval("req-old", approval_thread_id="thread-9"))
    await store.save_approval(
        approval("req-new", approval_thread_id="thread-9", created_at=NOW + timedelta(hours=1))
    )
    await store.save_approval(
        approval("req-other", approval_thread_id="thread-7", created_at=NOW + timedelta(hours=2))
    )

    found = await store.get_approval_by_thread("thread-9")

    assert found is not None
    assert found.request_id == "req-new"


async def test_a_thread_lookup_breaks_time_ties_by_request_id(store: Store) -> None:
    await store.save_approval(approval("req-b", approval_thread_id="thread-9"))
    await store.save_approval(approval("req-a", approval_thread_id="thread-9"))

    found = await store.get_approval_by_thread("thread-9")

    assert found is not None
    assert found.request_id == "req-b"


async def test_saving_again_updates_a_pending_request(store: Store) -> None:
    await store.save_approval(approval())
    changed = approval(summary="New slot: Wednesday 11:00.", draft_body="Wednesday 11:00?")

    await store.save_approval(changed)

    assert await store.get_approval("req-1") == changed


async def test_saving_again_never_changes_a_decided_request(store: Store) -> None:
    await store.save_approval(approval())
    await store.set_approval_status("req-1", ApprovalStatus.APPROVED, DECIDED_AT)

    await store.save_approval(approval(summary="A retried save from before the decision"))

    assert await store.get_approval("req-1") == approval(
        status=ApprovalStatus.APPROVED, decided_at=DECIDED_AT
    )


async def test_saving_without_a_thread_keeps_the_known_thread(store: Store) -> None:
    await store.save_approval(approval())
    await store.set_approval_thread("req-1", "thread-9")

    await store.save_approval(approval(summary="Retried save", approval_thread_id=None))

    found = await store.get_approval_by_thread("thread-9")
    assert found == approval(summary="Retried save", approval_thread_id="thread-9")


async def test_saving_with_a_new_thread_replaces_the_old_one(store: Store) -> None:
    await store.save_approval(approval(approval_thread_id="thread-9"))

    await store.save_approval(approval(approval_thread_id="thread-10"))

    assert await store.get_approval_by_thread("thread-9") is None
    assert await store.get_approval_by_thread("thread-10") is not None


async def test_a_token_used_by_another_request_is_refused_without_quoting_it(
    store: Store,
) -> None:
    await store.save_approval(approval("req-1", token="secret-token-123"))

    with pytest.raises(PermanentError) as raised:
        await store.save_approval(approval("req-2", token="secret-token-123"))

    assert "secret-token-123" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ or raised.value.__context__ is None
    assert await store.get_approval("req-2") is None


async def test_a_decision_moves_the_request_out_of_pending(store: Store) -> None:
    await store.save_approval(approval())

    await store.set_approval_status("req-1", ApprovalStatus.REJECTED, DECIDED_AT)

    assert await store.get_approval("req-1") == approval(
        status=ApprovalStatus.REJECTED, decided_at=DECIDED_AT
    )


async def test_a_second_decision_is_ignored(store: Store) -> None:
    await store.save_approval(approval())
    await store.set_approval_status("req-1", ApprovalStatus.APPROVED, DECIDED_AT)

    await store.set_approval_status("req-1", ApprovalStatus.EXPIRED, DECIDED_AT + timedelta(days=1))

    assert await store.get_approval("req-1") == approval(
        status=ApprovalStatus.APPROVED, decided_at=DECIDED_AT
    )


async def test_pending_is_not_a_decision(store: Store) -> None:
    await store.save_approval(approval())

    with pytest.raises(PermanentError):
        await store.set_approval_status("req-1", ApprovalStatus.PENDING, None)


async def test_deciding_or_threading_an_unknown_request_is_a_permanent_error(
    store: Store,
) -> None:
    with pytest.raises(PermanentError):
        await store.set_approval_status("req-404", ApprovalStatus.APPROVED, DECIDED_AT)
    with pytest.raises(PermanentError):
        await store.set_approval_thread("req-404", "thread-9")


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"created_at": datetime(2026, 3, 2, 9, 0)}, id="created_at"),
        pytest.param({"expires_at": datetime(2026, 3, 5, 9, 0)}, id="expires_at"),
        pytest.param({"decided_at": datetime(2026, 3, 2, 11, 0)}, id="decided_at"),
    ],
)
async def test_a_naive_time_is_a_permanent_error(
    store: Store, changes: dict[str, datetime]
) -> None:
    with pytest.raises(PermanentError):
        await store.save_approval(approval(**changes))


async def test_a_naive_decision_time_is_a_permanent_error(store: Store) -> None:
    await store.save_approval(approval())

    with pytest.raises(PermanentError):
        await store.set_approval_status(
            "req-1", ApprovalStatus.APPROVED, datetime(2026, 3, 2, 11, 0)
        )


async def test_text_postgres_cannot_store_is_a_permanent_error(store: Store) -> None:
    with pytest.raises(PermanentError):
        await store.save_approval(approval(draft_body="nul\x00byte"))


async def test_listing_is_newest_first_with_an_optional_status_filter(store: Store) -> None:
    for hours, request_id in enumerate(["req-a", "req-b", "req-c", "req-d"]):
        await store.save_approval(approval(request_id, created_at=NOW + timedelta(hours=hours)))
    await store.set_approval_status("req-b", ApprovalStatus.APPROVED, DECIDED_AT)
    await store.set_approval_status("req-d", ApprovalStatus.APPROVED, DECIDED_AT)

    everything = await store.list_approvals()
    approved = await store.list_approvals(ApprovalStatus.APPROVED)
    expired = await store.list_approvals(ApprovalStatus.EXPIRED)

    assert [r.request_id for r in everything] == ["req-d", "req-c", "req-b", "req-a"]
    assert [r.request_id for r in approved] == ["req-d", "req-b"]
    assert expired == []


async def test_the_requests_of_one_message_are_listed_newest_first(store: Store) -> None:
    for hours, (request_id, message_id) in enumerate(
        [("req-a", "msg-1"), ("req-b", "msg-2"), ("req-d", "msg-1"), ("req-c", "msg-1")]
    ):
        # The last two were made at the same time.
        created_at = NOW + timedelta(hours=min(hours, 2))
        await store.save_approval(
            approval(request_id, message_id=message_id, created_at=created_at)
        )
    await store.set_approval_status("req-a", ApprovalStatus.EXPIRED, DECIDED_AT)

    found = await store.list_message_approvals("msg-1")

    assert [r.request_id for r in found] == ["req-d", "req-c", "req-a"]
    assert await store.list_message_approvals("MSG-1") == []


async def test_reads_return_copies_not_shared_objects(store: Store) -> None:
    request = approval()
    await store.save_approval(request)
    request.actions.clear()
    first = await store.get_approval("req-1")
    assert first is not None
    first.actions.clear()

    assert await store.get_approval("req-1") == approval()


async def test_concurrent_decisions_keep_exactly_one(store: Store) -> None:
    await store.save_approval(approval())
    decisions = [
        (status, DECIDED_AT + timedelta(minutes=n))
        for n, status in enumerate(
            [ApprovalStatus.APPROVED, ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED] * 3
        )
    ]

    await asyncio.gather(
        *(store.set_approval_status("req-1", status, at) for status, at in decisions)
    )

    stored = await store.get_approval("req-1")
    assert stored is not None
    assert (stored.status, stored.decided_at) in decisions


async def test_a_save_racing_a_decision_never_reverts_it(store: Store) -> None:
    await store.save_approval(approval())

    await asyncio.gather(
        store.save_approval(approval(summary="retried save")),
        store.set_approval_status("req-1", ApprovalStatus.APPROVED, DECIDED_AT),
        store.save_approval(approval(summary="retried save")),
    )

    stored = await store.get_approval("req-1")
    assert stored is not None
    assert stored.status is ApprovalStatus.APPROVED
    assert stored.decided_at == DECIDED_AT


async def test_concurrent_saves_of_a_new_request_store_it_once(store: Store) -> None:
    # Many rounds: two inserts of one new request collide only when they start together.
    request_ids = [f"req-{n:02}" for n in range(20)]
    for request_id in request_ids:
        await asyncio.gather(
            *(store.save_approval(approval(request_id)) for _ in range(CONCURRENCY))
        )

    stored = await store.list_approvals()

    assert sorted(r.request_id for r in stored) == request_ids
    assert all(r == approval(r.request_id) for r in stored)


async def test_a_limit_keeps_the_newest_requests_after_the_status_filter(store: Store) -> None:
    for hours, request_id in enumerate(["req-a", "req-b", "req-c", "req-d"]):
        await store.save_approval(approval(request_id, created_at=NOW + timedelta(hours=hours)))
    await store.set_approval_status("req-d", ApprovalStatus.APPROVED, DECIDED_AT)

    newest = await store.list_approvals(limit=2)
    pending = await store.list_approvals(ApprovalStatus.PENDING, limit=2)

    assert [r.request_id for r in newest] == ["req-d", "req-c"]
    assert [r.request_id for r in pending] == ["req-c", "req-b"]
    assert await store.list_approvals(limit=0) == []
    assert len(await store.list_approvals(limit=2**63 - 1)) == 4
    assert len(await store.list_approvals(limit=None)) == 4


@pytest.mark.parametrize("limit", [-1, 2**63])
async def test_a_limit_postgres_cannot_take_is_a_permanent_error(store: Store, limit: int) -> None:
    with pytest.raises(PermanentError, match="list_approvals"):
        await store.list_approvals(limit=limit)
