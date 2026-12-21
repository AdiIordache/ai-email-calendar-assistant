"""The application store in memory, for workflow and unit tests in other slices.

Same protocol and semantics as ``PostgresStore``: one behavioural test suite runs against
both. No method awaits, so each runs to completion without interleaving; that makes the
store safe for concurrent tasks on one event loop (it is not meant for threads).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from assistant.domain.models import ApprovalRequest, ApprovalStatus, LedgerEntry, LedgerState
from assistant.ports import PermanentError, Store
from assistant.store.postgres import encode_json, require_aware

_DIGITS = re.compile(r"[0-9]+")


@dataclass(frozen=True)
class _Intent:
    kind: str
    result: str | None = None  # JSON text once completed

    def entry(self, key: str) -> LedgerEntry:
        if self.result is None:
            return LedgerEntry(key=key, kind=self.kind, state=LedgerState.IN_FLIGHT)
        return LedgerEntry(
            key=key, kind=self.kind, state=LedgerState.DONE, result=json.loads(self.result)
        )


class MemoryStore(Store):
    """``Store`` held in process memory."""

    def __init__(self) -> None:
        self._cursor: str | None = None
        self._processed: set[str] = set()
        self._ledger: dict[str, _Intent] = {}
        self._approvals: dict[str, str] = {}  # request id -> the request as JSON

    # ------------------------------------------------------------------ cursor

    async def get_cursor(self) -> str | None:
        return self._cursor

    async def set_cursor(self, cursor: str) -> None:
        current = self._cursor
        if (
            current is not None
            and _DIGITS.fullmatch(current)
            and _DIGITS.fullmatch(cursor)
            and int(cursor) <= int(current)
        ):
            return
        self._cursor = cursor

    # ------------------------------------------------------------------ processed messages

    async def mark_processed(self, message_id: str) -> bool:
        if message_id in self._processed:
            return False
        self._processed.add(message_id)
        return True

    # ------------------------------------------------------------------ side-effect ledger

    async def ledger_begin(self, key: str, kind: str) -> LedgerEntry:
        intent = self._ledger.get(key)
        if intent is None:
            self._ledger[key] = _Intent(kind=kind)
            return LedgerEntry(key=key, kind=kind, state=LedgerState.NEW)
        return intent.entry(key)

    async def ledger_complete(self, key: str, result: dict[str, Any]) -> None:
        text = encode_json(result, what="ledger result")
        intent = self._ledger.get(key)
        if intent is None:
            raise PermanentError(f"ledger_complete: no intent recorded for {key!r}")
        if intent.result is None:
            self._ledger[key] = _Intent(kind=intent.kind, result=text)

    async def ledger_get(self, key: str) -> LedgerEntry | None:
        intent = self._ledger.get(key)
        return None if intent is None else intent.entry(key)

    # ------------------------------------------------------------------ approvals

    async def save_approval(self, request: ApprovalRequest) -> None:
        current = self._approval(request.request_id)
        if request.approval_thread_id is None and current is not None:
            request = request.model_copy(update={"approval_thread_id": current.approval_thread_id})
        text = _approval_json(request)
        if current is not None and current.status is not ApprovalStatus.PENDING:
            return
        if any(
            other.token == request.token and other.request_id != request.request_id
            for other in self._all_approvals()
        ):
            raise PermanentError("save_approval failed: the token belongs to another request")
        self._approvals[request.request_id] = text

    async def get_approval(self, request_id: str) -> ApprovalRequest | None:
        return self._approval(request_id)

    async def get_approval_by_token(self, token: str) -> ApprovalRequest | None:
        return next((r for r in self._all_approvals() if r.token == token), None)

    async def get_approval_by_thread(self, thread_id: str) -> ApprovalRequest | None:
        in_thread = [r for r in self._all_approvals() if r.approval_thread_id == thread_id]
        return max(in_thread, key=_newest_order, default=None)

    async def set_approval_thread(self, request_id: str, thread_id: str) -> None:
        current = self._approval(request_id)
        if current is None:
            raise PermanentError(f"set_approval_thread: unknown request {request_id!r}")
        updated = current.model_copy(update={"approval_thread_id": thread_id})
        self._approvals[request_id] = _approval_json(updated)

    async def set_approval_status(
        self, request_id: str, status: ApprovalStatus, decided_at: datetime | None
    ) -> None:
        if status is ApprovalStatus.PENDING:
            raise PermanentError("set_approval_status: pending is not a decision")
        require_aware(decided_at=decided_at)
        current = self._approval(request_id)
        if current is None:
            raise PermanentError(f"set_approval_status: unknown request {request_id!r}")
        if current.status is ApprovalStatus.PENDING:
            decided = current.model_copy(update={"status": status, "decided_at": decided_at})
            self._approvals[request_id] = _approval_json(decided)

    async def list_approvals(self, status: ApprovalStatus | None = None) -> list[ApprovalRequest]:
        matching = [r for r in self._all_approvals() if status is None or r.status is status]
        return sorted(matching, key=_newest_order, reverse=True)

    def _approval(self, request_id: str) -> ApprovalRequest | None:
        text = self._approvals.get(request_id)
        return None if text is None else ApprovalRequest.model_validate_json(text)

    def _all_approvals(self) -> list[ApprovalRequest]:
        return [ApprovalRequest.model_validate_json(text) for text in self._approvals.values()]


def _approval_json(request: ApprovalRequest) -> str:
    require_aware(
        created_at=request.created_at,
        expires_at=request.expires_at,
        decided_at=request.decided_at,
    )
    return encode_json(request.model_dump(mode="json"), what="approval request")


def _newest_order(request: ApprovalRequest) -> tuple[datetime, str]:
    """Sort key matching PostgresStore: creation time, then request id in byte order."""
    return (request.created_at, request.request_id)
