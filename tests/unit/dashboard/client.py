"""Test clients over ``create_app``, seeded stores and store doubles."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable

import httpx
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from assistant.dashboard.app import create_app
from assistant.domain.models import ApprovalRequest, ApprovalStatus, AuditEntry
from assistant.ports import Store
from assistant.store.memory import MemoryStore
from tests.unit.monitoring.builders import FixedClock, settings


def make_client(
    store: Store | None = None,
    *,
    clock: FixedClock | None = None,
    raise_server_exceptions: bool = True,
    **settings_values: object,
) -> TestClient:
    app = create_app(
        MemoryStore() if store is None else store,
        settings(**settings_values),
        clock=FixedClock() if clock is None else clock,
    )
    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


def seed(
    store: Store,
    entries: Iterable[AuditEntry] = (),
    approvals: Iterable[ApprovalRequest] = (),
) -> None:
    """Write through the store's normal methods, as the workflow would."""

    async def write() -> None:
        for entry in entries:
            await store.upsert_audit(entry)
        for request in approvals:
            await store.save_approval(request)

    asyncio.run(write())


def html(response: httpx.Response) -> BeautifulSoup:
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    return BeautifulSoup(response.text, "html.parser")


class FailingStore(MemoryStore):
    """Every read the dashboard makes raises ``error``."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    async def get_cursor(self) -> str | None:
        raise self.error

    async def get_audit(self, message_id: str) -> AuditEntry | None:
        raise self.error

    async def list_audit(self, limit: int = 100, offset: int = 0) -> list[AuditEntry]:
        raise self.error

    async def list_approvals(
        self, status: ApprovalStatus | None = None, limit: int | None = None
    ) -> list[ApprovalRequest]:
        raise self.error

    async def list_message_approvals(self, message_id: str) -> list[ApprovalRequest]:
        raise self.error


class CountingStore(MemoryStore):
    """Counts the audit list reads, to see when the metrics are recomputed."""

    def __init__(self) -> None:
        super().__init__()
        self.audit_reads = 0

    async def list_audit(self, limit: int = 100, offset: int = 0) -> list[AuditEntry]:
        self.audit_reads += 1
        return await super().list_audit(limit, offset)
