"""The application store on PostgreSQL (psycopg 3, async).

It backs the exactly-once guarantees of DESIGN.md section 5.3, so every write that can
race is a single atomic statement or a short READ COMMITTED transaction. Driver errors
become ``TransientError`` (``OperationalError``: connection loss, pool timeout, deadlock,
server shutdown) or ``PermanentError`` (exceeded program limits and any other
``psycopg.Error``).

Models are stored as JSON (``model_dump(mode="json")``) and rebuilt with
``model_validate``. Each value has one home: indexed columns hold their fields and the
``payload`` column holds the rest.

Ledger results hold only str, int, bool, None, and lists and dicts of those: jsonb hands
large floats back as integers, so a float would not read back as it was written.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, LiteralString

import psycopg
from psycopg import AsyncConnection, AsyncCursor, IsolationLevel
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, ValidationError

from assistant.domain.models import (
    ApprovalRequest,
    ApprovalStatus,
    AuditEntry,
    LedgerEntry,
    LedgerState,
    TimeSlot,
)
from assistant.ports import LOCK_WAIT_SECONDS, PermanentError, Store, TransientError
from assistant.store.connection import BoundedConnection, answer_limit, bounded_conninfo

type Pool = AsyncConnectionPool[AsyncConnection[Any]]

_CURSOR_KEY = "gmail_history_cursor"
_FIRST_TIME_PREFIX = "first_time:"  # keeps these names apart from the cursor in kv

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

# SQLSTATE class of exceeded limits, such as an index row that is too large.
_PROGRAM_LIMIT_CLASS = "54"

# Seconds of growing pauses after which the pool stops retrying a lost connection by itself
# and starts afresh with the next caller. Short, so that recovery follows the server's.
_RECONNECT_TIMEOUT = 10.0

# LIMIT and OFFSET take a bigint.
_BIGINT_MAX = 2**63 - 1

# ---------------------------------------------------------------------------- SQL

# One statement, so concurrent writers serialise on the row. The CASE guards the casts:
# PostgreSQL does not promise to evaluate AND left to right. numeric fits 64-bit ids.
_SET_CURSOR = """
INSERT INTO kv (key, value) VALUES (%(key)s, %(value)s)
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
WHERE CASE
    WHEN kv.value ~ '^[0-9]+$' AND EXCLUDED.value ~ '^[0-9]+$'
        THEN EXCLUDED.value::numeric > kv.value::numeric
    ELSE true
END
"""

# The update changes nothing: it only makes the statement return the row that is there.
_KEEP_FIRST_TIME = """
INSERT INTO kv (key, value) VALUES (%(key)s, %(value)s)
ON CONFLICT (key) DO UPDATE SET value = kv.value
RETURNING value
"""

_SELECT_LEDGER = """
SELECT kind, result, completed_at IS NOT NULL AS done FROM ledger WHERE key = %(key)s
"""

# Only the first completion writes. The existence check reads the snapshot taken before
# the update, which holds the row: ledger_begin committed it before this call.
_COMPLETE_LEDGER = """
WITH completed AS (
    UPDATE ledger SET result = %(result)s::jsonb, completed_at = now()
    WHERE key = %(key)s AND completed_at IS NULL
)
SELECT EXISTS (SELECT 1 FROM ledger WHERE key = %(key)s) AS known
"""

_APPROVAL_COLUMNS = (
    "request_id",
    "token",
    "message_id",
    "workflow_id",
    "approval_thread_id",
    "status",
    "created_at",
    "expires_at",
    "decided_at",
)

# Saving is an insert, then an update when the insert met a conflict. Not one upsert:
# ON CONFLICT (request_id) DO UPDATE arbitrates on request_id only, so two saves of one
# new request that start together can fail on the token's unique index. DO NOTHING with
# no target waits on, then absorbs, a conflict on any unique index.
_INSERT_APPROVAL = """
INSERT INTO approvals (
    request_id, token, message_id, workflow_id, approval_thread_id,
    status, payload, created_at, expires_at, decided_at
) VALUES (
    %(request_id)s, %(token)s, %(message_id)s, %(workflow_id)s, %(approval_thread_id)s,
    %(status)s, %(payload)s::jsonb, %(created_at)s, %(expires_at)s, %(decided_at)s
)
ON CONFLICT DO NOTHING
RETURNING request_id
"""

# A decided request is never changed, and a save without a thread keeps the known one,
# so replies to the approval email still reach the request. When no row has this id,
# the insert's conflict was on the token alone: it belongs to another request.
_UPDATE_APPROVAL = """
WITH updated AS (
    UPDATE approvals SET
        token = %(token)s,
        message_id = %(message_id)s,
        workflow_id = %(workflow_id)s,
        approval_thread_id = COALESCE(%(approval_thread_id)s, approval_thread_id),
        status = %(status)s,
        payload = %(payload)s::jsonb,
        created_at = %(created_at)s,
        expires_at = %(expires_at)s,
        decided_at = %(decided_at)s
    WHERE request_id = %(request_id)s AND status = 'pending'
)
SELECT EXISTS (SELECT 1 FROM approvals WHERE request_id = %(request_id)s) AS known
"""

_SELECT_APPROVALS = """
SELECT request_id, token, message_id, workflow_id, approval_thread_id,
       status, payload, created_at, expires_at, decided_at
