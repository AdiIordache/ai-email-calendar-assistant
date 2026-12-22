"""The real process on a real database, asked by the SDK's client over both transports."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from mcp import Client, StdioServerParameters
from mcp.types import CallToolResult

from assistant.ports import PermanentError
from assistant.store.migrate import migrate
from assistant.store.postgres import PostgresStore, create_pool
from tests.unit.monitoring.builders import approval, audit_entry
from tests.unit.store.support import scratch_schema
from tests.unit.store.test_create_pool import unused_local_port

pytestmark = pytest.mark.postgres
COMMAND = ["-m", "assistant.mcp_server"]
INITIALIZE = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "test", "version": "1"},
}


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
        assert process.stdout
        started = process.stdout.readline()  # it listens before it says so
        assert b'"event": "mcp_server_started"' in started
        async with httpx.AsyncClient() as client:
            assert (await client.get(f"{url}/healthz")).status_code == 200
        yield url
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=10)
        assert process.returncode == -signal.SIGTERM  # uvicorn stops, then raises it again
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


def test_on_stdio_only_protocol_messages_go_to_stdout(
    environment: dict[str, str], tmp_path: Path
) -> None:
    calls = [("get_email", {"message_id": "nobody"}), ("triage_email", {"raw_message": "x"})]
    requests: list[dict[str, Any]] = [
        {"id": 0, "method": "initialize", "params": INITIALIZE},
        {"method": "notifications/initialized"},
        *(
            {"id": n, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
            for n, (name, arguments) in enumerate(calls, 1)
        ),
    ]
    process = subprocess.Popen(  # noqa: S603 (our own interpreter)
        [sys.executable, *COMMAND, "--stdio"],
        env=environment,
        cwd=tmp_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert process.stdin
        assert process.stdout
        for request in requests:
            process.stdin.write(json.dumps({"jsonrpc": "2.0"} | request).encode() + b"\n")
        process.stdin.flush()
        answers = [json.loads(process.stdout.readline()) for _ in range(3)]
        rest, log = process.communicate(timeout=10)  # closes stdin: the client leaves
    finally:
        process.kill()
        process.wait()
    assert {answer["id"] for answer in answers} == {0, 1, 2}
    assert (process.returncode, rest) == (0, b"")
    assert log.count(b'"event": "mcp_tool_call"') == 2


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
