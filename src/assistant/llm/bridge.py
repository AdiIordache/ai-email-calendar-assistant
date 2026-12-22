"""Development-only LLMClient: queue each request in PostgreSQL and wait for an answer.

Instead of calling a paid API, ``complete`` stores the request in ``llm_bridge_requests`` and
polls until a person or another program answers it (``scripts/llm_bridge.py``). The row id is the
SHA-256 of the canonical request JSON, so a retried activity re-uses its row, and an answer
given earlier, instead of queueing a duplicate. Answers are validated against the Pydantic
model named by the request's schema before they are stored and again before they are returned.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from assistant.domain.models import LLMRequest, LLMResponse, ModelUsage
from assistant.llm.answers import validate_response
from assistant.llm.errors import provider_text
from assistant.ports import PermanentError, TransientError

PROVIDER = "bridge"
STATUS_PENDING = "pending"
STATUS_ANSWERED = "answered"
# How long one call waits for a hand-written answer. The time limit of a model step
# (``workflows.activities``) is computed from it.
ANSWER_TIMEOUT_SECONDS = 1800.0

type Connection = psycopg.AsyncConnection[Any]


def request_id(request: LLMRequest) -> str:
    """SHA-256 of the canonical JSON of the whole request."""
    canonical = json.dumps(
        request.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class BridgeLLMClient:
    """Answers come from the queue table; ``on_wait`` runs at every poll (an activity heartbeat).

    ``poll_interval`` and ``timeout`` are in seconds. A request that times out stays queued, so
    a retry finds an answer given meanwhile.
    """

    def __init__(
        self,
        dsn: str,
        *,
        poll_interval: float = 2.0,
        timeout: float = ANSWER_TIMEOUT_SECONDS,
        on_wait: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._dsn = dsn
        self._poll_interval = poll_interval
        self._timeout = timeout
        self._on_wait = on_wait
        self._clock = clock
        self._sleep = sleep

    async def complete(self, request: LLMRequest) -> LLMResponse:
        rid = request_id(request)
        started = self._clock()
        with _database_errors():
            async with await psycopg.AsyncConnection.connect(self._dsn, autocommit=True) as conn:
                await _enqueue(conn, rid, request)
                while (answer := await _take_answer(conn, rid, request.schema_name)) is None:
                    if self._clock() - started >= self._timeout:
                        raise TransientError(
                            f"{PROVIDER}: no answer to request {rid} within {self._timeout:g} s"
                        )
                    if self._on_wait is not None:
                        self._on_wait()
                    await self._sleep(self._poll_interval)
        data, model = answer
        return LLMResponse(
            data=data,
            usage=ModelUsage(
                purpose=request.purpose,
                provider=PROVIDER,
                model=model,
                prompt_version=request.prompt_version,
                latency_ms=round((self._clock() - started) * 1000),
            ),
        )


@dataclass(frozen=True)
class PendingRequest:
    """A queued request as a person or program needs it to write the answer."""

    id: str
    request: LLMRequest
    error: str | None

    def to_json(self) -> dict[str, Any]:
        """The content of the file ``scripts/llm_bridge.py`` writes for this request."""
        exported: dict[str, Any] = {
            "id": self.id,
            "purpose": self.request.purpose,
            "schema_name": self.request.schema_name,
            "system": self.request.system,
            "user": self.request.user,
            "json_schema": self.request.json_schema,
        }
        if self.error:
            exported["error"] = self.error  # why an earlier answer was rejected
        return exported


async def list_pending(conn: Connection) -> list[PendingRequest]:
    """Every request still waiting for an answer, oldest first."""
    with _database_errors():
        cursor = await conn.execute(
            "SELECT id, request, error FROM llm_bridge_requests "
            "WHERE status = 'pending' ORDER BY created_at, id"
        )
        rows = await cursor.fetchall()
    return [
        PendingRequest(id=rid, request=LLMRequest.model_validate(request), error=error)
        for rid, request, error in rows
    ]


async def store_answer(conn: Connection, rid: str, data: dict[str, Any], *, model: str) -> None:
    """Validate ``data`` against the request's schema and store it as the answer.

    PermanentError for an unknown id, an answer that does not validate, or a request that is
    already answered (an answer may have been returned already, so it is never replaced).
    """
    with _database_errors():
        async with conn.transaction():
            cursor = await conn.execute(
                "SELECT schema_name, status FROM llm_bridge_requests WHERE id = %s FOR UPDATE",
                (rid,),
            )
            row = await cursor.fetchone()
            if row is None:
                raise PermanentError(f"{PROVIDER}: no request with id {rid}")
            schema_name, status = row
            if status == STATUS_ANSWERED:
                raise PermanentError(f"{PROVIDER}: request {rid} is already answered")
            answer = validate_response(schema_name, data)
            await conn.execute(
                "UPDATE llm_bridge_requests SET status = 'answered', response = %s, model = %s, "
                "error = NULL, answered_at = now() WHERE id = %s",
                (Jsonb(answer.model_dump(mode="json")), model, rid),
            )


async def count_by_status(conn: Connection) -> dict[str, int]:
    """Number of requests per status; both statuses are always present."""
    counts = {STATUS_PENDING: 0, STATUS_ANSWERED: 0}
    with _database_errors():
        cursor = await conn.execute(
            "SELECT status, count(*) FROM llm_bridge_requests GROUP BY status"
        )
        for status, count in await cursor.fetchall():
            counts[status] = count
    return counts


async def _enqueue(conn: Connection, rid: str, request: LLMRequest) -> None:
    await conn.execute(
        "INSERT INTO llm_bridge_requests (id, purpose, schema_name, request, status) "
        "VALUES (%s, %s, %s, %s, 'pending') ON CONFLICT (id) DO NOTHING",
        (rid, request.purpose, request.schema_name, Jsonb(request.model_dump(mode="json"))),
    )


async def _take_answer(
    conn: Connection, rid: str, schema_name: str
) -> tuple[dict[str, Any], str] | None:
    """The answer and the model that gave it, or None while there is no valid one. An invalid
    answer is removed and the request reopened with the reason."""
    cursor = await conn.execute(
        "SELECT status, response, model FROM llm_bridge_requests WHERE id = %s", (rid,)
    )
    row = await cursor.fetchone()
    if row is None:
        raise PermanentError(f"{PROVIDER}: request {rid} disappeared from the queue")
    status, response, model = row
    if status != STATUS_ANSWERED:
        return None
    try:
        if not isinstance(response, dict):
            raise PermanentError(f"{PROVIDER}: the stored answer is not a JSON object")
        answer = validate_response(schema_name, response)
    except PermanentError as exc:
        await conn.execute(
            "UPDATE llm_bridge_requests SET status = 'pending', response = NULL, model = NULL, "
            "answered_at = NULL, error = %s WHERE id = %s AND status = 'answered'",
            (str(exc), rid),
        )
        return None
    return answer.model_dump(mode="json"), model or "unknown"


@contextmanager
def _database_errors() -> Iterator[None]:
    """Map psycopg errors to the port's errors, using the primary message only."""
    try:
        yield
    except psycopg.errors.UndefinedTable as exc:
        raise PermanentError(
            f"{PROVIDER}: table llm_bridge_requests is missing; "
            "run the migrations (python -m assistant.store.migrate)"
        ) from exc
    except psycopg.OperationalError as exc:
        raise TransientError(f"{PROVIDER}: database unavailable: {_primary(exc)}") from exc
    except psycopg.Error as exc:
        raise PermanentError(f"{PROVIDER}: database error: {_primary(exc)}") from exc


def _primary(exc: psycopg.Error) -> str:
    return provider_text(exc.diag.message_primary or str(exc))
