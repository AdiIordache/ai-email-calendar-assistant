"""Text PostgreSQL cannot store is refused as a PermanentError by every method, in both stores.

Such text can come from a hostile email (a NUL, or bytes decoded with surrogateescape).
Refusing it permanently stops a retry loop; refusing it in both stores keeps them alike.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from assistant.domain.models import ApprovalStatus
from assistant.ports import PermanentError, Store
from tests.unit.store.builders import NOW, approval, audit_entry

type Call = Callable[[Store, str], Awaitable[object]]

CALLS: dict[str, Call] = {
    "set_cursor": lambda s, t: s.set_cursor(t),
    "mark_processed": lambda s, t: s.mark_processed(t),
    "ledger_begin-key": lambda s, t: s.ledger_begin(t, "send"),
    "ledger_begin-kind": lambda s, t: s.ledger_begin("msg-1:send", t),
    "ledger_complete": lambda s, t: s.ledger_complete(t, {}),
    "ledger_get": lambda s, t: s.ledger_get(t),
    "save_approval-request_id": lambda s, t: s.save_approval(approval(t)),
    "save_approval-token": lambda s, t: s.save_approval(approval("req-2", token=t)),
    "save_approval-thread": lambda s, t: s.save_approval(approval(approval_thread_id=t)),
    "get_approval": lambda s, t: s.get_approval(t),
    "get_approval_by_token": lambda s, t: s.get_approval_by_token(t),
    "get_approval_by_thread": lambda s, t: s.get_approval_by_thread(t),
    "set_approval_thread": lambda s, t: s.set_approval_thread("req-1", t),
    "set_approval_status": lambda s, t: s.set_approval_status(t, ApprovalStatus.APPROVED, NOW),
    "upsert_audit-message_id": lambda s, t: s.upsert_audit(audit_entry(t)),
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


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("msg\x00-1", id="nul"),
        pytest.param("dana\udc80@example.com", id="unpaired-surrogate"),
    ],
)
@pytest.mark.parametrize("call", [pytest.param(c, id=name) for name, c in CALLS.items()])
async def test_unstorable_text_is_a_permanent_error(store: Store, call: Call, text: str) -> None:
    await store.save_approval(approval("req-1"))

    with pytest.raises(PermanentError):
        await call(store, text)
