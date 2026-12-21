"""One Temporal time-skipping test server for all workflow tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

# Git-ignored; the server binary is downloaded here once and reused.
SERVER_DIR = Path(__file__).resolve().parents[2] / ".temporal-test"


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def temporal() -> AsyncIterator[WorkflowEnvironment]:
    SERVER_DIR.mkdir(exist_ok=True)
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter, download_dest_dir=str(SERVER_DIR)
    ) as environment:
        yield environment
