"""The start of the worker: a wrong setting is named before anything is polled."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from temporalio.client import ScheduleActionStartWorkflow, ScheduleOverlapPolicy

from assistant.config import Settings
from assistant.logging_setup import secret_values
from assistant.ports import PermanentError, TransientError
from assistant.resilience import BreakerPolicy, CircuitState, FailureKind, TransitionReason
from assistant.store.breakers import MemoryBreakerStore
from assistant.worker.connections import connect_temporal
from assistant.worker.metrics import Counters
from assistant.worker.process import run
from assistant.worker.schedule import poll_schedule
from assistant.worker.settings import load_settings
from tests.unit.pipeline.support import make_settings
from tests.workflow.test_deps import COMPLETE

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MANAGER_EMAIL", "dana"),  # no mail to the manager could ever be sent
        ("MANAGER_EMAIL", "dana@northwind.example, kim@northwind.example"),
        ("GMAIL_ADDRESS", "Assistant <assistant@northwind.example>"),
        ("APPROVAL_REMINDER_HOURS", "nan"),  # every email workflow would fail
        ("APPROVAL_REMINDER_HOURS", "-1"),
        ("APPROVAL_EXPIRY_HOURS", "inf"),
        ("POLL_INTERVAL_SECONDS", "99999999999999"),
        ("GOOGLE_CALENDAR_ID", " "),
    ],
)
async def test_a_setting_that_would_fail_later_is_named_at_the_start(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(PermanentError, match=name):
        load_settings()


async def test_an_unreadable_database_url_is_named_without_its_password() -> None:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        *("-m", "assistant.worker"),
        env=os.environ | {"DATABASE_URL": "postgresql://u:[planted-db@db/x"},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(process.communicate(), 60)
    text = (out + err).decode()
    assert process.returncode == 1
    assert "DATABASE_URL" in text
    assert "Traceback" not in text
    assert "planted-db" not in text


@pytest.mark.parametrize(
    "url",
    [
        "host=db user=u password=planted-db dbname=x",
        "postgresql://u@db/x?password=planted-db",
        "postgresql://u:planted-db@db/x",
    ],
)
async def test_the_password_is_known_in_every_form_of_the_url(url: str) -> None:
    assert "planted-db" in secret_values(make_settings(database_url=url))


async def test_an_unreachable_database_is_named() -> None:
    with pytest.raises(TransientError, match="DATABASE_URL"):
        await run(make_settings(**COMPLETE), asyncio.Event())


async def test_the_reason_why_the_database_refuses_is_logged() -> None:
    """The pool only says that it timed out; the wrong password is in its log lines."""
    dsn = os.environ.get("TEST_DATABASE_URL", "")
    if not dsn:
        pytest.skip("TEST_DATABASE_URL is not set")
    scheme, _, rest = dsn.partition("://")
    host = rest.rpartition("@")[2]
    environment = {name.upper(): str(value) for name, value in COMPLETE.items()} | {
        "GMAIL_ADDRESS": "assistant@northwind.example",
        "DATABASE_URL": f"{scheme}://nobody-known:planted-db@{host}",
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        *("-m", "assistant.worker"),
        env=os.environ | environment,
        stdout=asyncio.subprocess.PIPE,
    )
    out, _ = await asyncio.wait_for(process.communicate(), 60)
    lines: list[dict[str, Any]] = [json.loads(line) for line in out.splitlines()]
    assert process.returncode == 1
    assert any("authentication failed" in str(line.get("message")) for line in lines)
    assert b"planted-db" not in out


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """``run`` with everything outside the process replaced; ``counted`` is filled when it gets
    as far as serving."""
    fake = SimpleNamespace(missing=[], counted=[], breakers=MemoryBreakerStore(), schedules=0)

    @asynccontextmanager
    async def dependencies(_: Settings, **callbacks: Any) -> AsyncIterator[None]:
        callbacks["on_failover"]("timeout")
        callbacks["on_circuit_change"](
            "llm", CircuitState.CLOSED, CircuitState.OPEN, TransitionReason.THRESHOLD
        )
        yield None

    async def pool(*_: Any, **__: Any) -> Any:
        return SimpleNamespace(close=nothing)

    async def nothing(*_: Any) -> None:
        return None

    async def missing(_: Any) -> list[str]:
        return list(fake.missing)

    async def schedule(*_: Any) -> None:
        fake.schedules += 1

    async def serve(*args: Any) -> None:
        counters = next(arg for arg in args if isinstance(arg, Counters))
        fake.counted.append(counters.exposition().decode().splitlines())

    monkeypatch.setattr("assistant.worker.connections.build_deps", dependencies)
    monkeypatch.setattr("assistant.worker.connections.create_pool", pool)
    monkeypatch.setattr(
        "assistant.worker.connections.PostgresBreakerStore", lambda _: fake.breakers
    )
    monkeypatch.setattr("assistant.worker.process.pending_migrations", missing)
    monkeypatch.setattr("assistant.worker.process.connect_temporal", nothing)
    monkeypatch.setattr("assistant.worker.process.ensure_schedule", schedule)
    monkeypatch.setattr("assistant.worker.process.serve", serve)
    return fake


async def test_the_process_counts_failovers_and_circuits_at_any_log_level(
    started: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``run`` hands its counters to the dependencies; the log is not involved."""
    monkeypatch.setattr(logging.getLogger("assistant"), "level", logging.CRITICAL)
    await run(make_settings(**COMPLETE), asyncio.Event())

    [lines] = started.counted
    assert "assistant_model_failovers_total 1.0" in lines
    assert (
        'assistant_circuit_changes_total{dependency="llm",reason="threshold",state="open"} 1.0'
        in lines
    )


