"""QA: hostile and boundary values give the same answer from both stores.

Later slices test the workflow against ``MemoryStore`` only, so a value the memory store
accepts and PostgreSQL cannot store (or cannot read back) is a hole in those tests.
"""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from assistant.domain.models import ApprovalStatus, LedgerState
from assistant.ports import PermanentError, Store
from tests.unit.store.builders import BERLIN, NOW, approval, audit_entry

# An email's Date header is attacker-controlled and becomes AuditEntry.received_at.
# PostgreSQL stores these instants, but psycopg cannot read them back into a datetime.
AFTER_YEAR_9999_IN_UTC = datetime(9999, 12, 31, 23, 0, tzinfo=timezone(timedelta(hours=-12)))
BEFORE_YEAR_1_IN_UTC = datetime(1, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=5)))
BIGINT_MAX = 2**63 - 1

INJECTIONS = [
    "'; DROP TABLE kv; --",
    "x' OR '1'='1",
    "%s %(key)s {0} $1 ?",
    "\\'; SELECT pg_sleep(5); --",
    "msg-1'::jsonb",
]

ODD_TEXT = [
    "\u202eevil\u2028line\u2029para\ufeffbom",
    "\U0001f600 \U0010ffff \uffff \ufffe",
    "e\u0301 \u0130 \u00df \u212a \u01c4",
    "\t\r\n\x01\x1b[31m\x7f",
    "[[ASSISTANT_APPROVAL token=abc]] APPROVE",
]


@pytest.mark.parametrize(
    "moment",
    [
        pytest.param(AFTER_YEAR_9999_IN_UTC, id="after-9999-in-utc"),
        pytest.param(BEFORE_YEAR_1_IN_UTC, id="before-year-1-in-utc"),
    ],
)
async def test_qa_an_audit_time_that_cannot_be_read_back_is_refused_and_breaks_no_listing(
    store: Store, moment: datetime
) -> None:
    await store.upsert_audit(audit_entry("msg-ok"))

    with pytest.raises(PermanentError):
        await store.upsert_audit(audit_entry("msg-hostile", received_at=moment))

    assert [e.message_id for e in await store.list_audit()] == ["msg-ok"]
    assert await store.get_audit("msg-hostile") is None


type MomentCall = Callable[[Store, datetime], Awaitable[object]]

MOMENT_CALLS: dict[str, MomentCall] = {
    "upsert_audit-updated_at": lambda s, m: s.upsert_audit(audit_entry(updated_at=m)),
    "save_approval-created_at": lambda s, m: s.save_approval(approval("req-2", created_at=m)),
    "save_approval-expires_at": lambda s, m: s.save_approval(approval("req-2", expires_at=m)),
    "save_approval-decided_at": lambda s, m: s.save_approval(approval("req-2", decided_at=m)),
    "set_approval_status": lambda s, m: s.set_approval_status("req-1", ApprovalStatus.APPROVED, m),
    "record_auto_reply": lambda s, m: s.record_auto_reply("dana@example.com", m),
    "count_auto_replies": lambda s, m: s.count_auto_replies("dana@example.com", m),
    "reserve_auto_reply": lambda s, m: s.reserve_auto_reply(
        "m", "dana@example.com", m, since=NOW, limit=1
    ),
    "reserve_auto_reply-since": lambda s, m: s.reserve_auto_reply(
        "m", "dana@example.com", NOW, since=m, limit=1
    ),
}


@pytest.mark.parametrize(
    "moment",
    [
        pytest.param(AFTER_YEAR_9999_IN_UTC, id="after-9999"),
        pytest.param(BEFORE_YEAR_1_IN_UTC, id="before-1"),
    ],
)
@pytest.mark.parametrize("call", [pytest.param(c, id=n) for n, c in MOMENT_CALLS.items()])
async def test_qa_every_stored_time_outside_the_readable_range_is_refused(
    store: Store, call: MomentCall, moment: datetime
) -> None:
    await store.save_approval(approval("req-1"))

    with pytest.raises(PermanentError):
        await call(store, moment)

    # Whatever was there before is still readable.
    assert [r.request_id for r in await store.list_approvals()] == ["req-1"]
    assert await store.last_auto_reply_at("dana@example.com") is None


async def test_qa_the_extreme_readable_times_still_round_trip(store: Store) -> None:
    earliest = datetime(1, 1, 2, tzinfo=UTC)
    latest = datetime(9999, 12, 30, tzinfo=UTC)

    await store.upsert_audit(audit_entry(received_at=earliest, updated_at=latest))

    stored = await store.get_audit("msg-1")
    assert stored is not None
    assert (stored.received_at, stored.updated_at) == (earliest, latest)


