"""The application store in memory, for tests that need no database.

Same protocol and semantics as ``PostgresStore``: one behavioural test suite runs against
both, and the same rules refuse what PostgreSQL would refuse (``require_key``,
``require_text``, ``require_aware``, ``encode_json``). Values are kept as JSON text and
models rebuilt on every read, so callers never share mutable objects with the store.

No method but ``lock`` awaits, so each runs to completion without interleaving. That makes
the store safe for concurrent tasks on one event loop, not for threads.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from assistant.domain import action_names, ids
from assistant.domain.models import (
    ApprovalRequest,
    ApprovalStatus,
    AuditEntry,
    LedgerEntry,
    LedgerState,
    TimeSlot,
)
from assistant.ports import LOCK_WAIT_SECONDS, PermanentError, Store
from assistant.store.rules import (
    as_utc,
    encode_json,
    encode_ledger_result,
    in_process_lock,
    require_aware,
    require_key,
    require_page,
    require_text,
)

_DIGITS = re.compile(r"[0-9]+")


@dataclass(frozen=True)
class _Intent:
    """A ledger row without its key."""

    kind: str
    started_at: datetime
    result: str | None = None  # JSON text once completed

    def entry(self, key: str) -> LedgerEntry:
        if self.result is None:
            return LedgerEntry(key=key, kind=self.kind, state=LedgerState.IN_FLIGHT)
        return LedgerEntry(
            key=key, kind=self.kind, state=LedgerState.DONE, result=json.loads(self.result)
        )


def _utc_now() -> datetime:
    return datetime.now(UTC)


class MemoryStore(Store):
    """``Store`` held in process memory. ``clock`` stands in for the clock of the database."""

    def __init__(self, *, clock: Callable[[], datetime] = _utc_now) -> None:
        self._clock = clock
        self._cursor: str | None = None
        self._first_times: dict[str, datetime] = {}
        self._processed: set[str] = set()
        self._ledger: dict[str, _Intent] = {}
        self._approvals: dict[str, str] = {}  # request id -> the request as JSON
        self._audit: dict[str, str] = {}  # message id -> the entry as JSON
        self._holds: dict[str, tuple[TimeSlot, datetime]] = {}  # message id -> (slot, until)
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._auto_replies: dict[str, tuple[str, datetime]] = {}  # key -> (address, time)
        self._notices: dict[str, tuple[str, datetime]] = {}

    # ------------------------------------------------------------------ cursor

    async def get_cursor(self) -> str | None:
        return self._cursor

    async def set_cursor(self, cursor: str) -> None:
        require_text(cursor=cursor)
        current = self._cursor
        if (
            current is not None
            and _DIGITS.fullmatch(current)
            and _DIGITS.fullmatch(cursor)
            and int(cursor) <= int(current)
        ):
            return
        self._cursor = cursor

    # ------------------------------------------------------------------ first times

    async def first_time(self, name: str, at: datetime) -> datetime:
        require_key(name=name)
        require_aware(at=at)
        return self._first_times.setdefault(name, as_utc(at))

    # ------------------------------------------------------------------ processed messages

    async def mark_processed(self, message_id: str) -> bool:
        require_key(message_id=message_id)
        if message_id in self._processed:
            return False
        self._processed.add(message_id)
        return True

    # ------------------------------------------------------------------ side-effect ledger

    async def ledger_begin(self, key: str, kind: str) -> LedgerEntry:
        require_key(key=key)
        require_text(kind=kind)
        intent = self._ledger.get(key)
        if intent is None:
            self._ledger[key] = _Intent(kind=kind, started_at=as_utc(self._clock()))
            return LedgerEntry(key=key, kind=kind, state=LedgerState.NEW)
        return intent.entry(key)

    async def ledger_complete(self, key: str, result: dict[str, Any]) -> None:
        require_key(key=key)
        text = encode_ledger_result(result)
        intent = self._ledger.get(key)
        if intent is None:
            raise PermanentError(f"ledger_complete: no intent recorded for {key!r}")
        if intent.result is None:
            self._ledger[key] = replace(intent, result=text)

    async def ledger_get(self, key: str) -> LedgerEntry | None:
        require_key(key=key)
        intent = self._ledger.get(key)
        return None if intent is None else intent.entry(key)

    # ------------------------------------------------------------------ approvals

    async def save_approval(self, request: ApprovalRequest) -> None:
        require_key(
            request_id=request.request_id,
            token=request.token,
            message_id=request.message_id,
            approval_thread_id=request.approval_thread_id,
        )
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
            raise PermanentError("save_approval: the token belongs to another request")
        self._approvals[request.request_id] = text

    async def get_approval(self, request_id: str) -> ApprovalRequest | None:
        return self._approval(request_id)

    async def get_approval_by_thread(self, thread_id: str) -> ApprovalRequest | None:
        require_key(thread_id=thread_id)
        in_thread = [r for r in self._all_approvals() if r.approval_thread_id == thread_id]
        return max(in_thread, key=_newest_order, default=None)

    async def set_approval_thread(self, request_id: str, thread_id: str) -> None:
        require_key(thread_id=thread_id)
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

    async def list_approvals(
        self, status: ApprovalStatus | None = None, limit: int | None = None
    ) -> list[ApprovalRequest]:
        require_page("list_approvals", limit=limit)
        matching = [r for r in self._all_approvals() if status is None or r.status is status]
        return sorted(matching, key=_newest_order, reverse=True)[:limit]

    async def list_message_approvals(self, message_id: str) -> list[ApprovalRequest]:
        require_key(message_id=message_id)
        matching = [r for r in self._all_approvals() if r.message_id == message_id]
        return sorted(matching, key=_newest_order, reverse=True)

    def _approval(self, request_id: str) -> ApprovalRequest | None:
        require_key(request_id=request_id)
        text = self._approvals.get(request_id)
        return None if text is None else ApprovalRequest.model_validate_json(text)

    def _all_approvals(self) -> list[ApprovalRequest]:
        return [ApprovalRequest.model_validate_json(text) for text in self._approvals.values()]

    # ------------------------------------------------------------------ audit

    async def upsert_audit(self, entry: AuditEntry) -> None:
        require_key(message_id=entry.message_id, thread_id=entry.thread_id)
        require_aware(received_at=entry.received_at, updated_at=entry.updated_at)
        entry = entry.model_copy(
            update={
                "received_at": as_utc(entry.received_at),
                "updated_at": as_utc(entry.updated_at),
            }
        )
        text = encode_json(entry.model_dump(mode="json"), what="audit entry")
        current = self._audit_entry(entry.message_id)
        if current is None or entry.updated_at >= current.updated_at:
            self._audit[entry.message_id] = text

    async def get_audit(self, message_id: str) -> AuditEntry | None:
        require_key(message_id=message_id)
        return self._audit_entry(message_id)

    async def list_audit(self, limit: int = 100, offset: int = 0) -> list[AuditEntry]:
        require_page("list_audit", limit=limit, offset=offset)
        entries = [AuditEntry.model_validate_json(text) for text in self._audit.values()]
        # Same order as PostgresStore: update time, then message id in byte order.
        entries.sort(key=lambda e: (e.updated_at, e.message_id), reverse=True)
        return entries[offset : offset + limit]

    async def unfinished_since(self, since: datetime, limit: int) -> list[datetime]:
        require_aware(since=since)
        require_page("unfinished_since", limit=limit)
        route = ids.ledger_key("", action_names.ROUTE)
        started = [
            intent.started_at
            for key, intent in self._ledger.items()
            if intent.kind == "route"
            and (intent.entry(key).result or {}).get("kind") == "started"
            and intent.started_at > since
            and key.removesuffix(route) not in self._audit
        ]
        return sorted(started)[:limit]

    def _audit_entry(self, message_id: str) -> AuditEntry | None:
        text = self._audit.get(message_id)
        return None if text is None else AuditEntry.model_validate_json(text)

    # ------------------------------------------------------------------ automatic replies

    async def count_auto_replies(self, address: str, since: datetime) -> int:
        require_aware(since=since)
        return sum(sent_at > since for sent_at in _times_of(self._auto_replies, address))

    async def reserve_auto_reply(
        self, key: str, address: str, at: datetime, *, since: datetime, limit: int
    ) -> bool:
        return _reserve(self._auto_replies, key, address, at, since, limit)

    async def reserve_notice(
        self, key: str, address: str, at: datetime, *, since: datetime, limit: int
    ) -> bool:
        return _reserve(self._notices, key, address, at, since, limit)

    # ------------------------------------------------------------------ held times

    async def hold_slot(self, message_id: str, slot: TimeSlot, until: datetime) -> None:
        require_key(message_id=message_id)
        require_aware(start=slot.start, end=slot.end, until=until)
        held = TimeSlot(start=as_utc(slot.start), end=as_utc(slot.end))
        self._holds[message_id] = (held, until)

    async def held_slots(self, now: datetime) -> dict[str, TimeSlot]:
        require_aware(now=now)
        asked = {request.message_id for request in self._all_approvals()}
        return {
            message_id: slot.model_copy()
            for message_id, (slot, until) in self._holds.items()
            if until > now and message_id not in asked
        }

    # ------------------------------------------------------------------ lock

    @asynccontextmanager
    async def lock(
        self, name: str, *, wait_seconds: float = LOCK_WAIT_SECONDS
    ) -> AsyncIterator[None]:
        require_key(name=name)
        async with in_process_lock(self._locks[name], name, wait_seconds):
            yield


def _approval_json(request: ApprovalRequest) -> str:
    require_aware(
        created_at=request.created_at,
        expires_at=request.expires_at,
        decided_at=request.decided_at,
    )
    in_utc = request.model_copy(
        update={
            "created_at": as_utc(request.created_at),
            "expires_at": as_utc(request.expires_at),
            "decided_at": None if request.decided_at is None else as_utc(request.decided_at),
        }
    )
    return encode_json(in_utc.model_dump(mode="json"), what="approval request")


def _newest_order(request: ApprovalRequest) -> tuple[datetime, str]:
    """Sort key matching PostgresStore: creation time, then request id in byte order."""
    return (request.created_at, request.request_id)


def _times_of(log: dict[str, tuple[str, datetime]], address: str) -> list[datetime]:
    address = address.lower()
    require_key(address=address)
    return [sent_at for to, sent_at in log.values() if to == address]


def _reserve(
    log: dict[str, tuple[str, datetime]],
    key: str,
    address: str,
    at: datetime,
    since: datetime,
    limit: int,
) -> bool:
    require_key(key=key)
    require_aware(at=at, since=since)
    recent = [sent_at for sent_at in _times_of(log, address) if sent_at > since]
    if key not in log and len(recent) < limit:
        log[key] = (address.lower(), as_utc(at))
    return key in log
