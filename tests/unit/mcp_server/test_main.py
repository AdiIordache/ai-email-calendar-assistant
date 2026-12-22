"""``python -m assistant.mcp_server``: its settings, what it connects, how it fails to start."""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any

import pytest

import assistant.mcp_server.__main__ as command
from assistant.config import Settings
from assistant.mcp_server.triage import NEEDS_A_MODEL
from assistant.ports import PermanentError, TransientError
from assistant.resilience.guarded import GuardedLLM
from assistant.store.memory import MemoryStore
from tests.builders import make_settings
from tests.unit.mcp_server.support import error_text
from tests.unit.monitoring.builders import UNREACHABLE_DATABASE
from tests.unit.routing.test_logging_setup import _restored_loggers

__all__ = ["_restored_loggers"]
pytestmark = pytest.mark.usefixtures("_restored_loggers")  # main() configures the logging


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)  # no .env here
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("DATABASE_URL", UNREACHABLE_DATABASE)
    monkeypatch.setenv("LLM_MODEL", "some-model")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "PRIVATE-model-key")


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MCP_PORT", "http"),
        ("MCP_PORT", "70000"),
        ("MCP_ALLOWED_HOSTS", "*"),
        ("LOG_LEVEL", "loud"),
        ("ANTHROPIC_API_KEY", ""),
        ("WORKING_DAYS", "9"),
    ],
)
def test_a_wrong_setting_stops_the_start_and_is_named(
    name: str, value: str, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(name, value)
    assert command.main([]) == 1
    out, err = capfd.readouterr()
    assert name in out + err
    assert "PRIVATE" not in out + err


@pytest.mark.parametrize("arguments", [[], ["--stdio"]])
def test_without_a_database_the_process_ends_and_says_so(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    async def unreachable(*_: Any, **__: Any) -> Any:
        raise TransientError("create_pool failed: connection refused")

    monkeypatch.setattr(command, "create_pool", unreachable)
    assert command.main(arguments) == 1
    out, err = capfd.readouterr()
    assert "create_pool failed" in out + err
    if arguments:
        assert out == ""  # on stdio only the protocol may write there


class _Pool:
    closed = False

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def pool(monkeypatch: pytest.MonkeyPatch) -> _Pool:
    pool = _Pool()

    async def create_pool(dsn: str, *, read_only: bool) -> _Pool:
        assert read_only
        return pool

    monkeypatch.setattr(command, "create_pool", create_pool)
    monkeypatch.setattr(command, "PostgresStore", lambda _: MemoryStore())
    return pool


async def test_the_tools_get_a_pool_that_cannot_write_and_it_is_closed(pool: _Pool) -> None:
    async with command.open_tools(make_settings(llm_model="m", anthropic_api_key="k")):
        assert not pool.closed
    assert pool.closed


async def test_with_the_development_bridge_only_the_dry_run_is_missing(pool: _Pool) -> None:
    settings = make_settings(llm_provider="bridge", llm_allow_dev_bridge=True)
    async with command.open_tools(settings) as tools:
        text = await error_text(tools, "triage_email", raw_message="From: a@b.example\n\nHi")
    assert NEEDS_A_MODEL in text


def test_a_failing_dry_run_cannot_close_the_circuit_of_the_worker() -> None:
    """The breaker state is in memory: in PostgreSQL the worker would share it."""
    model = command.dry_run_model(make_settings(llm_model="m", anthropic_api_key="k"))
    assert isinstance(model, GuardedLLM)
    assert type(model._breaker._store).__name__ == "MemoryBreakerStore"


async def test_a_port_in_use_is_a_clear_error(pool: _Pool) -> None:
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
        settings = make_settings(llm_model="m", anthropic_api_key="k", mcp_port=port)
        with pytest.raises(PermanentError, match=f"MCP_PORT {port}"):
            await command.run(settings, stdio=False)
