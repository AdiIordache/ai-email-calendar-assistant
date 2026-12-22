"""Fixtures for the circuit-breaker tests.

``breaker_store`` runs each behavioural test against both ``MemoryBreakerStore`` and
``PostgresBreakerStore``, so the in-memory store cannot drift from the real one. The
PostgreSQL side follows the store tests: it reads ``TEST_DATABASE_URL`` and is skipped when
that is unset; the session works in its own migrated schema, dropped at the end, and the
table is emptied before each test.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from typing import Any

import psycopg
import pytest
import pytest_asyncio

from assistant.ports import PermanentError, TransientError
from assistant.resilience.circuit import CircuitBreaker
from assistant.resilience.rules import BreakerMode, BreakerStore
from assistant.store.breakers import MemoryBreakerStore, PostgresBreakerStore
from assistant.store.migrate import migrate
from assistant.store.postgres import create_pool
from tests.unit.resilience.support import (
    POLICY,
    BreakerFactory,
    FakeClock,
    ForceMode,
    StoreKit,
    UnavailableStore,
)
from tests.unit.store.support import ScratchSchema, database_url, scratch_schema

# The operator's statement from docs/resilience.md, with the time as a parameter.
FORCE_MODE_SQL = """
INSERT INTO circuit_breakers (name, state, mode, updated_at)
VALUES (%(name)s, 'closed', %(mode)s, %(now)s)
ON CONFLICT (name) DO UPDATE SET mode = EXCLUDED.mode, updated_at = EXCLUDED.updated_at
"""


def postgres_force(dsn: str) -> ForceMode:
    async def force(name: str, mode: BreakerMode, now: datetime) -> None:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
            await conn.execute(FORCE_MODE_SQL, {"name": name, "mode": mode.value, "now": now})

    return force


def memory_force(store: MemoryBreakerStore) -> ForceMode:
    async def force(name: str, mode: BreakerMode, now: datetime) -> None:
        store.set_mode(name, mode, now=now)

    return force


@pytest.fixture(scope="session")
def breaker_schema() -> Iterator[ScratchSchema]:
    with scratch_schema() as schema:
        yield schema


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def breaker_dsn(breaker_schema: ScratchSchema) -> str:
    dsn = breaker_schema.dsn()
    await migrate(dsn)
    return dsn


@pytest_asyncio.fixture
async def postgres_kit(breaker_dsn: str) -> AsyncIterator[StoreKit]:
    pool = await create_pool(breaker_dsn, min_size=2, max_size=4)
    try:
        async with pool.connection() as conn:
            await conn.execute("TRUNCATE circuit_breakers")
        yield StoreKit(PostgresBreakerStore(pool), postgres_force(breaker_dsn))
    finally:
        await pool.close()


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.postgres)])
def store_kit(request: pytest.FixtureRequest) -> StoreKit:
    """Each store in turn: the behaviour under test must hold for both."""
    if request.param == "memory":
        memory = MemoryBreakerStore()
        return StoreKit(memory, memory_force(memory))
    postgres: StoreKit = request.getfixturevalue("postgres_kit")
    return postgres


@pytest.fixture
def breaker_store(store_kit: StoreKit) -> BreakerStore:
    return store_kit.store


@pytest.fixture
def force_mode(store_kit: StoreKit) -> ForceMode:
    return store_kit.force


@pytest_asyncio.fixture(
    params=[
        "memory-down",
        "memory-broken",
        pytest.param("postgres-down", marks=pytest.mark.postgres),
        pytest.param("postgres-broken", marks=pytest.mark.postgres),
    ]
)
async def unavailable_store(request: pytest.FixtureRequest) -> AsyncIterator[BreakerStore]:
    """A store whose database is down (transient) or broken (permanent: no table)."""
    match request.param:
        case "memory-down":
            yield UnavailableStore(TransientError)
        case "memory-broken":
            yield UnavailableStore(PermanentError)
        case "postgres-down":
            pool = await create_pool(database_url())
            await pool.close()
            yield PostgresBreakerStore(pool)
        case _:
            with scratch_schema() as schema:  # never migrated: circuit_breakers is missing
                pool = await create_pool(schema.dsn())
                try:
                    yield PostgresBreakerStore(pool)
                finally:
                    await pool.close()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def make_breaker(breaker_store: BreakerStore, clock: FakeClock) -> BreakerFactory:
    """Breakers on the store under test with the test policy and the fake clock."""

    def make(
        name: str = "gmail", store: BreakerStore | None = None, **options: Any
    ) -> CircuitBreaker:
        settings: dict[str, Any] = {"policy": POLICY, "clock": clock}
        settings.update(options)
        return CircuitBreaker(name, store if store is not None else breaker_store, **settings)

    return make
