"""Random sequences of store calls give the same answers from both stores.

Most workflow tests run against ``MemoryStore`` only, so any behavioural
difference from ``PostgresStore`` is a hole in those tests. Each sequence is applied to
both stores; every result is compared with its types, time offsets and float/int kinds
kept, and every refused call must raise the same error class.

Left out on purpose, because they are known differences:
- the order of keys in a ledger result (jsonb sorts them), so dicts compare unordered;
- numeric cursors over 131072 digits.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import BaseModel

from assistant.domain.models import ApprovalStatus, Outcome
from assistant.ports import Store
from assistant.store.memory import MemoryStore
from assistant.store.postgres import PostgresStore
from tests.unit.store.builders import NOW, approval, audit_entry
from tests.unit.store.support import TABLES, execute

pytestmark = pytest.mark.postgres

SEQUENCES = 150
CALLS = 40

HOSTILE = [
    "'; DROP TABLE kv; --",
    "%s %(key)s {0} $1",
    "nul\x00byte",
    "lone \udc80 surrogate",
    "x" * 20_000,  # refused as a key, stored as free text
    "\u202eevil\u2028\ufeff\uffff\U0010ffff",
    "",
    "\u01c4 \u0130 \u00df \u212a",
]
CURSORS = [
    "1", "2", "10", "0100", "99", "00", "0", "", " 5", "5\n", "-7", "1.5", "1e5",
    "\u0661\u0662", "page-token", str(2**63), str(2**64), str(2**70), "9" * 500,
    *HOSTILE[:4],
]  # fmt: skip
KEYS = ["msg-1:send", "msg-2:send", "MSG-1:send", *HOSTILE[:4]]
IDS = ["req-1", "req-2", "req-3", *HOSTILE[:3]]
TOKENS = ["tok-1", "tok-2", "tok-3", *HOSTILE[2:4]]
THREADS = ["thread-1", "thread-2", *HOSTILE[2:4]]
MESSAGES = ["msg-1", "msg-2", "msg-3", "MSG-1", *HOSTILE]
ADDRESSES = [
    "dana@example.com", "DANA@Example.com", "\u0130@example.com", "i\u0307@example.com",
    "STRASSE@example.com", "stra\u00dfe@example.com", *HOSTILE[:4],
]  # fmt: skip
ZONES = [
    UTC,
    ZoneInfo("Europe/Berlin"),
    timezone(timedelta(hours=-12)),
    timezone(timedelta(hours=14)),
]
RESULTS: list[dict[Any, Any]] = [
    {},
    {"gmail_id": "18c2f", "thread_id": "18c2e"},
    {"event_id": "a1b2c3", "created": True, "attempts": 2, "note": None},
    {"big_int": 2**80, "neg": -1},
    {"ratio": 0.1},
    {"huge": [1e23]},
    {"b": 1, "a": {"z": [1, "two", None, False], "y": {}}},
    {7: "int key", True: "bool key"},
    {"nan": float("nan")},
    {"when": NOW},
    {"text": "nul\x00"},
    {"text": "\U0001f600 \u2028"},
]


def a_moment(rng: random.Random) -> datetime:
    roll = rng.random()
    if roll < 0.03:
        return datetime(2026, 3, 2, 9, 0)  # naive
    if roll < 0.06:
        return datetime(9999, 12, 31, 23, 0, tzinfo=timezone(timedelta(hours=-12)))
    if roll < 0.09:
        return datetime(1, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=5)))
    later = NOW + timedelta(minutes=rng.choice([0, 0, 1, 2, 60, -60]))
    return later.astimezone(rng.choice(ZONES))


def a_call(rng: random.Random) -> tuple[str, tuple[Any, ...]]:
    name = rng.choice(
        [
            "set_cursor", "get_cursor", "mark_processed", "ledger_begin", "ledger_begin",
            "ledger_complete", "ledger_complete", "ledger_get", "save_approval",
            "save_approval", "get_approval", "get_approval_by_thread",
            "set_approval_thread", "set_approval_status", "list_approvals",
            "list_message_approvals", "upsert_audit",
            "get_audit", "list_audit", "count_auto_replies", "reserve_auto_reply",
            "reserve_auto_reply",
        ]
    )  # fmt: skip
    match name:
        case "set_cursor":
            return name, (rng.choice(CURSORS),)
        case "get_cursor":
            return name, ()
        case "mark_processed" | "get_audit" | "list_message_approvals":
            return name, (rng.choice(MESSAGES),)
        case "ledger_begin":
            return name, (rng.choice(KEYS), rng.choice(["send", "create_event", "nul\x00"]))
        case "ledger_complete":
            return name, (rng.choice(KEYS), rng.choice(RESULTS))
        case "ledger_get":
            return name, (rng.choice(KEYS),)
        case "save_approval":
            request = approval(
                rng.choice(IDS),
                token=rng.choice(TOKENS),
                message_id=rng.choice(MESSAGES[:3]),
                approval_thread_id=rng.choice([None, None, *THREADS]),
                status=rng.choice([ApprovalStatus.PENDING, *ApprovalStatus]),
                created_at=a_moment(rng),
                expires_at=a_moment(rng),
                decided_at=rng.choice([None, a_moment(rng)]),
                summary=rng.choice(["Meet Tuesday?", *HOSTILE]),
            )
            return name, (request,)
        case "get_approval":
            return name, (rng.choice(IDS),)
        case "get_approval_by_thread":
            return name, (rng.choice(THREADS),)
        case "set_approval_thread":
            return name, (rng.choice(IDS), rng.choice(THREADS))
        case "set_approval_status":
            status = rng.choice(list(ApprovalStatus))
            return name, (rng.choice(IDS), status, rng.choice([None, a_moment(rng)]))
        case "list_approvals":
            return name, (rng.choice([None, *ApprovalStatus]), rng.choice([None, 0, 1, 2, -1]))
        case "upsert_audit":
            entry = audit_entry(
                rng.choice(MESSAGES),
                received_at=a_moment(rng),
                updated_at=a_moment(rng),
                subject=rng.choice(["Q2 plan", *HOSTILE]),
                outcome=rng.choice(list(Outcome)),
            )
            return name, (entry,)
        case "list_audit":
            return name, (rng.choice([0, 1, 2, 100, -1, 2**63]), rng.choice([0, 1, 3, -1]))
        case "count_auto_replies":
            return name, (rng.choice(ADDRESSES), a_moment(rng))
        case _:
            limits = {"since": a_moment(rng), "limit": rng.choice([0, 1, 2])}
            return "reserve_auto_reply", (
                rng.choice(MESSAGES),
                rng.choice(ADDRESSES),
                a_moment(rng),
                limits,
            )


def strict(value: Any) -> Any:
    """A form in which == also sees types, float/int kinds and time offsets."""
    if isinstance(value, BaseModel):
        return (type(value).__name__, strict(dict(value)))
    if isinstance(value, datetime):
        return ("datetime", value.isoformat())
    if isinstance(value, dict):
        return ("dict", sorted((repr(strict(k)), strict(v)) for k, v in value.items()))
    if isinstance(value, list | tuple):
        return [strict(item) for item in value]
    if isinstance(value, bool | int | float):
        return (type(value).__name__, repr(value))
    return value


async def outcome(store: Store, name: str, args: tuple[Any, ...]) -> tuple[str, Any]:
    try:
        if name == "reserve_auto_reply":  # takes its limits by name
            *given, limits = args
            return "returned", await store.reserve_auto_reply(*given, **limits)
        return "returned", strict(await getattr(store, name)(*args))
    except Exception as exc:  # the class is what is compared
        return "raised", type(exc).__name__


async def test_random_call_sequences_get_the_same_answers_from_both_stores(
    postgres_store: PostgresStore, migrated_dsn: str
) -> None:
    for sequence in range(SEQUENCES):
        rng = random.Random(sequence)
        await execute(migrated_dsn, "TRUNCATE " + ", ".join(TABLES))
        memory = MemoryStore()
        history: list[str] = []
        for _ in range(CALLS):
            name, args = a_call(rng)
            history.append(f"{name}{args!r:.200}")

            expected = await outcome(memory, name, args)
            actual = await outcome(postgres_store, name, args)

            assert actual == expected, f"sequence {sequence}:\n" + "\n".join(history)