async def test_a_missing_migration_stops_the_start(started: SimpleNamespace) -> None:
    started.missing = ["0007_slot_holds.sql"]
    with pytest.raises(PermanentError, match=r"0007_slot_holds\.sql"):
        await run(make_settings(**COMPLETE), asyncio.Event())
    assert (started.schedules, started.counted) == (0, [])


async def test_a_restart_tries_a_repaired_sign_in_at_once(started: SimpleNamespace) -> None:
    """The circuit of a mistyped token stays open for 15 minutes in the database. Restarting is
    how the operator says that it was repaired; an outage keeps its timing."""
    settings = make_settings(**COMPLETE)
    store: MemoryBreakerStore = started.breakers
    now = datetime.now(UTC)
    policy = BreakerPolicy.from_settings(settings, call_timeout_seconds=60)
    for name, kind in (("gmail", FailureKind.ENDPOINT_ERROR), ("llm", FailureKind.TRANSIENT)):
        for _ in range(settings.circuit_failure_threshold):
            await store.record_failure(
                name, now=now, policy=policy, trial_started_at=None, kind=kind
            )

    await run(settings, asyncio.Event())

    later = datetime.now(UTC)
    assert (await store.admit("gmail", now=later, policy=policy)).is_trial
    assert not (await store.admit("llm", now=later, policy=policy)).admitted


async def test_the_start_warns_once_about_secrets_the_log_cannot_hide(
    started: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    del started
    url = "postgresql://w:hunter2@db/x"
    settings = make_settings(**COMPLETE | {"database_url": url, "openai_api_key": "abc"})
    with caplog.at_level(logging.WARNING, logger="assistant.worker"):
        await run(settings, asyncio.Event())
    [record] = [r for r in caplog.records if "weak_secrets" in r.getMessage()]
    assert record.levelname == "WARNING"
    assert "DATABASE_URL" in record.getMessage()
    assert "OPENAI_API_KEY" in record.getMessage()
    assert "hunter2" not in caplog.text


@pytest.mark.parametrize(("key", "tls"), [("", False), ("cloud-key-123", True)])
async def test_an_api_key_only_travels_over_tls(
    monkeypatch: pytest.MonkeyPatch, key: str, tls: bool
) -> None:
    used: dict[str, Any] = {}

    async def connect(_: str, **options: Any) -> None:
        used.update(options)

    monkeypatch.setattr("assistant.worker.connections.Client.connect", connect)
    await connect_temporal(make_settings(temporal_api_key=key))
    assert (used["api_key"], used["tls"]) == (key or None, tls)


async def test_a_hanging_poll_is_ended_and_polls_never_overlap() -> None:
    """A poll without a limit would block the schedule for ever."""
    schedule = poll_schedule(make_settings())
    assert isinstance(schedule.action, ScheduleActionStartWorkflow)
    assert schedule.action.execution_timeout == timedelta(hours=3)
    assert schedule.policy.overlap is ScheduleOverlapPolicy.SKIP
