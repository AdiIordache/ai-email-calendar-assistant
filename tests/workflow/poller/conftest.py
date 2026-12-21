"""Leaves no run behind on the shared test server."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest_asyncio

from .harness import end_open_runs


@pytest_asyncio.fixture(autouse=True, loop_scope="session")
async def _no_open_runs() -> AsyncIterator[None]:
    yield
    await end_open_runs()
