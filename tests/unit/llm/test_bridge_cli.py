"""scripts/llm_bridge.py: export pending requests, store answers, show counts."""

from __future__ import annotations

import importlib.util
import json
import shutil
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import psycopg
import pytest

from assistant.domain.models import LLMRequest
from assistant.llm.bridge import BridgeLLMClient, count_by_status, request_id
from assistant.ports import TransientError
from tests.unit.llm import pg
from tests.unit.llm.builders import make_request

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "llm_bridge.py"
ANSWER = {"subject": "Re: Hello", "body": "Thank you.\nDana Weber"}


@pytest.fixture(scope="module")
def cli() -> ModuleType:
    spec = importlib.util.spec_from_file_location("llm_bridge_cli", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def scratch() -> Iterator[Path]:
    """A throwaway folder inside the repository, removed afterwards."""
    path = Path(__file__).resolve().parent / f".scratch-{uuid.uuid4().hex[:8]}"
    path.mkdir()
    try:
        yield path
    finally:
        shutil.rmtree(path)


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with pg.schema_dsn() as value:
        monkeypatch.setenv("DATABASE_URL", value)
        yield value


async def _queue(dsn: str, request: LLMRequest) -> str:
    async def no_sleep(_: float) -> None:
        return None

    with pytest.raises(TransientError):
        await BridgeLLMClient(dsn, timeout=0.0, sleep=no_sleep).complete(request)
    return request_id(request)


async def _counts(dsn: str) -> dict[str, int]:
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        return await count_by_status(conn)


def _write(path: Path, data: Any) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.mark.postgres
async def test_pending_writes_one_file_per_request_and_prints_the_count(
    cli: ModuleType, dsn: str, scratch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = await _queue(dsn, make_request(user="first"))
    second = await _queue(dsn, make_request(user="second"))
    out = scratch / "pending"

    assert await cli.run(["pending", "--out", str(out)]) == 0

    assert sorted(p.name for p in out.iterdir()) == sorted([f"{first}.json", f"{second}.json"])
    exported = json.loads((out / f"{first}.json").read_text(encoding="utf-8"))
    assert exported["id"] == first
    assert exported["user"] == "first"
    assert set(exported) == {"id", "purpose", "schema_name", "system", "user", "json_schema"}
    assert capsys.readouterr().out == f"2 pending request(s) written to {out}\n"


@pytest.mark.postgres
async def test_answer_stores_a_valid_answer(
    cli: ModuleType, dsn: str, scratch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = await _queue(dsn, make_request())
    answer = _write(scratch / "a.json", ANSWER)

    code = await cli.run(["answer", "--id", rid, "--file", str(answer), "--model", "reviewer"])

    assert code == 0
    assert await _counts(dsn) == {"pending": 0, "answered": 1}
    assert rid in capsys.readouterr().out


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("content", "message"),
    [({"subject": "only"}, "ReplyDraft"), ("not json", "JSON"), (["a"], "JSON object")],
)
async def test_answer_rejects_an_invalid_file_with_a_non_zero_exit(
    cli: ModuleType,
    dsn: str,
    scratch: Path,
    capsys: pytest.CaptureFixture[str],
    content: Any,
    message: str,
) -> None:
    rid = await _queue(dsn, make_request())
    path = scratch / "a.json"
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    else:
        _write(path, content)

    code = await cli.run(["answer", "--id", rid, "--file", str(path), "--model", "reviewer"])

    assert code == 1
    assert message in capsys.readouterr().err
    assert await _counts(dsn) == {"pending": 1, "answered": 0}


@pytest.mark.postgres
async def test_answer_dir_stores_every_valid_answer_and_reports_failures(
    cli: ModuleType, dsn: str, scratch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = await _queue(dsn, make_request(user="good"))
    bad = await _queue(dsn, make_request(user="bad"))
    _write(scratch / f"{good}.answer.json", ANSWER)
    _write(scratch / f"{bad}.answer.json", {"subject": "missing body"})
    _write(scratch / f"{good}.json", {"ignored": "request export, not an answer"})

    code = await cli.run(["answer-dir", "--dir", str(scratch), "--model", "reviewer"])

    assert code == 1
    assert await _counts(dsn) == {"pending": 1, "answered": 1}
    captured = capsys.readouterr()
    assert bad in captured.err
    assert good in captured.out


@pytest.mark.postgres
async def test_answer_dir_with_only_valid_answers_succeeds(
    cli: ModuleType, dsn: str, scratch: Path
) -> None:
    rid = await _queue(dsn, make_request())
    _write(scratch / f"{rid}.answer.json", ANSWER)

    assert await cli.run(["answer-dir", "--dir", str(scratch), "--model", "reviewer"]) == 0
    assert await _counts(dsn) == {"pending": 0, "answered": 1}


@pytest.mark.postgres
async def test_status_prints_counts_by_status(
    cli: ModuleType, dsn: str, capsys: pytest.CaptureFixture[str]
) -> None:
    await _queue(dsn, make_request())

    assert await cli.run(["status"]) == 0

    out = capsys.readouterr().out
    assert "pending: 1" in out
    assert "answered: 0" in out


def test_main_reports_an_unreachable_database(
    cli: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def refuse(*args: object, **kwargs: object) -> None:
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", refuse)
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")

    assert cli.main(["status"]) == 1
    assert "connection refused" in capsys.readouterr().err
