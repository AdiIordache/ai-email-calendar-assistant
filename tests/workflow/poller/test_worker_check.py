"""``python -m assistant.worker --check``: one line per check, nothing changed."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import pytest

from assistant.config import Settings
from assistant.domain.models import LLMRequest, LLMResponse
from assistant.google.fake_gmail import FakeGmail
from assistant.ports import LLMClient, PermanentError, TransientError
from assistant.store.breakers import MemoryBreakerStore
from assistant.wiring import build_breakers
from assistant.worker.check import check
from assistant.worker.connections import Connections
from assistant.worker.process import main
from tests.unit.pipeline.support import make_settings
from tests.workflow.support import World
from tests.workflow.test_deps import COMPLETE

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]


class TinyLLM(LLMClient):
    def __init__(self, provider: str, asked: list[str], *, broken: bool = False) -> None:
        self.provider, self.asked, self.broken = provider, asked, broken

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.asked.append(self.provider)
        assert len(request.system) + len(request.user) < 200
        if self.broken:
            raise PermanentError("the key was rejected")
        usage = {"purpose": "check", "provider": self.provider, "model": "m", "prompt_version": "1"}
        return LLMResponse.model_validate({"data": {"ok": True}, "usage": usage})


class Stage:
    """The outside world of a check, all of it working until a test breaks a part."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **settings: Any) -> None:
        self.settings = make_settings(**(COMPLETE | settings))
        self.gmail = FakeGmail(self.settings.gmail_address)
        self.zone: str | Exception | None = "Europe/Berlin"
        self.missing: list[str] = []
        self.temporal: Exception | None = None
        self.asked: list[str] = []
        self.broken: set[str] = set()
        self.lines: list[str] = []
        monkeypatch.setattr("assistant.worker.check.connections", self._connections)
        monkeypatch.setattr("assistant.worker.check.pending_migrations", self._pending)
        monkeypatch.setattr("assistant.worker.check.check_temporal", self._temporal)
        monkeypatch.setattr("assistant.worker.check.read_calendar_zone", self._zone)
        monkeypatch.setattr("assistant.worker.check.build_llm_client", self._llm)

    @asynccontextmanager
    async def _connections(self, settings: Settings) -> AsyncIterator[Connections]:
        world = World(config=settings)
        world.gmail = self.gmail  # type: ignore[assignment]
        store = MemoryBreakerStore()
        breakers = build_breakers(settings, store)
        yield Connections(
            replace(world.deps, gmail=self.gmail),
            None,
            store,
            breakers,  # type: ignore[arg-type]
        )

    async def _pending(self, _: Any) -> list[str]:
        return self.missing

    async def _temporal(self, settings: Settings) -> str:
        if self.temporal is not None:
            raise self.temporal
        return "namespace default"

    async def _zone(self, *_: Any) -> str | None:
        if isinstance(self.zone, Exception):
            raise self.zone
        return self.zone

    def _llm(self, settings: Settings) -> LLMClient:
        provider = settings.llm_provider.value
        return TinyLLM(provider, self.asked, broken=provider in self.broken)

    async def check(self, *, llm: bool = False) -> bool:
        return await check(self.settings, llm=llm, report=self.lines.append)

    def statuses(self) -> dict[str, str]:
        return {name.rstrip(":"): status for status, name, *_ in map(str.split, self.lines)}


async def test_everything_works(monkeypatch: pytest.MonkeyPatch) -> None:
    stage = Stage(monkeypatch)
    assert await stage.check()
    assert stage.statuses() == dict.fromkeys(
        ["configuration", "database", "temporal", "gmail", "calendar"], "ok"
    )
    assert stage.asked == []  # the model costs money
    assert stage.gmail.sent == []


async def test_a_secret_too_weak_to_be_hidden_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    stage = Stage(monkeypatch, database_url="postgresql://w:hunter2@db/x")
    assert await stage.check()
    [warning] = [line for line in stage.lines if line.startswith("warning")]
    assert "DATABASE_URL" in warning
    assert "hunter2" not in "".join(stage.lines)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("database", "0006_next.sql"),
        ("temporal", "no answer"),
        ("gmail", "GMAIL_ADDRESS"),
        ("calendar", "no access"),
    ],
)
async def test_one_failure_is_shown_and_the_others_still_run(
    monkeypatch: pytest.MonkeyPatch, name: str, text: str
) -> None:
    stage = Stage(monkeypatch)
    match name:
        case "database":
            stage.missing = ["0006_next.sql"]
        case "temporal":
            stage.temporal = TransientError("no answer")
        case "gmail":
            stage.gmail = FakeGmail("someone.else@northwind.example")
        case _:
            stage.zone = PermanentError("no access")

    assert not await stage.check()

    assert [n for n, status in stage.statuses().items() if status == "FAILED"] == [name]
    [line] = [line for line in stage.lines if line.startswith("FAILED")]
    assert text in line
    assert "someone.else" not in line
    assert len(stage.lines) == 5


async def test_another_time_zone_is_a_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    stage = Stage(monkeypatch)
    stage.zone = "America/New_York"
    assert await stage.check()
    [line] = [line for line in stage.lines if line.startswith("warning")]
    assert "America/New_York" in line
    assert "MANAGER_TIMEZONE" in line


async def test_the_model_is_asked_on_both_endpoints_when_wanted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage = Stage(
        monkeypatch,
        llm_fallback_provider="anthropic",
        llm_fallback_model="m2",
        llm_fallback_api_key="test-key",
    )
    stage.broken = {"anthropic"}
    assert not await stage.check(llm=True)
    assert stage.asked == ["openai", "anthropic"]
    assert stage.statuses()["model"] == "ok"
    assert stage.statuses()["fallback"] == "FAILED"


async def test_without_a_fallback_only_the_primary_is_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage = Stage(monkeypatch)
    assert await stage.check(llm=True)
    assert stage.asked == ["openai"]


async def test_the_bridge_is_not_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    stage = Stage(monkeypatch, llm_provider="bridge", llm_allow_dev_bridge=True)
    assert not await stage.check(llm=True)
    assert stage.asked == []
    assert any("bridge" in line and line.startswith("FAILED") for line in stage.lines)


async def test_an_unreachable_database_skips_what_needs_it() -> None:
    lines: list[str] = []
    settings = make_settings(**(COMPLETE | {"temporal_address": "127.0.0.1:1"}))
    assert not await check(settings, llm=False, report=lines.append)
    assert [line.split()[0] for line in lines] == ["ok", "FAILED", "FAILED", "skipped", "skipped"]


async def test_a_missing_variable_ends_the_check() -> None:
    lines: list[str] = []
    settings = make_settings(**(COMPLETE | {"google_refresh_token": ""}))
    assert not await check(settings, llm=False, report=lines.append)
    [line] = lines
    assert line.startswith("FAILED")
    assert "GOOGLE_REFRESH_TOKEN" in line


async def test_the_command_ends_with_1_and_prints_a_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("METRICS_PORT", "none")
    assert main(["--check"]) == 1
    assert "METRICS_PORT" in capsys.readouterr().out


async def test_llm_belongs_to_check(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--llm"])
    assert "--check" in capsys.readouterr().err
