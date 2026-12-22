"""A test server of its own for each module here, and no run left behind on it.

Signalling an ended run, as a late answer does, leaves the server unable to skip time for
the tests that come after, so the other workflow tests must not share it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest_asyncio
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from tests.workflow.conftest import SERVER_DIR, register_attributes

from .harness import end_open_runs


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def temporal() -> AsyncIterator[WorkflowEnvironment]:
    SERVER_DIR.mkdir(exist_ok=True)
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter, download_dest_dir=str(SERVER_DIR)
    ) as environment:
        await register_attributes(environment)
        yield environment


@pytest_asyncio.fixture(autouse=True, loop_scope="session")
async def _no_open_runs() -> AsyncIterator[None]:
    yield
    await end_open_runs()