async def test_qa_stored_times_come_back_in_utc_from_both_stores(store: Store) -> None:
    # Both stores must hand back the same datetime, not merely an equal instant: code
    # that formats or takes .date() of a time would otherwise pass against the memory
    # store and print something else in production.
    berlin = datetime(2026, 3, 2, 10, 0, tzinfo=BERLIN)
    plus_14 = datetime(2026, 3, 2, 23, 0, tzinfo=timezone(timedelta(hours=14)))
    await store.save_approval(
        approval(created_at=berlin, expires_at=plus_14, decided_at=berlin + timedelta(hours=1))
    )
    await store.upsert_audit(audit_entry(received_at=plus_14, updated_at=berlin))
    await store.record_auto_reply("dana@example.com", plus_14)

    request = await store.get_approval("req-1")
    entry = await store.get_audit("msg-1")
    last = await store.last_auto_reply_at("dana@example.com")

    assert request is not None
    assert entry is not None
    assert last is not None
    moments = [
        request.created_at,
        request.expires_at,
        request.decided_at,
        entry.received_at,
        entry.updated_at,
        last,
    ]
    assert [m.isoformat() if m else None for m in moments] == [
        "2026-03-02T09:00:00+00:00",
        "2026-03-02T09:00:00+00:00",
        "2026-03-02T10:00:00+00:00",
        "2026-03-02T09:00:00+00:00",
        "2026-03-02T09:00:00+00:00",
        "2026-03-02T09:00:00+00:00",
    ]
    assert all(m is not None and m.utcoffset() == timedelta(0) for m in moments)
    # Times inside the payload keep the zone they were written in.
    assert request.event is not None
    assert request.event.start.isoformat() == "2026-03-03T10:00:00+01:00"


@pytest.mark.parametrize(
    ("limit", "offset"),
    [
        pytest.param(BIGINT_MAX + 1, 0, id="limit-over-bigint"),
        pytest.param(10, BIGINT_MAX + 1, id="offset-over-bigint"),
    ],
)
async def test_qa_a_page_bound_postgres_cannot_take_is_refused(
    store: Store, limit: int, offset: int
) -> None:
    with pytest.raises(PermanentError):
        await store.list_audit(limit=limit, offset=offset)


async def test_qa_the_largest_page_bounds_are_accepted(store: Store) -> None:
    await store.upsert_audit(audit_entry())

    assert len(await store.list_audit(limit=BIGINT_MAX)) == 1
    assert await store.list_audit(offset=BIGINT_MAX) == []


# --------------------------------------------------------------------------- cursor


@pytest.mark.parametrize(
    ("stored", "new", "expected"),
    [
        pytest.param("0100", "99", "0100", id="leading-zeros-compare-as-numbers"),
        pytest.param("99", "0100", "0100", id="leading-zeros-larger-replaces"),
        pytest.param("100", "000100", "100", id="equal-with-leading-zeros-keeps-stored"),
        pytest.param("0", "00", "0", id="zeros"),
        pytest.param(str(2**64), str(2**64 - 1), str(2**64), id="above-64-bit-kept"),
        pytest.param("9" * 1000, "9" * 999, "9" * 1000, id="thousand-digits"),
        pytest.param("500", "", "", id="empty-replaces-number"),
        pytest.param("500", " 100", " 100", id="leading-space-is-text"),
        pytest.param("500", "100\n", "100\n", id="trailing-newline-is-text"),
        pytest.param("500", "-1", "-1", id="negative-is-text"),
        pytest.param("500", "1.5", "1.5", id="decimal-is-text"),
        pytest.param("500", "1e9", "1e9", id="exponent-is-text"),
        pytest.param("500", "\u0661\u0662", "\u0661\u0662", id="arabic-indic-digits-are-text"),
        pytest.param("500", "\uff11", "\uff11", id="fullwidth-digit-is-text"),
    ],
)
async def test_qa_cursor_edge_values_behave_the_same_in_both_stores(
    store: Store, stored: str, new: str, expected: str
) -> None:
    await store.set_cursor(stored)

    await store.set_cursor(new)

    assert await store.get_cursor() == expected


# --------------------------------------------------------------------------- injection


type TextCall = Callable[[Store, str], Awaitable[object]]

