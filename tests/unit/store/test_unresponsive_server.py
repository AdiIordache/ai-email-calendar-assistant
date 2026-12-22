"""A server that stops answering, its connections still open, never hangs a store call.

Each case runs against a proxy that stops passing bytes on and, when
``TEST_POSTGRES_CONTAINER`` names the test server's container, against that container under
``docker pause``. In both, the kernel still answers TCP keepalives and the server cannot
run its own ``statement_timeout``: only a limit on the client's side ends the wait.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Protocol

import psycopg
import pytest
import pytest_asyncio
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from assistant.ports import TransientError
from assistant.store.migrate import migrate
from assistant.store.postgres import PostgresStore, create_pool
from tests.unit.store.builders import NOW, approval, audit_entry

pytestmark = pytest.mark.postgres

# Seconds. The pool settings under test, and how long a call may take with them: the wait
# for a connection or for one answer, plus slack for a busy machine.
WAIT = 1.0
BOUND = 4.0


class Server(Protocol):
    dsn: str

    async def freeze(self) -> None: ...
    async def thaw(self) -> None: ...


class FreezingProxy:
    """Passes bytes between clients and PostgreSQL, or holds them back while frozen."""

    def __init__(self, dsn: str) -> None:
        self._target = conninfo_to_dict(dsn)
        self._running = asyncio.Event()
        self._running.set()
        self._base = dsn
        self.dsn = ""

    async def freeze(self) -> None:
        self._running.clear()

    async def thaw(self) -> None:
        self._running.set()

    @contextlib.asynccontextmanager
    async def serve(self) -> AsyncIterator[FreezingProxy]:
        server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        self.dsn = make_conninfo(self._base, host="127.0.0.1", hostaddr="127.0.0.1", port=port)
        try:
            yield self
        finally:
            self._running.set()
            server.close()

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_reader, up_writer = await asyncio.open_connection(
            str(self._target["host"]), int(str(self._target["port"]))
        )
        await asyncio.gather(self._pump(reader, up_writer), self._pump(up_reader, writer))

    async def _pump(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError):
            while data := await reader.read(65536):
                await self._running.wait()
                writer.write(data)
                await writer.drain()
        writer.close()


class PausedContainer:
    """The test server's own container, stopped with ``docker pause``."""

    def __init__(self, dsn: str, name: str) -> None:
        self.dsn = dsn
        self._name = name

    async def freeze(self) -> None:
        await self._docker("pause")

    async def thaw(self) -> None:
        await self._docker("unpause")

    async def _docker(self, command: str) -> None:
        process = await asyncio.create_subprocess_exec(
            "docker", command, self._name, stdout=asyncio.subprocess.DEVNULL
        )
        assert await process.wait() == 0


@pytest_asyncio.fixture(params=["proxy", "container"])
async def server(
    request: pytest.FixtureRequest, postgres_store: PostgresStore, migrated_dsn: str
) -> AsyncIterator[Server]:
    """The test server behind something that can freeze it; thawed again at the end."""
    if request.param == "proxy":
        async with FreezingProxy(migrated_dsn).serve() as proxy:
            yield proxy
        return
    name = os.environ.get("TEST_POSTGRES_CONTAINER", "")
    if not name:
        pytest.skip("TEST_POSTGRES_CONTAINER is not set: name the test server's container")
    container = PausedContainer(migrated_dsn, name)
    try:
        yield container
    finally:
        with contextlib.suppress(AssertionError):  # already running
            await container.thaw()


async def seconds_until_transient(call: Awaitable[object]) -> float:
    start = time.monotonic()
    async with asyncio.timeout(30):
        with pytest.raises(TransientError):
            await call
    return time.monotonic() - start


async def until_blocked_by(holder: psycopg.AsyncConnection) -> None:
    """Return once another session waits for a lock that ``holder`` has."""
    query = "SELECT 1 FROM pg_locks WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))"
    async with asyncio.timeout(10):
        while await (await holder.execute(query)).fetchone() is None:
            pass


type Call = Callable[[PostgresStore], Awaitable[object]]


async def _locked(store: PostgresStore) -> None:
    async with store.lock("calendar:primary", wait_seconds=WAIT):
        pass


