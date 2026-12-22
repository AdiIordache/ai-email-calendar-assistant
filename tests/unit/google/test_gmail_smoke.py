"""scripts/gmail_smoke.py: the live Gmail check's logic, run against FakeGmail only.

Nothing here calls Google: ``run`` and ``main`` take the GmailPort and the metadata reader
as arguments, and every test hands them the fake.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from assistant.domain.models import OutgoingEmail, SentMessage
from assistant.google.fake_gmail import FakeGmail
from assistant.ports import PermanentError

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "gmail_smoke.py"
OWN = "assistant@example.com"
NOW = datetime(2026, 12, 21, 9, 30, tzinfo=UTC)
RUN = "20261221T093000-ab12cd34"


@pytest.fixture(scope="module")
def smoke() -> Iterator[ModuleType]:
    spec = importlib.util.spec_from_file_location("gmail_smoke_under_test", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up there
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        del sys.modules[spec.name]


@pytest.fixture
def gmail() -> FakeGmail:
    return FakeGmail(OWN, clock=lambda: NOW)


def _reader(smoke: ModuleType, gmail: FakeGmail) -> Callable[[str], Awaitable[Any]]:
    async def read(message_id: str) -> Any:
        stored = gmail.messages[message_id]
        return smoke.Stored(headers=dict(stored.headers), labels=frozenset(stored.label_ids))

    return read


class Clock:
    """Fake monotonic time; ``sleep`` advances it."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Wrapped:
    """A GmailPort that forwards to the fake, with hooks for the tests."""

    def __init__(self, inner: FakeGmail) -> None:
        self.inner = inner
        self.misses_left = 0  # find_sent answers None this many times first
        self.find_calls: list[tuple[str, str | None]] = []
        self.on_send: Callable[[OutgoingEmail], None] | None = None
        self.send_error: Exception | None = None

    async def get_profile_address(self) -> str:
        return await self.inner.get_profile_address()

    async def send(self, mail: OutgoingEmail) -> SentMessage:
        if self.on_send is not None:
            self.on_send(mail)
        if self.send_error is not None:
            raise self.send_error
        return await self.inner.send(mail)

    async def find_sent(self, key: str, *, thread_id: str | None = None) -> SentMessage | None:
        self.find_calls.append((key, thread_id))
        if self.misses_left > 0:
            self.misses_left -= 1
            return None
        return await self.inner.find_sent(key, thread_id=thread_id)

    async def modify_labels(self, message_id: str, add: list[str], remove: list[str]) -> None:
        raise AssertionError("the smoke check must not change labels or delete anything")

    async def list_new_messages(self, cursor: str | None) -> Any:
        raise AssertionError("not needed")

    async def list_messages_since(self, since: Any) -> Any:
        raise AssertionError("not needed")

    async def get_message(self, message_id: str) -> Any:
        raise AssertionError("not needed")


async def _run(
    smoke: ModuleType,
    gmail: FakeGmail,
    port: Any = None,
    read: Callable[[str], Awaitable[Any]] | None = None,
    clock: Clock | None = None,
    lines: list[str] | None = None,
) -> list[Any]:
    clock = clock or Clock()
    out = lines.append if lines is not None else (lambda line: None)
    return list(
        await smoke.run(
            port or gmail,
            read or _reader(smoke, gmail),
            OWN,
            RUN,
            out=out,
            clock=clock,
            sleep=clock.sleep,
        )
    )


def _by_name(checks: list[Any]) -> dict[str, Any]:
    return {check.name: check for check in checks}


# --------------------------------------------------------------------------- the checks


async def test_every_check_passes_against_the_fake(smoke: ModuleType, gmail: FakeGmail) -> None:
    checks = await _run(smoke, gmail)

    assert [check.name for check in checks] == list(smoke.CHECKS)
    assert all(check.passed for check in checks), [str(check) for check in checks]
    first, reply = gmail.sent
    assert first.to == OWN
    assert reply.to == OWN
    assert first.auto_submitted
    stored_first = next(e for e in gmail.messages.values() if e.subject == first.subject)
    assert reply.thread_id == stored_first.thread_id
    assert reply.in_reply_to == stored_first.rfc822_message_id
    assert reply.references == [stored_first.rfc822_message_id]
    assert reply.subject == f"Re: {first.subject}"


def test_the_keys_are_unique_per_run_and_valid(smoke: ModuleType) -> None:
    first = smoke.first_mail(OWN, RUN)
    other = smoke.first_mail(OWN, "20261221T093001-ffffffff")

    assert first.message_id != other.message_id
    assert RUN in first.message_id
    assert first.to == OWN


async def test_each_mail_is_printed_in_full_before_it_is_sent(
    smoke: ModuleType, gmail: FakeGmail
) -> None:
    lines: list[str] = []
    printed_before: list[str] = []
    port = Wrapped(gmail)

    def remember(mail: OutgoingEmail) -> None:
        printed_before.append("\n".join(lines))
        lines.clear()

    port.on_send = remember

    await _run(smoke, gmail, port=port, lines=lines)

    first, reply = gmail.sent
    for mail, text in zip((first, reply), printed_before, strict=True):
        assert f"To: {mail.to}" in text
        assert f"Subject: {mail.subject}" in text
        assert f"X-Assistant-Key: {mail.message_id[1:-1]}" in text
        assert mail.body_text.strip().splitlines()[0] in text
    assert f"In-Reply-To: {reply.in_reply_to}" in printed_before[1]
    assert f"Thread: {reply.thread_id}" in printed_before[1]


