"""``python -m assistant.report``: its arguments, what it prints, and how it fails."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

import assistant.report.__main__ as command
from assistant.config import Settings
from assistant.ports import PermanentError, TransientError
from assistant.store.migrate import migrate
from assistant.store.postgres import PostgresStore, create_pool
from tests.unit.monitoring.builders import UNREACHABLE_DATABASE, approval, audit_entry
from tests.unit.store.support import scratch_schema

EMPTY = command.Records([], [], [], [])


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)  # no .env here
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("DATABASE_URL", UNREACHABLE_DATABASE)


@pytest.fixture
def _empty_database(monkeypatch: pytest.MonkeyPatch) -> None:
    async def read(*_: Any) -> Any:
        return EMPTY, {}

    monkeypatch.setattr(command, "_read", read)


@pytest.mark.usefixtures("_empty_database")
def test_without_arguments_every_section_is_printed(capsys: pytest.CaptureFixture[str]) -> None:
    assert command.main([]) == 0

    out, err = capsys.readouterr()
    headings = [" ".join(line.split()[:2]) for line in out.splitlines() if line[:1].strip()]
    assert headings == ["Recent emails", "Service levels", "Connections (closed:"]
    assert "No email has been processed yet." in out
    assert err == ""


@pytest.mark.usefixtures("_empty_database")
def test_one_section_as_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert command.main(["--json", "--section", "connections"]) == 0
    assert set(json.loads(capsys.readouterr().out)) == {"generated_at", "connections"}


@pytest.mark.parametrize(
    "arguments",
    [
        ["--limit", "0"],
        ["--limit", "201"],
        ["--limit", "-1"],
        ["--limit", "many"],
        ["--section", "metrics"],
        ["--unknown"],
    ],
)
def test_a_wrong_argument_is_refused(
    arguments: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as ended:
        command.main(arguments)
    assert ended.value.code == 2
    assert arguments[0] in capsys.readouterr().err


def test_a_wrong_setting_is_named_without_its_value(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MANAGER_TIMEZONE", "Mars/PRIVATE")
    monkeypatch.setenv("POLL_INTERVAL_SECONDS", "PRIVATE")

    assert command.main([]) == 1

    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("FAILED   report: ")
    assert "POLL_INTERVAL_SECONDS" in err


@pytest.mark.parametrize("error", [TransientError("no answer"), PermanentError("no such table")])
def test_a_failed_read_is_one_line(
    error: Exception, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def read(*_: Any) -> Any:
        raise error

    monkeypatch.setattr(command, "_read", read)
    assert command.main([]) == 1
    assert capsys.readouterr() == ("", f"FAILED   report: {error}\n")


# --------------------------------------------------------------------------- the real process


def run(
    dsn: str, *arguments: str, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(  # noqa: S603 (our own interpreter)
        [sys.executable, "-m", "assistant.report", *arguments],
        env={"PATH": os.environ["PATH"], "DATABASE_URL": dsn, **(env or {})},
        capture_output=True,
        timeout=60,
        check=False,
    )


def _assert_failed_with_one_line(done: subprocess.CompletedProcess[bytes]) -> None:
    assert (done.returncode, done.stdout) == (1, b"")
    assert done.stderr.startswith(b"FAILED   report: ")
    assert done.stderr.count(b"\n") == 1
    assert b"PRIVATE" not in done.stderr


def test_a_database_that_is_down_costs_seconds_and_one_line() -> None:
    started = time.monotonic()
    done = run("postgresql://user:PRIVATE-pw@127.0.0.1:1/none")
    _assert_failed_with_one_line(done)
    assert time.monotonic() - started < 20


def test_a_database_that_never_answers_costs_seconds_and_one_line() -> None:
    with socket.create_server(("127.0.0.1", 0)) as silent:  # connects, and says nothing
        port = silent.getsockname()[1]
        started = time.monotonic()
        done = run(f"postgresql://user:PRIVATE-pw@127.0.0.1:{port}/none")
    _assert_failed_with_one_line(done)
    assert time.monotonic() - started < 20


@pytest.fixture
def dsn() -> Iterator[str]:
    with scratch_schema() as schema:
        yield schema.dsn()


@pytest_asyncio.fixture
async def filled(dsn: str) -> str:
    await migrate(dsn)
    pool = await create_pool(dsn)
    try:
        store = PostgresStore(pool)
        await store.upsert_audit(audit_entry("msg-1", subject="caf\u00e9 \x1b[2J\u202eplan"))
        await store.save_approval(approval("r1", message_id="msg-1"))
    finally:
        await pool.close()
    return dsn


@pytest.mark.postgres
def test_the_process_prints_what_the_database_holds(filled: str) -> None:
    done = run(filled, env={"PYTHONIOENCODING": "utf-8"})

    assert (done.returncode, done.stderr) == (0, b"")
    text = done.stdout.decode()
    assert "    subject  caf\u00e9 [2Jplan\n" in text
    assert "approval: pending" in text
    assert "approvals pending now: 1" in text
    assert "\x1b" not in text


@pytest.mark.postgres
def test_an_output_that_cannot_show_a_letter_gets_its_code(filled: str) -> None:
    done = run(filled, env={"PYTHONIOENCODING": "ascii"})
    assert done.returncode == 0
    assert b"caf\\xe9 [2Jplan" in done.stdout


@pytest.mark.postgres
def test_the_process_ends_quietly_when_its_reader_has_seen_enough(filled: str) -> None:
    process = subprocess.Popen(
        [sys.executable, "-m", "assistant.report"],
        env={"PATH": os.environ["PATH"], "DATABASE_URL": filled},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdout
    assert process.stderr
    process.stdout.close()
    assert process.stderr.read() == b""
    assert process.wait(timeout=30) == 0
    process.stderr.close()


@pytest.mark.postgres
def test_a_database_without_our_tables_is_one_line(dsn: str) -> None:
    _assert_failed_with_one_line(run(dsn))