FROM approvals
"""

_NEWEST_APPROVALS_FIRST = " ORDER BY created_at DESC, request_id DESC"

# Only a pending request takes a decision; concurrent deciders re-check the status on
# the row they wait for, so exactly one of them wins.
_DECIDE_APPROVAL = """
WITH decided AS (
    UPDATE approvals SET status = %(status)s, decided_at = %(decided_at)s
    WHERE request_id = %(request_id)s AND status = 'pending'
)
SELECT EXISTS (SELECT 1 FROM approvals WHERE request_id = %(request_id)s) AS known
"""

_AUDIT_COLUMNS = ("message_id", "outcome", "received_at", "updated_at")

# An older write never replaces a newer entry: a timed-out activity attempt can still
# write after the attempt that replaced it.
_UPSERT_AUDIT = """
INSERT INTO audit (message_id, payload, outcome, received_at, updated_at)
VALUES (%(message_id)s, %(payload)s::jsonb, %(outcome)s, %(received_at)s, %(updated_at)s)
ON CONFLICT (message_id) DO UPDATE SET
    payload = EXCLUDED.payload,
    outcome = EXCLUDED.outcome,
    received_at = EXCLUDED.received_at,
    updated_at = EXCLUDED.updated_at
WHERE EXCLUDED.updated_at >= audit.updated_at
"""

_SELECT_AUDIT = "SELECT message_id, payload, outcome, received_at, updated_at FROM audit"

_RECORD_AUTO_REPLY = """
INSERT INTO auto_reply_log (key, address, sent_at) VALUES (%(key)s, %(address)s, %(at)s)
ON CONFLICT (key) DO NOTHING
"""

_COUNT_AUTO_REPLIES = """
SELECT count(*) AS replies FROM auto_reply_log
WHERE address = %(address)s AND sent_at > %(since)s
"""

# Held to the end of the transaction, so reservations for one address run one by one: the
# count of the next one sees the row of the one before. The key is a 64-bit hash of a name.
_LOCK_NAME = "SELECT pg_advisory_xact_lock(hashtextextended(%(name)s, 0))"

_RESERVE_AUTO_REPLY = """
WITH reserved AS (
    INSERT INTO auto_reply_log (key, address, sent_at)
    SELECT %(key)s, %(address)s, %(at)s
    WHERE (
        SELECT count(*) FROM auto_reply_log
        WHERE address = %(address)s AND sent_at > %(since)s
    ) < %(limit)s
    ON CONFLICT (key) DO NOTHING
    RETURNING key
)
SELECT EXISTS (SELECT 1 FROM reserved)
    OR EXISTS (SELECT 1 FROM auto_reply_log WHERE key = %(key)s) AS reserved
