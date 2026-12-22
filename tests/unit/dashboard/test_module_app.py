"""The module-level ``app`` for uvicorn: imports without a database, connects on startup."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import assistant.dashboard.app as dashboard_app
from assistant.config import Settings
from assistant.ports import TransientError
from assistant.store.breakers import MemoryBreakerStore
from assistant.store.memory import MemoryStore
from tests.unit.monitoring.builders import UNREACHABLE_DATABASE, settings

REPO = Path(__file__).resolve().parents[3]

# Fails the import if anything tries to open a connection or a pool.
_IMPORT_WITHOUT_DATABASE = textwrap.dedent(
    """
    import psycopg, psycopg_pool

    def refuse(*args, **kwargs):
        raise AssertionError("tried to reach a database at import time")

    psycopg.AsyncConnection.connect = refuse
    psycopg.Connection.connect = refuse
    psycopg_pool.AsyncConnectionPool.__init__ = refuse
    psycopg_pool.ConnectionPool.__init__ = refuse

    from fastapi import FastAPI
    import assistant.dashboard.app as module

    assert isinstance(module.app, FastAPI)
    print("imported")
    """
)


def test_importing_the_module_reaches_no_database() -> None:
    env = {**os.environ, "DATABASE_URL": UNREACHABLE_DATABASE}

    result = subprocess.run(  # noqa: S603 (our own interpreter and a fixed script)
        [sys.executable, "-c", _IMPORT_WITHOUT_DATABASE],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "imported"


def test_before_startup_the_module_app_answers_503_not_an_exception() -> None:
    client = TestClient(dashboard_app.app)  # no context manager: the lifespan does not run

    assert client.get("/").status_code == 503
    assert client.get("/healthz").status_code == 503


class _FakePool:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class _Wiring:
    """Stands in for the pool and the PostgreSQL store, recording how they were made."""

    def __init__(self, configured: Settings) -> None:
        self.settings = configured
        self.pool = _FakePool()
        self.store = MemoryStore()
        self.pool_args: tuple[Any, ...] = ()
        self.store_pool: object = None
        self.breaker_pool: object = None

    def get_settings(self) -> Settings:
        return self.settings

    async def create_pool(self, *args: Any, **kwargs: Any) -> _FakePool:
        self.pool_args = args
        return self.pool

    def postgres_store(self, pool: object) -> MemoryStore:
        self.store_pool = pool
        return self.store

    def postgres_breaker_store(self, pool: object) -> MemoryBreakerStore:
        self.breaker_pool = pool
        return MemoryBreakerStore()


@pytest.fixture
def wiring(monkeypatch: pytest.MonkeyPatch) -> _Wiring:
    fake = _Wiring(settings(database_url="postgresql://dashboard@db.invalid:5432/assistant"))
    monkeypatch.setattr(dashboard_app, "get_settings", fake.get_settings)
    monkeypatch.setattr(dashboard_app, "create_pool", fake.create_pool)
    monkeypatch.setattr(dashboard_app, "PostgresStore", fake.postgres_store)
    monkeypatch.setattr(dashboard_app, "PostgresBreakerStore", fake.postgres_breaker_store)
    return fake


def test_startup_opens_the_pool_from_the_settings_and_shutdown_closes_it(wiring: _Wiring) -> None:
    with TestClient(dashboard_app.app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/").status_code == 200
        assert wiring.pool_args == ("postgresql://dashboard@db.invalid:5432/assistant",)
        assert wiring.store_pool is wiring.pool
        assert wiring.breaker_pool is wiring.pool
        assert 'id="connections"' in client.get("/").text
        assert not wiring.pool.closed

    assert wiring.pool.closed
    assert TestClient(dashboard_app.app).get("/healthz").status_code == 503


def test_a_database_that_cannot_be_reached_stops_the_startup(
    wiring: _Wiring, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreachable(*args: Any, **kwargs: Any) -> _FakePool:
        raise TransientError("create_pool failed: OperationalError: connection refused")

    monkeypatch.setattr(dashboard_app, "create_pool", unreachable)

    with pytest.raises(TransientError), TestClient(dashboard_app.app):
        pass