async def test_a_dropped_key_header_fails_only_that_check(
    smoke: ModuleType, gmail: FakeGmail
) -> None:
    base = _reader(smoke, gmail)

    async def without_key(message_id: str) -> Any:
        stored = await base(message_id)
        headers = {k: v for k, v in stored.headers.items() if k != "x-assistant-key"}
        return smoke.Stored(headers=headers, labels=stored.labels)

    checks = _by_name(await _run(smoke, gmail, read=without_key))

    assert not checks["X-Assistant-Key kept"].passed
    assert checks["Auto-Submitted kept"].passed
    assert checks["reply joins the thread"].passed


async def test_find_sent_is_retried_and_its_time_is_reported(
    smoke: ModuleType, gmail: FakeGmail
) -> None:
    port = Wrapped(gmail)
    port.misses_left = 3
    clock = Clock()

    checks = _by_name(await _run(smoke, gmail, port=port, clock=clock))

    found = checks["find_sent with the thread id"]
    assert found.passed
    assert "3 attempts" not in found.detail
    assert "4 attempts" in found.detail
    assert f"{3 * smoke.POLL_SECONDS:.1f} s" in found.detail


async def test_find_sent_gives_up_after_60_seconds(smoke: ModuleType, gmail: FakeGmail) -> None:
    port = Wrapped(gmail)
    port.misses_left = 10_000
    clock = Clock()

    checks = _by_name(await _run(smoke, gmail, port=port, clock=clock))

    assert not checks["find_sent with the thread id"].passed
    assert not checks["find_sent without a thread id"].passed
    assert clock.now - 1000.0 <= 3 * (60 + smoke.POLL_SECONDS)  # three lookups, each bounded
    assert max(clock.sleeps) <= smoke.POLL_SECONDS


async def test_a_reply_that_lands_in_a_new_thread_fails(
    smoke: ModuleType, gmail: FakeGmail
) -> None:
    base = _reader(smoke, gmail)

    async def wrong_message_id(message_id: str) -> Any:
        stored = await base(message_id)
        return smoke.Stored(
            headers=stored.headers | {"message-id": "<other@mail.gmail.com>"},
            labels=stored.labels,
        )

    checks = _by_name(await _run(smoke, gmail, read=wrong_message_id))

    assert not checks["reply joins the thread"].passed


async def test_a_failed_first_send_stops_the_run(smoke: ModuleType, gmail: FakeGmail) -> None:
    port = Wrapped(gmail)
    port.send_error = PermanentError("Gmail messages.send failed with HTTP 400")

    checks = await _run(smoke, gmail, port=port)

    [check] = checks
    assert check.name == "first mail sent"
    assert not check.passed
    assert "HTTP 400" in check.detail
    assert port.find_calls == []


async def test_nothing_is_deleted_or_relabelled(smoke: ModuleType, gmail: FakeGmail) -> None:
    port = Wrapped(gmail)  # modify_labels raises

    checks = await _run(smoke, gmail, port=port)

    assert all(check.passed for check in checks)
    assert len(gmail.messages) == 2
    source = SCRIPT.read_text()
    for word in ("modify_labels", ".delete(", ".trash(", "batchDelete", "TRASH"):
        assert word not in source


# --------------------------------------------------------------------------- main


def test_main_refuses_without_yes_and_touches_nothing(smoke: ModuleType) -> None:
    lines: list[str] = []

    def connect() -> Any:
        raise AssertionError("must not connect without --yes")

    assert smoke.main([], connect=connect, out=lines.append) == 2
    assert any("--yes" in line for line in lines)


def test_main_with_yes_runs_the_checks_and_prints_pass_or_fail(
    smoke: ModuleType, gmail: FakeGmail
) -> None:
    lines: list[str] = []

    code = smoke.main(["--yes"], connect=lambda: (gmail, _reader(smoke, gmail)), out=lines.append)

    assert code == 0
    results = [line for line in lines if line.startswith(("PASS", "FAIL"))]
    assert len(results) == len(smoke.CHECKS)
    assert all(line.startswith("PASS") for line in results)


def test_main_fails_cleanly_without_credentials(smoke: ModuleType) -> None:
    lines: list[str] = []

    def connect() -> Any:
        raise PermanentError("Missing environment variable(s): GOOGLE_REFRESH_TOKEN. Set them.")

    assert smoke.main(["--yes"], connect=connect, out=lines.append) == 1
    assert any("GOOGLE_REFRESH_TOKEN" in line for line in lines)
    assert not any("Traceback" in line for line in lines)


def test_main_exits_non_zero_when_a_check_fails(smoke: ModuleType, gmail: FakeGmail) -> None:
    port = Wrapped(gmail)
    port.misses_left = 10_000
    lines: list[str] = []
    clock = Clock()

    code = smoke.main(
        ["--yes"],
        connect=lambda: (port, _reader(smoke, gmail)),
        out=lines.append,
        clock=clock,
        sleep=clock.sleep,
    )

    assert code == 1
    assert any(line.startswith("FAIL") for line in lines)
