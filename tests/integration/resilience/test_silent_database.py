"""The database, or the network to it, goes silent in the middle of a breaker operation."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator

import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from assistant.resilience.circuit import CircuitBreaker
from assistant.resilience.rules import CircuitState
from assistant.store.breakers import PostgresBreakerStore
from assistant.store.postgres import create_pool
from tests.unit.resilience.support import POLICY, T0, Dependency, FakeClock, admit, status

pytestmark = pytest.mark.postgres

TIMEOUT = 0.3


class Network:
    """A TCP relay to PostgreSQL that drops everything once the client sends ``cut_at``."""

    def __init__(self, dsn: str) -> None:
        parts = conninfo_to_dict(dsn)
        self._dsn = dsn
        self._target = (str(parts.get("host") or "localhost"), int(parts.get("port") or 5432))
        self._relays: set[asyncio.Task[None]] = set()
        self._writers: list[asyncio.StreamWriter] = []
        self.cut_at: bytes | None = None
        self.silent = False

    @contextlib.asynccontextmanager
    async def dsn(self) -> AsyncIterator[str]:
        server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            yield make_conninfo(self._dsn, host="127.0.0.1", port=port, sslmode="disable")
        finally:
            server.close()
            for relay in self._relays:
                relay.cancel()
            await asyncio.gather(*self._relays, return_exceptions=True)
            for writer in self._writers:
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        self._relays.add(asyncio.create_task(self._relay(reader, writer)))

    async def _relay(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream, to_server = await asyncio.open_connection(*self._target)
        self._writers.append(to_server)
        await asyncio.gather(
            self._pump(reader, to_server, watch=True), self._pump(upstream, writer, watch=False)
        )

    async def _pump(
        self, source: asyncio.StreamReader, sink: asyncio.StreamWriter, *, watch: bool
    ) -> None:
        with contextlib.suppress(OSError):
            while data := await source.read(65536):
                if watch and self.cut_at is not None and self.cut_at in data:
                    self.silent = True
                if not self.silent:
                    sink.write(data)
                    await sink.drain()


@contextlib.asynccontextmanager
async def cut_off_worker(dsn: str) -> AsyncIterator[tuple[Network, CircuitBreaker]]:
    network = Network(dsn)
    async with network.dsn() as relayed:
        pool = await create_pool(relayed, min_size=1, max_size=1)
        try:
            store = PostgresBreakerStore(pool, timeout_seconds=TIMEOUT)
            yield network, CircuitBreaker("gmail", store, POLICY, clock=FakeClock())
        finally:
            await pool.close(timeout=0.1)


@pytest.mark.parametrize("moment", [b"", b"INSERT INTO circuit_breakers", b"COMMIT"])
async def test_a_database_that_goes_silent_costs_a_call_only_the_timeout(
    dsn: str, moment: bytes
) -> None:
    """psycopg's own clean-up of a cancelled query waits up to 10 s more for the server."""
    dependency = Dependency()
    async with cut_off_worker(dsn) as (network, breaker):
        await breaker.call(dependency.returning())
        network.cut_at = moment

        started = time.monotonic()
        assert await breaker.call(dependency.returning("sent")) == "sent"
        elapsed = time.monotonic() - started

    assert dependency.calls == 2
    assert elapsed < TIMEOUT + 1.5


async def test_a_worker_cut_off_inside_its_transaction_does_not_keep_the_row_locked(
    dsn: str,
) -> None:
    """Otherwise the other workers run unguarded until the server notices the dead connection."""
    async with cut_off_worker(dsn) as (network, breaker):
        network.cut_at = b"UPDATE circuit_breakers"
        with pytest.raises(ConnectionResetError):
            await breaker.call(Dependency().raising(ConnectionResetError(104)))
        assert network.silent
        await asyncio.sleep(TIMEOUT)

        pool = await create_pool(dsn)
        try:
            other = PostgresBreakerStore(pool, timeout_seconds=2.0)
            assert (await admit(other, T0)).admitted
            assert (await status(other)).state is CircuitState.CLOSED
        finally:
            await pool.close()