"""

_RESERVE_NOTICE = _RESERVE_AUTO_REPLY.replace("auto_reply_log", "notice_log")

_HOLD_SLOT = """
INSERT INTO slot_holds (message_id, start_at, end_at, held_until)
VALUES (%(message_id)s, %(start)s, %(end)s, %(until)s)
ON CONFLICT (message_id) DO UPDATE SET
    start_at = EXCLUDED.start_at,
    end_at = EXCLUDED.end_at,
    held_until = EXCLUDED.held_until
"""

_HELD_SLOTS = """
SELECT message_id, start_at, end_at FROM slot_holds
WHERE held_until > %(now)s
AND NOT EXISTS (SELECT 1 FROM approvals WHERE approvals.message_id = slot_holds.message_id)
"""

_TRY_LOCK_NAME = "SELECT pg_try_advisory_xact_lock(hashtextextended(%(name)s, 0))"

# Seconds between two tries for a lock another process holds. Trying, rather than waiting in the
# server, keeps the wait independent of the statement and answer limits of the connection.
_LOCK_POLL_SECONDS = 0.1

# ---------------------------------------------------------------- rules shared with MemoryStore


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


def database_error(exc: psycopg.Error, operation: str) -> TransientError | PermanentError:
    """Classify a driver error: OperationalError is transient, anything else permanent.

    Exceeded program limits are permanent too, although the driver calls them operational:
    the same statement fails the same way on every retry.

    The message keeps the primary text only. The DETAIL part can quote row values, such
    as an approval token, so raise the result ``from None`` to keep it out of logs too.
    """
    primary = exc.diag.message_primary or str(exc).partition("\n")[0]
    message = f"{operation} failed: {type(exc).__name__}: {primary}"
    over_limit = (exc.sqlstate or "").startswith(_PROGRAM_LIMIT_CLASS)
    if isinstance(exc, psycopg.OperationalError) and not over_limit:
        return TransientError(message)
    return PermanentError(message)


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


def as_utc(moment: datetime) -> datetime:
    """The instant in UTC: how both stores hand back the times they keep in columns.

    A timestamptz keeps no zone, so the caller's zone cannot come back; UTC rather than
    the session's zone keeps the answer the same whatever the server is configured with.
    """
    return moment.astimezone(UTC)


def auto_reply_key(address: str, at: datetime) -> str:
    """The name of a reply recorded without one: the same address and instant is the same reply."""
    return f"{address} {as_utc(at).isoformat()}"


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


# ---------------------------------------------------------------------------- store


async def create_pool(
    dsn: str,
    *,
    min_size: int = 1,
    max_size: int = 5,
    timeout: float = 5.0,  # noqa: ASYNC109 (a pool setting: how long a caller waits for a connection)
    statement_timeout: float = 3.0,
) -> Pool:
    """Open a connection pool for the store, waiting until ``min_size`` connections exist.

    No wait is unlimited, so a server that stops answering costs a caller seconds:

    - ``timeout`` bounds the wait for ``min_size`` connections here and, later, each wait
      for a free connection. Five seconds is far more than connecting takes, and short
      enough that a page or an activity reports the outage instead of appearing stuck.
    - ``statement_timeout`` bounds each statement on the server, and its answer one second
      later on the client (see ``connection``). The store's statements take milliseconds;
      three seconds leaves room for a lock held by another worker.

    A statement timeout in the DSN's own ``options`` wins on the server.

    Every connection is checked before it is handed out, so one the server dropped is
    replaced instead of failing the next query. Every connection runs READ COMMITTED
    whatever the server's default: a stricter level answers the losers of a race with an
    error.
    """

    async def configure(conn: AsyncConnection[Any]) -> None:
        if isinstance(conn, BoundedConnection):
            conn.answer_limit = answer_limit(statement_timeout)
        await conn.set_isolation_level(IsolationLevel.READ_COMMITTED)

    try:
        pool: Pool = AsyncConnectionPool(
            bounded_conninfo(dsn, statement_timeout=statement_timeout, connect_timeout=timeout),
            connection_class=BoundedConnection,
            min_size=min_size,
            max_size=max_size,
            timeout=timeout,
            reconnect_timeout=_RECONNECT_TIMEOUT,
            open=False,
            configure=configure,
            check=AsyncConnectionPool.check_connection,
        )
        await pool.open(wait=True, timeout=timeout)
    except psycopg.Error as exc:
        raise database_error(exc, "create_pool") from None
    return pool


class PostgresStore(Store):
    """``Store`` on a psycopg connection pool (see ``create_pool``)."""

    def __init__(self, pool: Pool) -> None:
        self._pool = pool
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    # ------------------------------------------------------------------ cursor

    async def get_cursor(self) -> str | None:
        row = await self._fetch_one(
            "get_cursor", "SELECT value FROM kv WHERE key = %(key)s", {"key": _CURSOR_KEY}
        )
        return None if row is None else str(row["value"])

    async def set_cursor(self, cursor: str) -> None:
        await self._execute("set_cursor", _SET_CURSOR, {"key": _CURSOR_KEY, "value": cursor})

    # ------------------------------------------------------------------ first times

    async def first_time(self, name: str, at: datetime) -> datetime:
        require_key(name=name)
        require_aware(at=at)
        key = _FIRST_TIME_PREFIX + name
        row = await self._fetch_one(  # nearly always there already: then nothing is written
            "first_time", "SELECT value FROM kv WHERE key = %(key)s", {"key": key}
        ) or await self._fetch_one(
            "first_time", _KEEP_FIRST_TIME, {"key": key, "value": as_utc(at).isoformat()}
        )
        assert row is not None  # the statement always returns one
        return datetime.fromisoformat(row["value"])

    # ------------------------------------------------------------------ processed messages

    async def mark_processed(self, message_id: str) -> bool:
        require_key(message_id=message_id)
        row = await self._fetch_one(
            "mark_processed",
            "INSERT INTO processed_messages (message_id) VALUES (%(id)s)"
            " ON CONFLICT (message_id) DO NOTHING RETURNING message_id",
            {"id": message_id},
        )
        return row is not None

    # ------------------------------------------------------------------ side-effect ledger

    async def ledger_begin(self, key: str, kind: str) -> LedgerEntry:
        require_key(key=key)
        # Insert, then select, as two statements: when the insert waits on another
        # caller's uncommitted row and that row commits, only a statement started
        # afterwards can see it. One CTE statement would not.
        async with self._read_committed("ledger_begin") as cursor:
            await cursor.execute(
                "INSERT INTO ledger (key, kind) VALUES (%(key)s, %(kind)s)"
                " ON CONFLICT (key) DO NOTHING RETURNING key",
                {"key": key, "kind": kind},
            )
            if await cursor.fetchone() is not None:
                return LedgerEntry(key=key, kind=kind, state=LedgerState.NEW)
            await cursor.execute(_SELECT_LEDGER, {"key": key})
            row = await cursor.fetchone()
        if row is None:  # only if the row were deleted in between: nothing deletes them
            raise TransientError(f"ledger_begin: intent for {key!r} vanished; retry")
        return _ledger_entry(key, row)

    async def ledger_complete(self, key: str, result: dict[str, Any]) -> None:
        require_key(key=key)
        text = encode_ledger_result(result)
        row = await self._fetch_one(
            "ledger_complete", _COMPLETE_LEDGER, {"key": key, "result": text}
        )
        if row is None or not row["known"]:
            raise PermanentError(f"ledger_complete: no intent recorded for {key!r}")

    async def ledger_get(self, key: str) -> LedgerEntry | None:
        require_key(key=key)
        row = await self._fetch_one("ledger_get", _SELECT_LEDGER, {"key": key})
        return None if row is None else _ledger_entry(key, row)

    # ------------------------------------------------------------------ approvals

    async def save_approval(self, request: ApprovalRequest) -> None:
        require_aware(
            created_at=request.created_at,
            expires_at=request.expires_at,
            decided_at=request.decided_at,
        )
        require_key(
            request_id=request.request_id,
            token=request.token,
            message_id=request.message_id,
            approval_thread_id=request.approval_thread_id,
        )
        payload = request.model_dump(mode="json", exclude=set(_APPROVAL_COLUMNS))
        params = {name: getattr(request, name) for name in _APPROVAL_COLUMNS}
        params["status"] = request.status.value
        params["payload"] = encode_json(payload, what="approval request")
        async with self._read_committed("save_approval") as cursor:
            await cursor.execute(_INSERT_APPROVAL, params)
            if await cursor.fetchone() is not None:
                return
            await cursor.execute(_UPDATE_APPROVAL, params)
            row = await cursor.fetchone()
        if row is None or not row["known"]:
            raise PermanentError("save_approval: the token belongs to another request")

    async def get_approval(self, request_id: str) -> ApprovalRequest | None:
        require_key(request_id=request_id)
        return await self._approval("get_approval", " WHERE request_id = %(value)s", request_id)

    async def get_approval_by_token(self, token: str) -> ApprovalRequest | None:
        require_key(token=token)
        return await self._approval("get_approval_by_token", " WHERE token = %(value)s", token)

    async def get_approval_by_thread(self, thread_id: str) -> ApprovalRequest | None:
        require_key(thread_id=thread_id)
        return await self._approval(
            "get_approval_by_thread",
            " WHERE approval_thread_id = %(value)s" + _NEWEST_APPROVALS_FIRST + " LIMIT 1",
            thread_id,
        )

    async def set_approval_thread(self, request_id: str, thread_id: str) -> None:
        require_key(request_id=request_id, thread_id=thread_id)
        row = await self._fetch_one(
            "set_approval_thread",
            "UPDATE approvals SET approval_thread_id = %(thread_id)s"
            " WHERE request_id = %(request_id)s RETURNING request_id",
            {"request_id": request_id, "thread_id": thread_id},
        )
        if row is None:
            raise PermanentError(f"set_approval_thread: unknown request {request_id!r}")

    async def set_approval_status(
        self, request_id: str, status: ApprovalStatus, decided_at: datetime | None
    ) -> None:
        if status is ApprovalStatus.PENDING:
            raise PermanentError("set_approval_status: pending is not a decision")
        require_key(request_id=request_id)
        require_aware(decided_at=decided_at)
        row = await self._fetch_one(
            "set_approval_status",
            _DECIDE_APPROVAL,
            {"request_id": request_id, "status": status.value, "decided_at": decided_at},
        )
        if row is None or not row["known"]:
            raise PermanentError(f"set_approval_status: unknown request {request_id!r}")

    async def list_approvals(
        self, status: ApprovalStatus | None = None, limit: int | None = None
    ) -> list[ApprovalRequest]:
        require_page("list_approvals", limit=limit)
        where = "" if status is None else " WHERE status = %(status)s"
        rows = await self._fetch_all(
            "list_approvals",
            _SELECT_APPROVALS + where + _NEWEST_APPROVALS_FIRST + " LIMIT %(limit)s",
            {"status": status and status.value, "limit": limit},  # LIMIT NULL is no limit
        )
        return [_approval_from_row(row) for row in rows]

    async def _approval(self, operation: str, where: str, value: str) -> ApprovalRequest | None:
        row = await self._fetch_one(operation, _SELECT_APPROVALS + where, {"value": value})
        return None if row is None else _approval_from_row(row)

    # ------------------------------------------------------------------ audit

    async def upsert_audit(self, entry: AuditEntry) -> None:
        require_key(message_id=entry.message_id, thread_id=entry.thread_id)
        require_aware(received_at=entry.received_at, updated_at=entry.updated_at)
        payload = entry.model_dump(mode="json", exclude=set(_AUDIT_COLUMNS))
        params = {name: getattr(entry, name) for name in _AUDIT_COLUMNS}
        params["outcome"] = entry.outcome.value
        params["payload"] = encode_json(payload, what="audit entry")
        await self._execute("upsert_audit", _UPSERT_AUDIT, params)

    async def get_audit(self, message_id: str) -> AuditEntry | None:
        require_key(message_id=message_id)
        row = await self._fetch_one(
            "get_audit", _SELECT_AUDIT + " WHERE message_id = %(id)s", {"id": message_id}
        )
        return None if row is None else _audit_from_row(row)

    async def list_audit(self, limit: int = 100, offset: int = 0) -> list[AuditEntry]:
        require_page("list_audit", limit=limit, offset=offset)
        rows = await self._fetch_all(
            "list_audit",
            _SELECT_AUDIT
            + " ORDER BY updated_at DESC, message_id DESC LIMIT %(limit)s OFFSET %(offset)s",
            {"limit": limit, "offset": offset},
        )
        return [_audit_from_row(row) for row in rows]

    # ------------------------------------------------------------------ automatic replies

    async def last_auto_reply_at(self, address: str) -> datetime | None:
        address = address.lower()
        require_key(address=address)
        row = await self._fetch_one(
            "last_auto_reply_at",
            "SELECT max(sent_at) AS last_at FROM auto_reply_log WHERE address = %(address)s",
            {"address": address},
        )
        last_at: datetime | None = row["last_at"] if row else None  # timestamptz: aware
        return None if last_at is None else as_utc(last_at)

    async def record_auto_reply(self, address: str, at: datetime) -> None:
        address = address.lower()
        require_key(address=address)
        require_aware(at=at)
        params = {"key": auto_reply_key(address, at), "address": address, "at": at}
        await self._execute("record_auto_reply", _RECORD_AUTO_REPLY, params)

    async def count_auto_replies(self, address: str, since: datetime) -> int:
        address = address.lower()
        require_key(address=address)
        require_aware(since=since)
        row = await self._fetch_one(
            "count_auto_replies", _COUNT_AUTO_REPLIES, {"address": address, "since": since}
        )
        return int(row["replies"]) if row else 0

    async def reserve_auto_reply(
        self, key: str, address: str, at: datetime, *, since: datetime, limit: int
    ) -> bool:
        return await self._reserve(
            "auto_reply", _RESERVE_AUTO_REPLY, key, address, at, since, limit
        )

    async def reserve_notice(
        self, key: str, address: str, at: datetime, *, since: datetime, limit: int
    ) -> bool:
        return await self._reserve("notice", _RESERVE_NOTICE, key, address, at, since, limit)

    async def _reserve(
        self,
        name: str,
        query: LiteralString,
        key: str,
        address: str,
        at: datetime,
        since: datetime,
        limit: int,
    ) -> bool:
        address = address.lower()
        require_key(key=key, address=address)
        require_aware(at=at, since=since)
        params = {"key": key, "address": address, "at": at, "since": since, "limit": limit}
        async with self._read_committed(f"reserve_{name}") as cursor:
            await cursor.execute(_LOCK_NAME, {"name": f"{name}:{address}"})
            await cursor.execute(query, params)
            row = await cursor.fetchone()
        return row is not None and bool(row["reserved"])

    # ------------------------------------------------------------------ held times

    async def hold_slot(self, message_id: str, slot: TimeSlot, until: datetime) -> None:
        require_key(message_id=message_id)
        require_aware(start=slot.start, end=slot.end, until=until)
        params = {"message_id": message_id, "start": slot.start, "end": slot.end, "until": until}
        await self._execute("hold_slot", _HOLD_SLOT, params)

    async def held_slots(self, now: datetime) -> dict[str, TimeSlot]:
        require_aware(now=now)
        rows = await self._fetch_all("held_slots", _HELD_SLOTS, {"now": now})
        return {
            row["message_id"]: TimeSlot(start=as_utc(row["start_at"]), end=as_utc(row["end_at"]))
            for row in rows
        }

    # ------------------------------------------------------------------ lock

    @asynccontextmanager
    async def lock(
        self, name: str, *, wait_seconds: float = LOCK_WAIT_SECONDS
    ) -> AsyncIterator[None]:
        """An advisory lock held by an open transaction: PostgreSQL releases it when the
        transaction ends or the connection is lost, so a crashed holder leaves nothing behind.

        Callers of this store queue in the process first. Only one of them then waits on a
        connection, so waiting callers cannot use up the pool the holder needs as well.
        """
        require_key(name=name)
        deadline = time.monotonic() + wait_seconds
        async with (
            in_process_lock(self._locks[name], name, wait_seconds),
            self._connection("lock") as conn,
            conn.transaction(),
        ):
            while not await self._try_lock(conn, name):
                if time.monotonic() >= deadline:
                    raise lock_busy(name)
                await asyncio.sleep(_LOCK_POLL_SECONDS)
            yield

    async def _try_lock(self, conn: AsyncConnection[Any], name: str) -> bool:
        row = await (await conn.execute(_TRY_LOCK_NAME, {"name": name})).fetchone()
        return row is not None and bool(row[0])

    # ------------------------------------------------------------------ plumbing

    @asynccontextmanager
    async def _connection(self, operation: str) -> AsyncIterator[AsyncConnection[Any]]:
        """A pooled connection; the transaction commits when the block exits cleanly."""
        try:
            async with self._pool.connection() as conn:
                yield conn
        except psycopg.Error as exc:
            raise database_error(exc, operation) from None
        except UnicodeEncodeError:  # psycopg cannot send an unpaired surrogate as UTF-8
            raise PermanentError(
                f"{operation} failed: text contains an unpaired surrogate"
            ) from None

    @asynccontextmanager
    async def _read_committed(self, operation: str) -> AsyncIterator[AsyncCursor[dict[str, Any]]]:
        """A cursor in one READ COMMITTED transaction, whatever the server's default.

        Each statement then sees every row committed before it started, also rows a
        previous statement of the same transaction had to wait for.
        """
        async with (
            self._connection(operation) as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cursor,
        ):
            await cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            yield cursor

    async def _execute(self, operation: str, query: str, params: dict[str, Any]) -> None:
        async with self._connection(operation) as conn:
            await conn.execute(query, params)

    async def _fetch_one(
        self, operation: str, query: str, params: dict[str, Any]
    ) -> dict[str, Any] | None:
        async with (
            self._connection(operation) as conn,
            conn.cursor(row_factory=dict_row) as cursor,
        ):
            await cursor.execute(query, params)
            return await cursor.fetchone()

    async def _fetch_all(
        self, operation: str, query: str, params: dict[str, Any]
    ) -> list[dict[str, Any]]:
        async with (
            self._connection(operation) as conn,
            conn.cursor(row_factory=dict_row) as cursor,
        ):
            await cursor.execute(query, params)
            return await cursor.fetchall()


# ---------------------------------------------------------------------------- rows to models


def _rebuild[M: BaseModel](model: type[M], data: dict[str, Any]) -> M:
    """Validate a stored row. One the model no longer accepts cannot be fixed by a retry.

    The message names the failing fields only: pydantic's own message quotes values.
    """
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        fields = ", ".join(".".join(str(part) for part in error["loc"]) for error in exc.errors())
        raise PermanentError(f"stored {model.__name__} is invalid: {fields}") from None


def _ledger_entry(key: str, row: dict[str, Any]) -> LedgerEntry:
    state = LedgerState.DONE if row["done"] else LedgerState.IN_FLIGHT
    return _rebuild(
        LedgerEntry, {"key": key, "kind": row["kind"], "state": state, "result": row["result"]}
    )


def _approval_from_row(row: dict[str, Any]) -> ApprovalRequest:
    return _rebuild(ApprovalRequest, {**row["payload"], **_columns(row, _APPROVAL_COLUMNS)})


def _audit_from_row(row: dict[str, Any]) -> AuditEntry:
    return _rebuild(AuditEntry, {**row["payload"], **_columns(row, _AUDIT_COLUMNS)})


def _columns(row: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    """The named column values, times in UTC."""
    return {
        name: as_utc(row[name]) if isinstance(row[name], datetime) else row[name] for name in names
    }
