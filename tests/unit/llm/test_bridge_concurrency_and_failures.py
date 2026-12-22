"""The development bridge under concurrency, failures and hostile input."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import shutil
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import psycopg
import pytest

from assistant.domain.models import Decision, DraftPurpose, Language, PrimaryLabel, ReplyKind
from assistant.llm.bridge import BridgeLLMClient, count_by_status, request_id, store_answer
from assistant.llm.prompts import build_classify_request, build_draft_request
from assistant.ports import PermanentError, TransientError
from tests.unit.llm import pg
from tests.unit.llm.builders import make_email, make_request, make_signals

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "llm_bridge.py"
ANSWER = {"subject": "Re: Hello", "body": "Thank you.\nDana Weber"}


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with pg.schema_dsn() as value:
        monkeypatch.setenv("DATABASE_URL", value)
        yield value


@pytest.fixture(scope="module")
def cli() -> ModuleType:
    spec = importlib.util.spec_from_file_location("llm_bridge_cli_qa", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def scratch() -> Iterator[Path]:
    path = Path(__file__).resolve().parent / f".scratch-test-{uuid.uuid4().hex[:8]}"
    path.mkdir()
    try:
        yield path
    finally:
        shutil.rmtree(path)


class Clock:
    """Fake monotonic time; ``sleep`` advances it and yields to the other tasks.

    ``waited_twice`` is set once the client has slept twice (it is polling a pending row).
    """

    def __init__(self) -> None:
        self.now = 0.0
        self.waited_twice = asyncio.Event()

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.now >= 2 * seconds:
            self.waited_twice.set()
        await asyncio.sleep(0)


def _client(dsn: str, clock: Clock, **kwargs: Any) -> BridgeLLMClient:
    options: dict[str, Any] = {"poll_interval": 1.0, "timeout": 1000.0} | kwargs
    return BridgeLLMClient(dsn, clock=clock, sleep=clock.sleep, **options)


async def _queue(dsn: str, request: Any) -> str:
    with pytest.raises(TransientError):
        await _client(dsn, Clock(), timeout=0.0).complete(request)
    return request_id(request)


async def _connect(dsn: str) -> psycopg.AsyncConnection[Any]:
    return await psycopg.AsyncConnection.connect(dsn, autocommit=True)


async def _table_exists(dsn: str) -> bool:
    async with await _connect(dsn) as conn:
        cursor = await conn.execute("SELECT to_regclass('llm_bridge_requests') IS NOT NULL")
        row = await cursor.fetchone()
    return bool(row and row[0])


# --------------------------------------------------------------------------- request id


def _classify(body: str = "Hello", **signals: Any) -> Any:
    return build_classify_request(
        make_email(body_text=body),
        make_signals(**signals),
        manager_name="Dana Weber",
        manager_timezone="Europe/Berlin",
    )


def test_request_id_is_stable_for_the_same_prompt_and_differs_otherwise() -> None:
    base = _classify()
    decision = Decision(
        primary_label=PrimaryLabel.TASK,
        urgent=True,
        is_financial_document=False,
        language=Language.EN,
        reply_kind=ReplyKind.NONE,
    )
    draft = build_draft_request(
        make_email(body_text="Hello"),
        decision,
        DraftPurpose.URGENT_ACK,
        proposal=None,
        manager_name="Dana Weber",
        manager_timezone="Europe/Berlin",
    )
    reordered_schema = dict(reversed(list(base.json_schema.items())))

    assert request_id(base) == request_id(_classify())
    assert request_id(base) == request_id(base.model_copy(update={"json_schema": reordered_schema}))
    others = {
        request_id(_classify(body="Hello!")),
        request_id(_classify(is_bulk=True)),
        request_id(base.model_copy(update={"prompt_version": base.prompt_version + "-next"})),
        request_id(base.model_copy(update={"schema_name": "ReplyDraft"})),
        request_id(base.model_copy(update={"json_schema": draft.json_schema})),
        request_id(base.model_copy(update={"max_output_tokens": 2048})),
        request_id(draft),
    }
    assert request_id(base) not in others
    assert len(others) == 7


# --------------------------------------------------------------------------- concurrency


@pytest.mark.postgres
async def test_two_workers_asking_the_same_question_share_one_row_and_one_answer(
    dsn: str,
) -> None:
    request = make_request()
    first_clock, second_clock = Clock(), Clock()

    async def answer_when_both_wait() -> None:
        await first_clock.waited_twice.wait()
        await second_clock.waited_twice.wait()
        async with await _connect(dsn) as conn:
            await store_answer(conn, request_id(request), ANSWER, model="human")

    first, second, _ = await asyncio.gather(
        _client(dsn, first_clock).complete(request),
        _client(dsn, second_clock).complete(request),
        answer_when_both_wait(),
    )

    assert first.data == second.data == ANSWER
    async with await _connect(dsn) as conn:
        assert await count_by_status(conn) == {"pending": 0, "answered": 1}


@pytest.mark.postgres
async def test_two_concurrent_answers_store_exactly_one(dsn: str) -> None:
    rid = await _queue(dsn, make_request())
    other = {"subject": "Re: Hello", "body": "A different answer.\nDana Weber"}

    async def answer(data: dict[str, str], model: str) -> str:
        async with await _connect(dsn) as conn:
            await store_answer(conn, rid, data, model=model)
        return model

    results = await asyncio.gather(
        answer(ANSWER, "first"), answer(other, "second"), return_exceptions=True
    )

    winners = [r for r in results if isinstance(r, str)]
    losers = [r for r in results if isinstance(r, BaseException)]
    assert len(winners) == 1
    assert len(losers) == 1
    assert isinstance(losers[0], PermanentError)
    assert "already answered" in str(losers[0])
    async with await _connect(dsn) as conn:
        cursor = await conn.execute(
            "SELECT model, response FROM llm_bridge_requests WHERE id = %s", (rid,)
        )
        model, response = await cursor.fetchone() or (None, None)
    assert model == winners[0]
    assert response == (ANSWER if model == "first" else other)


# --------------------------------------------------------------------------- answers


@pytest.mark.postgres
async def test_answer_with_wrong_enum_case_is_stored_normalised(dsn: str) -> None:
    request = _classify()
    rid = await _queue(dsn, request)
    answer = {
        "primary_label": "task",
        "urgent": False,
        "is_financial_document": False,
        "language": "EN",
        "reply_kind": "None",
        "confidence": "High",
        "summary": "s",
        "reason": "r",
        "meeting": None,
    }
    async with await _connect(dsn) as conn:
        await store_answer(conn, rid, answer, model="m")

    response = await _client(dsn, Clock()).complete(request)

    assert response.data["primary_label"] == "TASK"
    assert response.data["language"] == "en"


@pytest.mark.postgres
@pytest.mark.parametrize(
    "stored",
    ['["a list"]', '"a string"', '{"subject": "Re", "body": "b", "extra": 1}', "null"],
)
async def test_a_stored_answer_that_is_not_a_valid_object_is_never_delivered(
    dsn: str, stored: str
) -> None:
    request = make_request()
    rid = await _queue(dsn, request)
    async with await _connect(dsn) as conn:
        await conn.execute(
            "UPDATE llm_bridge_requests SET status = 'answered', response = %s::jsonb, "
            "model = 'm' WHERE id = %s",
            (stored, rid),
        )

    with pytest.raises(TransientError, match="no answer"):
        await _client(dsn, Clock(), timeout=3.0).complete(request)

    async with await _connect(dsn) as conn:
        cursor = await conn.execute(
            "SELECT status, response, error FROM llm_bridge_requests WHERE id = %s", (rid,)
        )
        status, response, error = await cursor.fetchone() or (None, None, None)
    assert (status, response) == ("pending", None)
    assert error


@pytest.mark.postgres
async def test_an_answer_the_database_cannot_store_is_a_permanent_error(dsn: str) -> None:
    rid = await _queue(dsn, make_request())
    async with await _connect(dsn) as conn:
        with pytest.raises(PermanentError, match="database error"):
            await store_answer(conn, rid, {"subject": "Re", "body": "nul\u0000byte"}, model="m")
        assert await count_by_status(conn) == {"pending": 1, "answered": 0}


@pytest.mark.postgres
async def test_email_with_control_characters_everywhere_can_be_queued(dsn: str) -> None:
    hostile = "a\x00b\x1b[31mc\u202ed\ud800e"
    request = build_classify_request(
        make_email(
            body_text=hostile,
            subject=hostile,
            from_name=hostile,
            to=[hostile],
            attachment_names=[hostile],
        ),
        make_signals(sender_domain=hostile, suspicious_links=[f"ip_host:http://{hostile}/"]),
        manager_name="Dana Weber",
        manager_timezone="Europe/Berlin",
    )

    rid = await _queue(dsn, request)

    async with await _connect(dsn) as conn:
        cursor = await conn.execute(
            "SELECT request->>'user' FROM llm_bridge_requests WHERE id = %s", (rid,)
        )
        (user,) = await cursor.fetchone() or (None,)
    assert user is not None
    assert "\x00" not in user


# --------------------------------------------------------------------------- failures


@pytest.mark.postgres
async def test_database_going_away_mid_wait_is_transient_and_the_retry_reuses_the_row(
    dsn: str,
) -> None:
    request = make_request()
    clock = Clock()
    killed: list[int] = []

    async def kill_bridge_connection() -> None:
        await clock.waited_twice.wait()
        async with await _connect(dsn) as conn:
            cursor = await conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                "AND backend_type = 'client backend'"
            )
            killed.extend(1 for (ok,) in await cursor.fetchall() if ok)

    results = await asyncio.gather(
        _client(dsn, clock).complete(request), kill_bridge_connection(), return_exceptions=True
    )

    assert killed
    assert isinstance(results[0], TransientError)
    assert "database unavailable" in str(results[0])
    async with await _connect(dsn) as conn:
        await store_answer(conn, request_id(request), ANSWER, model="m")
        assert await count_by_status(conn) == {"pending": 0, "answered": 1}
    retried = await _client(dsn, Clock()).complete(request)
    assert retried.data == ANSWER


@pytest.mark.postgres
async def test_on_wait_failure_stops_the_wait_and_propagates(dsn: str) -> None:
    class Cancelled(Exception):
        pass

    def heartbeat() -> None:
        raise Cancelled

    with pytest.raises(Cancelled):
        await _client(dsn, Clock(), on_wait=heartbeat).complete(make_request())


# --------------------------------------------------------------------------- CLI


@pytest.mark.postgres
async def test_cli_arguments_cannot_inject_sql(
    cli: ModuleType, dsn: str, scratch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = await _queue(dsn, make_request())
    answer = scratch / "a.json"
    answer.write_text(json.dumps(ANSWER), encoding="utf-8")
    hostile_id = "x' OR '1'='1"
    hostile_model = "m'); DROP TABLE llm_bridge_requests; --"
    (scratch / "y'; DROP TABLE llm_bridge_requests; --.answer.json").write_text(
        json.dumps(ANSWER), encoding="utf-8"
    )

    assert await cli.run(["answer", "--id", hostile_id, "--file", str(answer), "--model", "m"]) == 1
    assert "no request" in capsys.readouterr().err
    assert await cli.run(["answer-dir", "--dir", str(scratch), "--model", "m"]) == 1
    assert await _table_exists(dsn)
    assert (
        await cli.run(["answer", "--id", rid, "--file", str(answer), "--model", hostile_model]) == 0
    )

    assert await _table_exists(dsn)
    async with await _connect(dsn) as conn:
        cursor = await conn.execute("SELECT model FROM llm_bridge_requests WHERE id = %s", (rid,))
        assert await cursor.fetchone() == (hostile_model,)


@pytest.mark.parametrize(
    "argv",
    [[], ["unknown"], ["answer", "--id", "x", "--file", "f"], ["pending"], ["answer-dir"]],
)
def test_cli_usage_errors_exit_with_code_2(cli: ModuleType, argv: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        cli.main(argv)
    assert caught.value.code == 2


@pytest.mark.postgres
async def test_cli_answer_to_an_answered_request_exits_non_zero(
    cli: ModuleType, dsn: str, scratch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = await _queue(dsn, make_request())
    answer = scratch / "a.json"
    answer.write_text(json.dumps(ANSWER), encoding="utf-8")
    argv = ["answer", "--id", rid, "--file", str(answer), "--model", "m"]

    assert await cli.run(argv) == 0
    assert await cli.run(argv) == 1
    assert "already answered" in capsys.readouterr().err


@pytest.mark.postgres
async def test_cli_missing_answer_file_exits_non_zero(
    cli: ModuleType, dsn: str, scratch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = await _queue(dsn, make_request())
    argv = ["answer", "--id", rid, "--file", str(scratch / "missing.json"), "--model", "m"]

    assert await cli.run(argv) == 1
    assert "cannot read" in capsys.readouterr().err


# --------------------------------------------------------------------------- error messages


@pytest.fixture
def no_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """A database address nothing listens on: the folder checks must come first."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused@127.0.0.1:1/none")


