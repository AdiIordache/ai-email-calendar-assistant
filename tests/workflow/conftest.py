"""One Temporal time-skipping test server for all workflow tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from temporalio.api.enums.v1 import IndexedValueType
from temporalio.api.operatorservice.v1 import AddSearchAttributesRequest
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from assistant.workflows.tags import ATTRIBUTES

# Git-ignored; the server binary is downloaded here once and reused.
SERVER_DIR = Path(__file__).resolve().parents[2] / ".temporal-test"


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def temporal() -> AsyncIterator[WorkflowEnvironment]:
    SERVER_DIR.mkdir(exist_ok=True)
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter, download_dest_dir=str(SERVER_DIR)
    ) as environment:
        await register_attributes(environment)
        yield environment


async def register_attributes(environment: WorkflowEnvironment) -> None:
    """What the namespace job does for a real server."""
    types = {name: f"INDEXED_VALUE_TYPE_{kind.upper()}" for name, kind in ATTRIBUTES.items()}
    client = environment.client
    await client.operator_service.add_search_attributes(
        AddSearchAttributesRequest(
            namespace=client.namespace,
            search_attributes={name: IndexedValueType.Value(kind) for name, kind in types.items()},
        )
    )
