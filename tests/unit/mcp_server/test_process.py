"""The real process on a real database, asked by the SDK's client over both transports."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from mcp import Client, StdioServerParameters
from mcp.types import CallToolResult

from assistant.ports import PermanentError
from assistant.store.migrate import migrate
from assistant.store.postgres import PostgresStore, create_pool
from tests.unit.dashboard.builders import approval, audit_entry
from tests.unit.store.support import scratch_schema
from tests.unit.store.test_create_pool import unused_local_port

pytestmark = pytest.mark.postgres
COMMAND = ["-m", "assistant.mcp_server"]


@pytest.fixture
def dsn() -> Iterator[str]:
    with scratch_schema() as schema:
        yield schema.dsn()


@pytest_asyncio.fixture
async def environment(dsn: str) -> dict[str, str]:
    """The environment of a server whose database holds one email that waits for approval."""
    await migrate(dsn)
    pool = await create_pool(dsn)
    try:
        await PostgresStore(pool).upsert_audit(audit_entry("msg-1"))
        await PostgresStore(pool).save_approval(approval("r1", message_id="msg-1"))
    finally:
        await pool.close()
    return {
        "PATH": os.environ["PATH"],
        "DATABASE_URL": dsn,
        "LLM_PROVIDER": "bridge",
        "MCP_PORT": str(unused_local_port()),
    }


@pytest_asyncio.fixture
async def url(environment: dict[str, str], tmp_path: Path) -> AsyncIterator[str]:
    process = subprocess.Popen(  # noqa: ASYNC220, S603 (our own interpreter)
        [sys.executable, *COMMAND], env=environment, cwd=tmp_path, stdout=subprocess.PIPE
    )
    url = f"http://127.0.0.1:{environment['MCP_PORT']}"
    try:
        async with asyncio.timeout(30), httpx.AsyncClient() as client:
            while True:
                try:
                    assert (await client.get(f"{url}/healthz")).status_code == 200
                    break
                except httpx.TransportError:
                    assert process.poll() is None, "the server ended"
                    await asyncio.sleep(0.05)
        yield url
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=10)
        assert b'"event": "mcp_server_started"' in output
        assert b'"event": "mcp_tool_call"' in output
    finally:
        process.kill()
        process.wait()


async def _ask(client: Client) -> None:
    listed = await client.call_tool("list_emails", {})
    pending = await client.call_tool("list_pending_approvals", {})
    status = await client.call_tool("get_status", {})
    for result in (listed, pending, status):
        assert isinstance(result, CallToolResult)
        assert not result.is_error, result.content
    assert listed.structured_content["emails"][0]["approval"] == "pending"
    assert pending.structured_content["approvals"][0]["message_id"] == "msg-1"
    assert status.structured_content["emails_counted"] == 1


async def test_a_client_over_http(url: str) -> None:
    async with Client(f"{url}/mcp") as client:
        await _ask(client)


async def test_a_client_that_starts_the_server_itself(
    environment: dict[str, str], tmp_path: Path
) -> None:
    server = StdioServerParameters(
        command=sys.executable, args=[*COMMAND, "--stdio"], env=environment, cwd=tmp_path
    )
    async with Client(server) as client:
        await _ask(client)


async def test_the_database_refuses_a_write_of_a_read_only_pool(dsn: str) -> None:
    """Whatever the code of a tool did, PostgreSQL would not let it change anything."""
    await migrate(dsn)
    pool = await create_pool(dsn, read_only=True)
    try:
        store = PostgresStore(pool)
        assert await store.list_audit() == []
        with pytest.raises(PermanentError, match="read-only"):
            await store.upsert_audit(audit_entry())
    finally:
        await pool.close()
