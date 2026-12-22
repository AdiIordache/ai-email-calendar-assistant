"""What the worker connects to: the services behind the activities, PostgreSQL and Temporal."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from importlib.resources import files

import psycopg
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter

from assistant.config import Settings
from assistant.ports import PermanentError, TransientError
from assistant.resilience.circuit import Breakers, OnChange
from assistant.resilience.rules import BreakerStore
from assistant.store.breakers import PostgresBreakerStore
from assistant.store.postgres import Pool, create_pool, database_error
from assistant.wiring import build_breakers
from assistant.workflows.deps import Deps, build_deps, log_transition

# What to do about a migration that ``pending_migrations`` names.
MIGRATE_HINT = "run python -m assistant.store.migrate"


@dataclass(frozen=True)
class Connections:
    """The dependencies of the activities, and what only the worker itself needs."""

    deps: Deps
    pool: Pool  # its own small one: the metrics must not take the activities' connections
    breaker_store: BreakerStore
    breakers: Breakers


@asynccontextmanager
async def connections(
    settings: Settings,
    *,
    on_circuit_change: OnChange | None = None,
    on_failover: Callable[[str], None] | None = None,
) -> AsyncIterator[Connections]:
    """Everything built from the settings, closed again at the end of the block.

    ``PermanentError`` for a setting that cannot work, ``TransientError`` when the database
    cannot be reached; nothing else is connected to here.
    """
    async with AsyncExitStack() as stack:
        try:
            building = build_deps(
                settings, on_circuit_change=on_circuit_change, on_failover=on_failover
            )
            deps = await stack.enter_async_context(building)
        except ValueError as error:  # a setting that the resilience policies refuse
            raise PermanentError(str(error)) from None
        except TransientError as error:  # only the database is opened here
            raise TransientError(f"no connection to PostgreSQL at DATABASE_URL: {error}") from None
        pool = await create_pool(settings.database_url, max_size=2)
        stack.push_async_callback(pool.close)
        store = PostgresBreakerStore(pool)
        breakers = build_breakers(settings, store, on_change=log_transition)
        yield Connections(deps, pool, store, breakers)


async def pending_migrations(pool: Pool) -> list[str]:
    """The migrations this version brings and the database has not seen."""
    names = {file.name for file in (files("assistant.store") / "migrations").iterdir()}
    wanted = {name for name in names if name.endswith(".sql")}
    try:
        async with pool.connection() as conn:
            cursor = await conn.execute("SELECT name FROM schema_migrations")
            applied = {row[0] for row in await cursor.fetchall()}
    except psycopg.errors.UndefinedTable:
        applied = set()
    except psycopg.Error as error:
        raise database_error(error, "read the applied migrations") from None
    return sorted(wanted - applied)


async def connect_temporal(settings: Settings) -> Client:
    """A client for the configured server; with an API key (Temporal Cloud) over TLS."""
    api_key = settings.temporal_api_key.strip() or None
    try:
        return await Client.connect(
            settings.temporal_address.strip(),
            namespace=settings.temporal_namespace.strip(),
            api_key=api_key,
            tls=api_key is not None,
            data_converter=pydantic_data_converter,
        )
    except RuntimeError as error:  # what the SDK raises when the first connection fails
        raise TransientError(f"no connection to Temporal at TEMPORAL_ADDRESS: {error}") from None
