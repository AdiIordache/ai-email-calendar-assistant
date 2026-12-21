"""Review of the start: a wrong setting is named before anything is polled."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

import pytest

from assistant import worker
from assistant.logging_setup import secret_values
from assistant.ports import PermanentError, TransientError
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
        worker.load_settings()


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
        await worker.run(make_settings(**COMPLETE), asyncio.Event())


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
