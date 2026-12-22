"""The MCP server over a seeded store, called through the SDK's in-memory client."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from mcp import Client
from mcp.types import CallToolResult, TextContent

from assistant.config import Settings
from assistant.domain.models import (
    ApprovalRequest,
    AuditEntry,
    LLMRequest,
    LLMResponse,
)
from assistant.mcp_server.server import build_server
from assistant.mcp_server.tools import Tools
from assistant.ports import LLMClient
from assistant.resilience.rules import BreakerStore
from assistant.store.breakers import MemoryBreakerStore
from assistant.store.memory import MemoryStore
from tests.builders import make_settings
from tests.unit.monitoring.builders import NOW


class ReadOnlyStore(MemoryStore):
    """What the tools may call answers from ``seeded``; every other method fails the test."""

    def __init__(self, seeded: MemoryStore) -> None:
        super().__init__()
        self._seeded = seeded

    def __getattribute__(self, name: str) -> Any:
        if name.startswith("_"):
            return super().__getattribute__(name)
        allowed = {"get_audit", "list_audit", "list_approvals", "list_message_approvals"}
        assert name in {*allowed, "ledger_get"}, f"the MCP server called {name}"
        return getattr(self._seeded, name)


class StalledStore(MemoryStore):
    """A database that accepts a query and never answers it."""

    async def _never(self, *_: object, **__: object) -> Any:
        await asyncio.Event().wait()

    get_audit = list_audit = list_approvals = ledger_get = _never


class _NoModelCall(LLMClient):
    """Fails the test when a tool asks the model without need."""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        raise AssertionError("the model was asked")


NO_MODEL_CALL = _NoModelCall()


async def seeded(
    entries: list[AuditEntry] | None = None, approvals: list[ApprovalRequest] | None = None
) -> MemoryStore:
    store = MemoryStore()
    for entry in entries or []:
        await store.upsert_audit(entry)
    for request in approvals or []:
        await store.save_approval(request)
    return store


def make_tools(
    store: MemoryStore | None = None,
    *,
    breakers: BreakerStore | None = None,
    llm: LLMClient | None = NO_MODEL_CALL,
    settings: Settings | None = None,
    now: datetime = NOW,
) -> Tools:
    return Tools(
        ReadOnlyStore(MemoryStore() if store is None else store),
        breakers or MemoryBreakerStore(),
        llm=llm,
        settings=settings or make_settings(),
        clock=lambda: now,
    )


@asynccontextmanager
async def connected(tools: Tools) -> AsyncIterator[Client]:
    async with Client(build_server(tools)) as client:
        yield client


async def call(tools: Tools, name: str, **arguments: Any) -> dict[str, Any]:
    """The structured result of one call, which must succeed."""
    async with connected(tools) as client:
        result = await client.call_tool(name, arguments)
    assert isinstance(result, CallToolResult)
    assert not result.is_error, result.content
    assert isinstance(result.structured_content, dict)
    return result.structured_content


async def error_text(tools: Tools, name: str, **arguments: Any) -> str:
    """The text of one call, which must end in a tool error."""
    async with connected(tools) as client:
        result = await client.call_tool(name, arguments)
    assert isinstance(result, CallToolResult)
    assert result.is_error
    assert result.structured_content is None
    (content,) = result.content
    assert isinstance(content, TextContent)
    return content.text
