"""The application store in memory, for workflow and unit tests in other slices.

Same protocol and semantics as ``PostgresStore``: one behavioural test suite runs against
both. No method awaits, so each runs to completion without interleaving; that makes the
store safe for concurrent tasks on one event loop (it is not meant for threads).
"""

from __future__ import annotations

import re

from assistant.ports import Store

_DIGITS = re.compile(r"[0-9]+")


class MemoryStore(Store):
    """``Store`` held in process memory."""

    def __init__(self) -> None:
        self._cursor: str | None = None
        self._processed: set[str] = set()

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
