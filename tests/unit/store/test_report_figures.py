"""The figures of ``make report`` from both stores, against numbers worked out by hand."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg import sql

from assistant.domain import action_names, ids
from assistant.domain.models import ApprovalStatus, Outcome
from assistant.monitoring.service_levels import Percentiles, service_levels
from assistant.ports import Store
from assistant.report.__main__ import main, read_records
from assistant.store.postgres import PostgresStore
from tests.unit.monitoring.builders import approval, audit_entry, usage
from tests.unit.store.support import TABLES

HOUR = timedelta(hours=1)
AUTOMATIC: Mapping[str, Any] = {"actions": [], "outcome": Outcome.COMPLETED, "model_usage": []}


def _seconds(count: float) -> timedelta:
    return timedelta(seconds=count)


async def _fill(store: Store, now: datetime) -> None:
    """Nine emails of the last day, two older ones of the week and one from before it."""

    async def automatic(name: str, received: datetime, took: float, **changes: Any) -> None:
        times = {"received_at": received, "updated_at": received + _seconds(took)}
        await store.upsert_audit(audit_entry(name, **{**AUTOMATIC, **times, **changes}))

    async def gated(
        name: str, received: datetime, asked: float, status: ApprovalStatus, waited: float = 0
    ) -> None:
        pending = status is ApprovalStatus.PENDING
        outcome = Outcome.AWAITING_APPROVAL if pending else Outcome.COMPLETED
        await store.upsert_audit(
            audit_entry(name, received_at=received, updated_at=now, outcome=outcome, model_usage=[])
        )
        request = approval(
            f"r-{name}",
            message_id=name,
            created_at=received + _seconds(asked),
            approval_thread_id=f"t-{name}",
        )
        await store.save_approval(request)
        if not pending:
            decided = request.created_at + _seconds(waited)
            await store.set_approval_status(request.request_id, status, decided)

    ends = [Outcome.FAILED, Outcome.NEEDS_REVIEW] + [Outcome.COMPLETED] * 3
    for number, (took, outcome) in enumerate(zip((10, 20, 30, 40, 50), ends, strict=True), 1):
        calls = [usage(latency_ms=1000 * number)]
        await automatic(f"a{number}", now - number * HOUR, took, outcome=outcome, model_usage=calls)
    await automatic("first-of-the-day", now - 24 * HOUR, 600)
    await gated("approved", now - 5 * HOUR, 100, ApprovalStatus.APPROVED, 3600)
    await gated("rejected", now - 6 * HOUR, 200, ApprovalStatus.REJECTED, 7200)
    await gated("waiting", now - 7 * HOUR, 60, ApprovalStatus.PENDING)
    await automatic("before-the-day", now - 24 * HOUR - _seconds(1), 1)
    await gated("expired", now - 100 * HOUR, 300, ApprovalStatus.EXPIRED, 72 * 3600)
    await automatic("before-the-week", now - 168 * HOUR - _seconds(1), 5)


async def test_the_figures_are_those_worked_out_by_hand(store: Store) -> None:
    now = datetime.now(UTC)  # a routed message is stamped with the clock of the store
    await _fill(store, now)
    for message_id in ("under-way", "a1"):  # a1 has its audit entry, so it is not under way
        key = ids.ledger_key(message_id, action_names.ROUTE)
        await store.ledger_begin(key, action_names.ROUTE)
        await store.ledger_complete(key, {"kind": "started"})

    levels = service_levels(await read_records(store, now), now=now)

    day, week = levels.windows
    # 10 20 30 40 50 60 100 200 600: the 5th of 9 and the 9th (0.95 * 9 = 8.55, rounded up)
    assert day.handling_time == Percentiles(samples=9, p50=50, p95=600)
    # and with 1 and 300: the 6th of 11 and the 11th
    assert week.handling_time == Percentiles(samples=11, p50=50, p95=600)
    assert (day.emails, day.failed, day.needs_review, day.expired) == (9, 1, 1, 0)
    assert (week.emails, week.failed, week.needs_review, week.expired) == (11, 1, 1, 1)
    assert day.error_rate == 1 / 9
    assert week.needs_review_rate == 1 / 11
    assert day.approval_wait == week.approval_wait == Percentiles(samples=2, p50=3600, p95=None)
    [model] = day.models
    assert (model.calls, model.input_tokens, model.output_tokens) == (5, 4500, 600)
    assert model.latency == Percentiles(samples=5, p50=3, p95=5)
    assert levels.in_progress == 1
    assert (levels.pending, levels.oldest_pending_seconds) == (1, 7 * 3600 - 60)
    assert day.complete
    assert week.complete


async def test_more_emails_than_are_read_are_said_to_be_incomplete(store: Store) -> None:
    now = datetime.now(UTC)
    for number in range(501):
        times = {"received_at": now - HOUR, "updated_at": now - HOUR + _seconds(number)}
        await store.upsert_audit(audit_entry(f"m{number}", **{**AUTOMATIC, **times}))

    levels = service_levels(await read_records(store, now), now=now)

    assert levels.windows[0].emails == 500
    assert not levels.windows[0].complete


@pytest.mark.postgres
async def test_a_report_leaves_every_row_as_it_was(
    postgres_store: PostgresStore,
    migrated_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await _fill(postgres_store, datetime.now(UTC))
    monkeypatch.setenv("DATABASE_URL", migrated_dsn)

    before = await _contents(migrated_dsn)
    status = await asyncio.to_thread(main, ["--json"])

    assert status == 0
    assert "service_levels" in capsys.readouterr().out
    assert await _contents(migrated_dsn) == before
    assert before["audit"][0] == 12


async def _contents(dsn: str) -> dict[str, tuple[int, str]]:
    """The number of rows and a hash of the contents of every table."""
    found = {}
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        for table in TABLES:
            query = sql.SQL(
                "SELECT count(*), md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), ''))"
                " FROM {} t"
            ).format(sql.Identifier(table))
            row = await (await conn.execute(query)).fetchone()
            assert row
            found[table] = (row[0], row[1])
    return found
