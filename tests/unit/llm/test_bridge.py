"""The development bridge: model calls queued in PostgreSQL and answered by a person or agent."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import psycopg
import pytest

from assistant.domain.models import LLMRequest
from assistant.llm.bridge import (
    BridgeLLMClient,
    count_by_status,
    list_pending,
    request_id,
    store_answer,
)
from assistant.ports import PermanentError, TransientError
from tests.unit.llm import pg
from tests.unit.llm.builders import make_request

ANSWER = {"subject": "Re: Hello", "body": "Thank you.\nDana Weber"}


@pytest.fixture
async def dsn() -> AsyncIterator[str]:
    async with pg.schema_dsn() as value:
        yield value


class FakeTime:
    """A monotonic clock and a sleep that advances it; ``on_sleep`` runs at each sleep."""

    def __init__(self, on_sleep: Callable[[int], Awaitable[None]] | None = None) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []
        self._on_sleep = on_sleep

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self._on_sleep is not None:
            await self._on_sleep(len(self.sleeps))


def _client(dsn: str, time: FakeTime, **kwargs: Any) -> BridgeLLMClient:
    options: dict[str, Any] = {"poll_interval": 2.0, "timeout": 10.0} | kwargs
    return BridgeLLMClient(dsn, clock=time.clock, sleep=time.sleep, **options)


def _answer_on_first_sleep(
    dsn: str, request: LLMRequest, data: dict[str, Any] = ANSWER
) -> Callable[[int], Awaitable[None]]:
    """Plays the person who answers the queued request while the client waits."""

    async def answer(sleep_number: int) -> None:
        if sleep_number == 1:
            async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
                await store_answer(conn, request_id(request), data, model="human-reviewer")

    return answer


async def _row(dsn: str, rid: str) -> tuple[Any, ...] | None:
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        cursor = await conn.execute(
            "SELECT status, response, error, model, purpose, schema_name, request "
            "FROM llm_bridge_requests WHERE id = %s",
            (rid,),
        )
        return await cursor.fetchone()


def test_request_id_is_the_sha256_of_the_canonical_request() -> None:
    request = make_request()
    canonical = json.dumps(
        request.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert request_id(request) == hashlib.sha256(canonical.encode()).hexdigest()
    assert request_id(request) != request_id(make_request(user="something else"))


@pytest.mark.postgres
async def test_missing_table_is_a_permanent_error_naming_the_migrations() -> None:
    async with pg.schema_dsn(migrate=False) as bare_dsn:
        with pytest.raises(PermanentError, match="migrat"):
            await _client(bare_dsn, FakeTime()).complete(make_request())


async def test_connection_failure_is_transient(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*args: object, **kwargs: object) -> None:
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", refuse)
    with pytest.raises(TransientError, match="connection refused"):
        await _client("postgresql://unused", FakeTime()).complete(make_request())


@pytest.mark.postgres
async def test_complete_queues_the_request_and_returns_the_answer(dsn: str) -> None:
    request = make_request(purpose="draft", prompt_version="v7")
    seen: list[tuple[Any, ...] | None] = []

    async def inspect_then_answer(sleep_number: int) -> None:
        seen.append(await _row(dsn, request_id(request)))
        await _answer_on_first_sleep(dsn, request)(sleep_number)

    time = FakeTime(on_sleep=inspect_then_answer)
    response = await _client(dsn, time).complete(request)

    status, _, _, _, purpose, schema_name, stored = seen[0] or ()
    assert (status, purpose, schema_name) == ("pending", "draft", "ReplyDraft")
    assert LLMRequest.model_validate(stored) == request
    assert response.data == ANSWER
    assert response.usage.provider == "bridge"
    assert response.usage.model == "human-reviewer"
    assert response.usage.purpose == "draft"
    assert response.usage.prompt_version == "v7"
    assert response.usage.latency_ms == 2000


@pytest.mark.postgres
async def test_a_retried_request_reuses_the_row_and_its_answer(dsn: str) -> None:
    request = make_request()
    first_time = FakeTime(on_sleep=_answer_on_first_sleep(dsn, request))
    first = await _client(dsn, first_time).complete(request)

    second_time = FakeTime()
    second = await _client(dsn, second_time).complete(request)

    assert second.data == first.data
    assert second_time.sleeps == []
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        assert await count_by_status(conn) == {"pending": 0, "answered": 1}


@pytest.mark.postgres
async def test_no_answer_within_the_timeout_is_transient_and_on_wait_runs_each_poll(
    dsn: str,
) -> None:
    waits: list[int] = []
    time = FakeTime()
    client = _client(dsn, time, on_wait=lambda: waits.append(1))

    with pytest.raises(TransientError, match="no answer"):
        await client.complete(make_request())

    assert time.sleeps == [2.0] * 5
    assert len(waits) == 5
    status, *_ = await _row(dsn, request_id(make_request())) or ()
    assert status == "pending"


@pytest.mark.postgres
async def test_an_invalid_stored_answer_reopens_the_request_and_waiting_continues(
    dsn: str,
) -> None:
    request = make_request()
    rid = request_id(request)
    errors: list[str | None] = []

    async def corrupt_then_fix(sleep_number: int) -> None:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
            if sleep_number == 1:
                await conn.execute(
                    "UPDATE llm_bridge_requests SET status = 'answered', "
                    "response = '{\"subject\": 1}', model = 'm' WHERE id = %s",
                    (rid,),
                )
            elif sleep_number == 2:
                errors.append(((await _row(dsn, rid)) or ())[2])
                await store_answer(conn, rid, ANSWER, model="fixed")

    response = await _client(dsn, FakeTime(on_sleep=corrupt_then_fix)).complete(request)

    assert response.data == ANSWER
    assert response.usage.model == "fixed"
    assert len(errors) == 1
    assert "ReplyDraft" in (errors[0] or "")


@pytest.mark.postgres
async def test_list_pending_exports_what_a_person_needs_to_answer(dsn: str) -> None:
    pending_request = make_request(system="SYS", user="USER")
    answered_request = make_request(user="other")
    time = FakeTime()
    for request in (pending_request, answered_request):
        with pytest.raises(TransientError):
            await _client(dsn, time, timeout=0.0).complete(request)

    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        await store_answer(conn, request_id(answered_request), ANSWER, model="m")
        pending = await list_pending(conn)

    assert [p.id for p in pending] == [request_id(pending_request)]
    exported = pending[0].to_json()
    assert exported == {
        "id": request_id(pending_request),
        "purpose": "draft",
        "schema_name": "ReplyDraft",
        "system": "SYS",
        "user": "USER",
        "json_schema": pending_request.json_schema,
    }


@pytest.mark.postgres
async def test_store_answer_rejects_unknown_invalid_and_already_answered(dsn: str) -> None:
    request = make_request()
    rid = request_id(request)
    with pytest.raises(TransientError):
        await _client(dsn, FakeTime(), timeout=0.0).complete(request)

    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        with pytest.raises(PermanentError, match="no request"):
            await store_answer(conn, "0" * 64, ANSWER, model="m")
        with pytest.raises(PermanentError, match="ReplyDraft"):
            await store_answer(conn, rid, {"subject": "only"}, model="m")
        assert await count_by_status(conn) == {"pending": 1, "answered": 0}

        await store_answer(conn, rid, ANSWER, model="m")
        with pytest.raises(PermanentError, match="already answered"):
            await store_answer(conn, rid, ANSWER, model="m")


@pytest.mark.postgres
async def test_half_an_emoji_in_an_answer_is_replaced_before_it_is_stored(dsn: str) -> None:
    """PostgreSQL refuses half a character in jsonb."""
    request = make_request()
    half = _answer_on_first_sleep(dsn, request, {"subject": "s \ud83c", "body": "b"})

    response = await _client(dsn, FakeTime(on_sleep=half)).complete(request)

    assert response.data == {"subject": "s \ufffd", "body": "b"}


@pytest.mark.postgres
async def test_migration_is_idempotent(dsn: str) -> None:
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        await conn.execute(pg.MIGRATION.read_bytes())
        assert await count_by_status(conn) == {"pending": 0, "answered": 0}