CALLS: dict[str, Call] = {
    "lock": _locked,
    "get_cursor": lambda s: s.get_cursor(),
    "first_time": lambda s: s.first_time("first_start", NOW),
    "ledger_begin": lambda s: s.ledger_begin("msg-1:send", "send"),
    "save_approval": lambda s: s.save_approval(approval()),
    "upsert_audit": lambda s: s.upsert_audit(audit_entry()),
    "record_auto_reply": lambda s: s.record_auto_reply("dana@example.com", NOW),
    "reserve_auto_reply": lambda s: s.reserve_auto_reply(
        "msg-1", "dana@example.com", NOW, since=NOW, limit=1
    ),
}


@pytest.mark.parametrize("call", [pytest.param(c, id=n) for n, c in CALLS.items()])
async def test_a_call_to_a_frozen_server_fails_in_time_and_the_pool_recovers(
    server: Server, call: Call
) -> None:
    pool = await create_pool(
        server.dsn, min_size=1, max_size=2, timeout=WAIT, statement_timeout=WAIT
    )
    try:
        store = PostgresStore(pool)
        await store.set_cursor("100")

        await server.freeze()
        first = await seconds_until_transient(call(store))
        second = await seconds_until_transient(call(store))
        await server.thaw()

        assert max(first, second) < BOUND
        async with asyncio.timeout(20):
            while True:  # each try is a caller's retry; the pool reconnects in between
                with contextlib.suppress(TransientError):
                    await call(store)
                    break
        assert await store.get_cursor() == "100"
    finally:
        await pool.close()


async def test_a_server_that_freezes_during_a_statement_is_given_up_in_time(
    server: Server, migrated_dsn: str
) -> None:
    # The statement is already running: it waits for a row lock when the server freezes.
    pool = await create_pool(server.dsn, timeout=WAIT, statement_timeout=WAIT)
    try:
        store = PostgresStore(pool)
        await store.set_cursor("100")
        async with await psycopg.AsyncConnection.connect(migrated_dsn) as holder:
            await holder.execute("SELECT value FROM kv FOR UPDATE")
            update = asyncio.create_task(store.set_cursor("200"))
            await until_blocked_by(holder)
            await server.freeze()

            assert await seconds_until_transient(update) < BOUND

            await server.thaw()
    finally:
        await pool.close()


async def test_a_cancelled_call_to_a_frozen_server_ends_at_once(server: Server) -> None:
    # An activity timeout, or a caller with a shorter limit of its own.
    pool = await create_pool(server.dsn, min_size=1, timeout=20, statement_timeout=20)
    try:
        async with pool.connection() as conn:
            await server.freeze()
            start = time.monotonic()
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.5):
                    await conn.execute("SELECT 1")
            assert time.monotonic() - start < BOUND / 2
            await server.thaw()
    finally:
        await pool.close()


async def test_connecting_to_a_frozen_server_fails_in_time(server: Server) -> None:
    await server.freeze()

    assert await seconds_until_transient(create_pool(server.dsn, timeout=WAIT)) < BOUND


async def test_a_migration_run_against_a_frozen_server_fails_in_time(server: Server) -> None:
    await server.freeze()

    seconds = await seconds_until_transient(migrate(server.dsn, connect_timeout=2))

    assert seconds < BOUND


async def test_a_migration_that_waits_too_long_is_transient(migrated_dsn: str) -> None:
    # Another process holds the migration lock and never lets go.
    async with await psycopg.AsyncConnection.connect(migrated_dsn) as holder:
        await holder.execute("SELECT pg_advisory_lock(%s)", (int.from_bytes(b"asst-mig", "big"),))

        assert await seconds_until_transient(migrate(migrated_dsn, statement_timeout=0.5)) < BOUND


async def test_a_dsn_keeps_its_own_statement_timeout(migrated_dsn: str) -> None:
    options = f"{conninfo_to_dict(migrated_dsn)['options']} -c statement_timeout=1234"
    pool = await create_pool(make_conninfo(migrated_dsn, options=options))
    default = await create_pool(migrated_dsn)
    try:
        for each, expected in ((pool, "1234ms"), (default, "3s")):
            async with each.connection() as conn:
                cursor = await conn.execute("SHOW statement_timeout")
                assert await cursor.fetchone() == (expected,)
    finally:
        await pool.close()
        await default.close()