TEXT_CALLS: dict[str, TextCall] = {
    "set_cursor": lambda s, t: s.set_cursor(t),
    "first_time": lambda s, t: s.first_time(t, NOW),
    "mark_processed": lambda s, t: s.mark_processed(t),
    "ledger_begin-key": lambda s, t: s.ledger_begin(t, "send"),
    "ledger_begin-kind": lambda s, t: s.ledger_begin("k-kind", t),
    "ledger_complete-result": lambda s, t: s.ledger_complete("k-1", {t: t}),
    "ledger_get": lambda s, t: s.ledger_get(t),
    "save_approval-request_id": lambda s, t: s.save_approval(approval(t, token="tok-" + t)),
    "save_approval-token": lambda s, t: s.save_approval(approval("req-2", token=t)),
    "save_approval-thread": lambda s, t: s.save_approval(approval("req-3", approval_thread_id=t)),
    "save_approval-text": lambda s, t: s.save_approval(
        approval("req-4", summary=t, draft_body=t, message_id=t, workflow_id=t)
    ),
    "get_approval": lambda s, t: s.get_approval(t),
    "get_approval_by_token": lambda s, t: s.get_approval_by_token(t),
    "get_approval_by_thread": lambda s, t: s.get_approval_by_thread(t),
    "set_approval_thread": lambda s, t: s.set_approval_thread("req-1", t),
    "set_approval_status": lambda s, t: s.set_approval_status(t, ApprovalStatus.APPROVED, NOW),
    "upsert_audit": lambda s, t: s.upsert_audit(audit_entry(t, subject=t, error=t, summary=t)),
    "get_audit": lambda s, t: s.get_audit(t),
    "last_auto_reply_at": lambda s, t: s.last_auto_reply_at(t),
    "record_auto_reply": lambda s, t: s.record_auto_reply(t, NOW),
    "count_auto_replies": lambda s, t: s.count_auto_replies(t, NOW),
    "reserve_auto_reply-key": lambda s, t: s.reserve_auto_reply(
        t, "a@b.c", NOW, since=NOW, limit=1
    ),
    "reserve_auto_reply-address": lambda s, t: s.reserve_auto_reply(
        "m", t, NOW, since=NOW, limit=1
    ),
}


async def _snapshot(store: Store) -> list[Any]:
    """Everything readable through the protocol about the seeded rows."""
    return [
        await store.get_cursor(),
        await store.ledger_get("k-1"),
        await store.get_approval("req-1"),
        [r.request_id for r in await store.list_approvals()],
        [e.message_id for e in await store.list_audit()],
        await store.last_auto_reply_at("dana@example.com"),
    ]


@pytest.mark.parametrize("call", [pytest.param(c, id=n) for n, c in TEXT_CALLS.items()])
async def test_qa_hostile_text_in_any_argument_is_only_ever_data(
    store: Store, call: TextCall
) -> None:
    await store.set_cursor("100")
    await store.ledger_begin("k-1", "send")
    await store.save_approval(approval("req-1"))
    await store.upsert_audit(audit_entry("msg-seed"))
    await store.record_auto_reply("dana@example.com", NOW)

    for text in INJECTIONS + ODD_TEXT:
        before = await _snapshot(store)

        with contextlib.suppress(PermanentError):  # an unknown id; never anything else
            await call(store, text)

        after = await _snapshot(store)
        # Only the call's own row may have appeared or changed.
        assert after[0] in (before[0], text), text
        assert after[1] is not None
        assert after[1].kind == "send"
        assert after[2] is not None
        assert after[2].request_id == "req-1"
        assert "req-1" in after[3]
        assert "msg-seed" in after[4]
        assert after[5] == NOW


async def test_qa_hostile_text_round_trips_exactly(store: Store) -> None:
    for text in INJECTIONS + ODD_TEXT:
        await store.save_approval(
            approval(text, token=text, approval_thread_id=text, summary=text, draft_body=text)
        )
        await store.upsert_audit(audit_entry(text, subject=text, error=text, from_address=text))
        await store.ledger_begin(text, text)
        await store.ledger_complete(text, {text: [text]})
        await store.record_auto_reply(text, NOW)

        assert await store.get_approval_by_token(text) == approval(
            text, token=text, approval_thread_id=text, summary=text, draft_body=text
        ), text
        assert await store.get_approval_by_thread(text) is not None
        entry = await store.get_audit(text)
        assert entry is not None
        assert (entry.subject, entry.error, entry.from_address) == (text, text, text)
        ledger = await store.ledger_get(text)
        assert ledger is not None
        assert (ledger.kind, ledger.state, ledger.result) == (
            text,
            LedgerState.DONE,
            {text: [text]},
        )
        assert await store.last_auto_reply_at(text) == NOW


async def test_qa_a_large_audit_entry_and_ledger_result_round_trip(store: Store) -> None:
    body = "line of a long hostile email \u00e4\U0001f600\n" * 150_000  # about 5 MB
    await store.upsert_audit(audit_entry(summary=body, error=body))
    await store.ledger_begin("k-big", "send")
    await store.ledger_complete("k-big", {"ids": [str(n) for n in range(100_000)], "b": body})

    entry = await store.get_audit("msg-1")
    ledger = await store.ledger_get("k-big")

    assert entry is not None
    assert entry.summary == body
    assert entry.error == body
    assert ledger is not None
    assert ledger.result is not None
    assert ledger.result["b"] == body
    assert len(ledger.result["ids"]) == 100_000
