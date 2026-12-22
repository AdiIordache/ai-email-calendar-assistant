"""What the application's state accepts, and how it is handed back: the rules both stores share.

Most are PostgreSQL's limits, checked before a value reaches a store, so that ``PostgresStore``
and ``MemoryStore`` accept and refuse the same values with the same errors. The rest is the
lock both take inside one process. No driver and no connection here: code that only needs a rule
does not import the PostgreSQL adapter.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from assistant.ports import PermanentError, TransientError

# Characters PostgreSQL cannot hold in text or jsonb.
_UNSTORABLE = re.compile(r"[\x00\ud800-\udfff]")

# Instants a timestamptz column hands back as a datetime. PostgreSQL stores instants far
# outside them, but psycopg cannot read those into a datetime, so one such row would break
# every read and listing that includes it. The day of margin covers any session zone.
_EARLIEST = datetime(1, 1, 2, tzinfo=UTC)
_LATEST = datetime(9999, 12, 30, tzinfo=UTC)

# Longest key, address, id or token, in UTF-8 bytes. PostgreSQL refuses to index a text
# above about 2700 bytes, and an index row here holds at most two such texts.
_KEY_BYTES_MAX = 1000

# LIMIT and OFFSET take a bigint.
_BIGINT_MAX = 2**63 - 1


@asynccontextmanager
async def in_process_lock(
    lock: asyncio.Lock, name: str, wait_seconds: float
) -> AsyncIterator[None]:
    """``lock`` for the block; ``TransientError`` when it does not come free in time."""
    try:
        async with asyncio.timeout(wait_seconds):
            await lock.acquire()
    except TimeoutError:
        raise lock_busy(name) from None
    try:
        yield
    finally:
        lock.release()


def lock_busy(name: str) -> TransientError:
    """The error of both stores for a lock that did not come free in time."""
    return TransientError(f"lock {name!r} is busy: another step holds it")


def encode_json(value: object, *, what: str) -> str:
    """``value`` as JSON text a jsonb column accepts; ``PermanentError`` otherwise.

    Refuses what is not JSON (datetimes, sets, NaN, infinities, non-string keys other than
    numbers and booleans) and strings PostgreSQL cannot store (NUL, unpaired surrogates).
    ``MemoryStore`` uses the same rule, so both stores accept and refuse the same values.
    """
    try:
        text = json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise PermanentError(f"{what} is not valid JSON: {exc}") from None
    if _has_unstorable_text(value):
        raise PermanentError(f"{what} contains a NUL character or an unpaired surrogate")
    return text


def encode_ledger_result(result: dict[str, Any]) -> str:
    """A ledger result as JSON text; ``PermanentError`` if it is not JSON or holds a float."""
    text = encode_json(result, what="ledger result")
    if _has_float(result):
        raise PermanentError("ledger result holds a float: store a string or an integer")
    return text


def require_text(**texts: str) -> None:
    """Refuse text PostgreSQL cannot store, as it would: NUL and unpaired surrogates."""
    for name, text in texts.items():
        if _UNSTORABLE.search(text) is not None:
            raise PermanentError(f"{name} contains a NUL character or an unpaired surrogate")


def require_key(**texts: str | None) -> None:
    """Refuse a key, address, id or token that PostgreSQL cannot store or may not index."""
    for name, text in texts.items():
        if text is None:
            continue
        require_text(**{name: text})
        if len(text.encode()) > _KEY_BYTES_MAX:
            raise PermanentError(f"{name} is longer than {_KEY_BYTES_MAX} bytes")


def require_aware(**moments: datetime | None) -> None:
    """Refuse naive datetimes (PostgreSQL would silently read them in the session's zone)
    and instants a timestamptz cannot hand back as a datetime (see ``_EARLIEST``).
    """
    for name, moment in moments.items():
        if moment is None:
            continue
        if moment.utcoffset() is None:
            raise PermanentError(f"{name} must be timezone-aware")
        if not _EARLIEST <= moment <= _LATEST:
            raise PermanentError(f"{name} is outside the years 1 to 9999 in UTC")


def require_page(operation: str, *, limit: int | None, offset: int = 0) -> None:
    """Refuse page bounds a LIMIT or OFFSET cannot take. ``limit=None`` is no limit."""
    if any(not 0 <= bound <= _BIGINT_MAX for bound in (limit or 0, offset)):
        raise PermanentError(f"{operation}: page bounds must be between 0 and 2**63 - 1")


def storable_time(moment: datetime, fallback: datetime) -> datetime:
    """``moment``, or ``fallback`` when a timestamptz cannot hand it back: without a time from
    Gmail it is the sender's Date header, and a nonsense date there must not cost the message its
    audit entry."""
    try:
        require_aware(moment=moment)
    except PermanentError:
        return fallback
    return moment


def as_utc(moment: datetime) -> datetime:
    """The instant in UTC: how both stores hand back the times they keep in columns.

    A timestamptz keeps no zone, so the caller's zone cannot come back; UTC rather than
    the session's zone keeps the answer the same whatever the server is configured with.
    """
    return moment.astimezone(UTC)


def _has_unstorable_text(value: object) -> bool:
    if isinstance(value, str):
        return _UNSTORABLE.search(value) is not None
    if isinstance(value, dict):
        return any(_has_unstorable_text(k) or _has_unstorable_text(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(_has_unstorable_text(item) for item in value)
    return False


def _has_float(value: object) -> bool:
    if isinstance(value, dict):
        return any(_has_float(k) or _has_float(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(_has_float(item) for item in value)
    return isinstance(value, float)