@pytest.mark.usefixtures("no_database")
def test_cli_answer_dir_on_a_missing_folder_exits_1(
    cli: ModuleType, scratch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = scratch / "no-such-folder"

    assert cli.main(["answer-dir", "--dir", str(missing), "--model", "m"]) == 1

    err = capsys.readouterr().err
    assert "no-such-folder" in err
    assert "not a folder" in err
    assert "Traceback" not in err


@pytest.mark.usefixtures("no_database")
def test_cli_pending_into_an_existing_file_exits_1(
    cli: ModuleType, scratch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    existing = scratch / "a-file"
    existing.write_text("keep me", encoding="utf-8")

    assert cli.main(["pending", "--out", str(existing)]) == 1

    err = capsys.readouterr().err
    assert "a-file" in err
    assert "not a folder" in err
    assert "Traceback" not in err
    assert existing.read_text(encoding="utf-8") == "keep me"


@pytest.mark.postgres
async def test_the_migration_hint_names_an_importable_module() -> None:
    async with pg.schema_dsn(migrate=False) as bare_dsn:
        with pytest.raises(PermanentError) as caught:
            await _client(bare_dsn, Clock()).complete(make_request())

    match = re.search(r"python -m ([\w.]+)", str(caught.value))
    assert match, str(caught.value)
    assert importlib.util.find_spec(match.group(1)) is not None


async def test_database_error_text_is_one_short_line(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*args: object, **kwargs: object) -> None:
        raise psycopg.OperationalError("connection failed\n\tIs the server running?" + "x" * 900)

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", refuse)

    with pytest.raises(TransientError) as caught:
        await _client("postgresql://unused", Clock()).complete(make_request())

    message = str(caught.value)
    assert "\n" not in message
    assert "\t" not in message
    assert len(message.split(": ", 2)[-1]) <= 300
