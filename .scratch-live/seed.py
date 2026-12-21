"""Seed a throwaway PostgreSQL through PostgresStore for the live dashboard check."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta

from assistant.domain.models import ActionRecord, ActionStatus, ActionType, ApprovalMode, ApprovalStatus, Outcome
from assistant.store.postgres import PostgresStore, create_pool
from tests.unit.dashboard.builders import approval, audit_entry, usage

BASE = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)

ENTRIES = [
    audit_entry("18c2f0a1b2c3d401", subject="Q2 planning: can we meet Tuesday?", received_at=BASE, updated_at=BASE + timedelta(minutes=1)),
    audit_entry(
        "18c2f0a1b2c3d402",
        subject="URGENT: production invoice run failed",
        from_address="ops@internal.example",
        labels=["TASK", "URGENT"],
        urgent=True,
        outcome=Outcome.COMPLETED,
        actions=[
            ActionRecord(type=ActionType.APPLY_LABELS, mode=ApprovalMode.AUTO, status=ActionStatus.DONE),
            ActionRecord(type=ActionType.STAR, mode=ApprovalMode.AUTO, status=ActionStatus.DONE),
            ActionRecord(type=ActionType.NOTIFY_MANAGER, mode=ApprovalMode.AUTO, status=ActionStatus.DONE),
        ],
        received_at=BASE + timedelta(minutes=2),
        updated_at=BASE + timedelta(minutes=3),
    ),
    audit_entry(
        "18c2f0a1b2c3d403",
        subject="Rechnung Nr. 2026-117",
        labels=["INFO_ONLY", "Finance"],
        outcome=Outcome.COMPLETED,
        model_usage=[usage(provider="openai", model="gpt-small", input_tokens=700, output_tokens=90)],
        received_at=BASE + timedelta(minutes=4),
        updated_at=BASE + timedelta(minutes=5),
    ),
    audit_entry(
        "18c2f0a1b2c3d404",
        subject='<script>alert(1)</script>"><img src=x onerror=alert(1)> invoice\u202egpj.exe',
        from_address='"Evil" <x@evil.example><script>alert(2)</script>',
        summary='<a href="javascript:alert(3)">click</a>',
        error="model timed out\u202e <b>after</b> 8 attempts",
        workflow_id='email-"><script>alert(4)</script>/../x',
        labels=["SPAM"],
        outcome=Outcome.FAILED,
        received_at=BASE + timedelta(minutes=6),
        updated_at=BASE + timedelta(minutes=7),
    ),
    audit_entry("odd%2Fid with space/and?query#frag", subject="An id with reserved characters", outcome=Outcome.NEEDS_REVIEW, labels=["TASK", "NeedsReview"], received_at=BASE + timedelta(minutes=8), updated_at=BASE + timedelta(minutes=9)),
    audit_entry("line\nbreak-id", subject="An id with a line break", labels=[], outcome=Outcome.FAILED, model_usage=[], received_at=BASE + timedelta(minutes=10), updated_at=BASE + timedelta(minutes=11)),
]

APPROVALS = [
    approval("req-pending", message_id="18c2f0a1b2c3d401", workflow_id="email-18c2f0a1b2c3d401", token="tok-live-pending-7a7a7a", created_at=BASE + timedelta(minutes=1), expires_at=BASE + timedelta(hours=72)),
    approval("req-approved", message_id="18c2f0a1b2c3d402", workflow_id="email-18c2f0a1b2c3d402", token="tok-live-approved-8b8b8b", status=ApprovalStatus.APPROVED, created_at=BASE + timedelta(minutes=3), expires_at=BASE + timedelta(hours=72), decided_at=BASE + timedelta(minutes=30)),
    approval("req-expired", message_id="gone-from-audit", workflow_id="email-gone", token="tok-live-expired-9c9c9c", status=ApprovalStatus.EXPIRED, created_at=BASE - timedelta(days=4), expires_at=BASE - timedelta(days=1), decided_at=BASE - timedelta(days=1)),
]


async def main() -> None:
    pool = await create_pool(os.environ["DATABASE_URL"])
    try:
        store = PostgresStore(pool)
        for entry in ENTRIES:
            await store.upsert_audit(entry)
        for request in APPROVALS:
            await store.save_approval(request)
        print(f"seeded {len(await store.list_audit())} audit entries, {len(await store.list_approvals())} approvals")
    finally:
        await pool.close()


asyncio.run(main())
