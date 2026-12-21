"""Keys, addresses, ids and tokens are limited to 1000 UTF-8 bytes in both stores.

PostgreSQL cannot index a text above about 2700 bytes. A hostile From address can be longer,
and refusing it for good in both stores stops a retry loop that could never succeed.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import psycopg
import pytest

from assistant.domain.models import ApprovalStatus, LedgerState
from assistant.ports import PermanentError, Store
from assistant.store.postgres import database_error
from tests.unit.store.builders import NOW, approval, audit_entry

type Call = Callable[[Store, str], Awaitable[object]]

CALLS: dict[str, Call] = {
    "mark_processed": lambda s, t: s.mark_processed(t),
    "ledger_begin": lambda s, t: s.ledger_begin(t, "send"),
    "ledger_complete": lambda s, t: s.ledger_complete(t, {}),
    "ledger_get": lambda s, t: s.ledger_get(t),
    "save_approval-request_id": lambda s, t: s.save_approval(approval(t, token="tok")),
    "save_approval-token": lambda s, t: s.save_approval(approval("req-2", token=t)),
    "save_approval-message_id": lambda s, t: s.save_approval(approval("req-2", message_id=t)),
    "save_approval-thread": lambda s, t: s.save_approval(approval("req-2", approval_thread_id=t)),
    "get_approval": lambda s, t: s.get_approval(t),
    "get_approval_by_token": lambda s, t: s.get_approval_by_token(t),
    "get_approval_by_thread": lambda s, t: s.get_approval_by_thread(t),
    "set_approval_thread-request_id": lambda s, t: s.set_approval_thread(t, "thread-1"),
    "set_approval_thread-thread_id": lambda s, t: s.set_approval_thread("req-1", t),
    "set_approval_status": lambda s, t: s.set_approval_status(t, ApprovalStatus.APPROVED, NOW),
    "upsert_audit-message_id": lambda s, t: s.upsert_audit(audit_entry(t, thread_id="thread-1")),
    "upsert_audit-thread_id": lambda s, t: s.upsert_audit(audit_entry(thread_id=t)),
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


@pytest.mark.parametrize("call", [pytest.param(c, id=n) for n, c in CALLS.items()])
async def test_text_over_the_limit_is_refused_without_quoting_it(store: Store, call: Call) -> None:
    await store.save_approval(approval("req-1"))

    for text in ("x" * 1001, "\u00e4" * 501):  # 1001 and 1002 bytes
        with pytest.raises(PermanentError, match="1000 bytes") as raised:
            await call(store, text)
        assert text not in str(raised.value)

    assert [r.request_id for r in await store.list_approvals()] == ["req-1"]
    assert await store.list_audit() == []


async def test_text_at_the_limit_is_stored(store: Store) -> None:
    text = "\u00e4" * 500  # 1000 bytes

    assert await store.mark_processed(text) is True
    assert (await store.ledger_begin(text, "send")).state is LedgerState.NEW
    request = approval(text, token=text, message_id=text, approval_thread_id=text)
    await store.save_approval(request)
    await store.upsert_audit(audit_entry(text, thread_id=text))
    await store.record_auto_reply(text, NOW)

    assert await store.get_approval_by_thread(text) == request
    assert await store.get_approval_by_token(text) == request
    assert await store.get_audit(text) == audit_entry(text, thread_id=text)
    assert await store.last_auto_reply_at(text) == NOW


async def test_an_address_is_measured_as_it_is_stored(store: Store) -> None:
    # Lower-casing makes this letter one byte longer: 1000 bytes in, 1500 stored.
    with pytest.raises(PermanentError, match="1000 bytes"):
        await store.record_auto_reply("\u0130" * 500, NOW)


async def test_free_text_is_not_limited(store: Store) -> None:
    long = "x" * 5000

    await store.upsert_audit(audit_entry(subject=long, from_address=long, error=long))

    stored = await store.get_audit("msg-1")
    assert stored is not None
    assert stored.subject == long


@pytest.mark.parametrize(
    "error",
    [
        psycopg.errors.ProgramLimitExceeded,
        psycopg.errors.StatementTooComplex,
        psycopg.errors.TooManyColumns,
        psycopg.errors.TooManyArguments,
    ],
)
def test_a_program_limit_is_permanent_although_the_driver_calls_it_operational(
    error: type[psycopg.Error],
) -> None:
    assert issubclass(error, psycopg.OperationalError)

    assert isinstance(database_error(error("too large"), "op"), PermanentError)
