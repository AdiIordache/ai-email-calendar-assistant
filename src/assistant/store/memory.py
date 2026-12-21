"""The application store in memory, for workflow and unit tests in other slices.

Same protocol and semantics as ``PostgresStore``: one behavioural test suite runs against
both. No method awaits, so each runs to completion without interleaving; that makes the
store safe for concurrent tasks on one event loop (it is not meant for threads).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from assistant.domain.models import LedgerEntry, LedgerState
from assistant.ports import PermanentError, Store
from assistant.store.postgres import encode_json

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
