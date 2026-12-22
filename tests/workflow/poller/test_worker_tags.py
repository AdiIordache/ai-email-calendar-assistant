"""Whether a worker tags the runs it starts: only in a namespace that has the attributes."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from typing import Any

import pytest
import pytest_asyncio
from temporalio.api.enums.v1 import IndexedValueType
from temporalio.api.operatorservice.v1 import (
    ListSearchAttributesRequest,
    ListSearchAttributesResponse,
)
from temporalio.api.sdk.v1 import WorkflowMetadata
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment

from assistant.worker import check
from assistant.worker.search_attributes import runs_can_be_tagged, tagging_problem
from assistant.workflows.poller import PollerActivities
from tests.builders import make_classification, make_draft, make_settings
from tests.workflow.support import RoleLLM

from .harness import meeting, started_inbox

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]

KEYWORD = IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD
BOOL = IndexedValueType.INDEXED_VALUE_TYPE_BOOL
ALL = {
    "AgentCategory": KEYWORD,
    "AgentOutcome": KEYWORD,
    "AgentApproval": KEYWORD,
    "AgentUrgent": BOOL,
}


class FakeServer:
    """A client whose namespace has these attributes, or that cannot say."""

    namespace = "mail"

    def __init__(self, found: dict[str, Any] | RPCError) -> None:
        self.found = found
        self.operator_service = self.workflow_service = self

    async def list_search_attributes(
        self, request: ListSearchAttributesRequest, **_: Any
    ) -> ListSearchAttributesResponse:
        assert request.namespace == "mail"
        if isinstance(self.found, RPCError):
            raise self.found
        return ListSearchAttributesResponse(custom_attributes=self.found)

    async def describe_namespace(self, *_: Any, **__: Any) -> None:
        return None


def _client(found: dict[str, Any] | RPCError) -> Any:
    return FakeServer(found)


def _refused() -> RPCError:
    return RPCError("secret details", RPCStatusCode.PERMISSION_DENIED, b"")


async def test_a_namespace_with_all_four(caplog: pytest.LogCaptureFixture) -> None:
    assert await tagging_problem(_client(ALL | {"Other": KEYWORD})) is None
    assert await runs_can_be_tagged(_client(ALL))
    assert caplog.records == []


async def test_a_missing_attribute_is_named_with_the_command_that_creates_it() -> None:
    problem = await tagging_problem(_client({k: v for k, v in ALL.items() if k != "AgentUrgent"}))

    assert problem is not None
    assert "AgentCategory" not in problem
    assert (
        "temporal operator search-attribute create --namespace mail --name AgentUrgent --type Bool"
        in problem
    )


async def test_an_attribute_of_another_type_is_named() -> None:
    problem = await tagging_problem(_client(ALL | {"AgentUrgent": KEYWORD}))

    assert problem is not None
    assert "AgentUrgent is not of type Bool" in problem
    assert "create" not in problem  # it exists: creating it would be refused


async def test_a_server_that_does_not_say_which_there_are() -> None:
    problem = await tagging_problem(_client(_refused()))

    assert problem is not None
    assert "PERMISSION_DENIED" in problem
    assert "secret details" not in problem


@pytest.mark.parametrize("found", [{}, {"AgentUrgent": KEYWORD}, _refused()])
async def test_the_worker_warns_once_and_does_not_tag(
    caplog: pytest.LogCaptureFixture, found: dict[str, Any] | RPCError
) -> None:
    assert not await runs_can_be_tagged(_client(found))

    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert json.loads(record.message)["event"] == "runs_not_tagged"


async def test_the_check_reports_it_as_a_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    async def connect(_: Any) -> Any:
        return client

    monkeypatch.setattr(check, "connect_temporal", connect)
    client = _client(ALL)
    assert await check.check_temporal(make_settings()) == "namespace mail"

    client = _client({})
    with pytest.raises(check._Warning, match=r"namespace mail; .*AgentCategory"):
        await check.check_temporal(make_settings())


# --------------------------------------------------------------------------- starting a run


async def _started(temporal: WorkflowEnvironment, *, tag_runs: bool) -> dict[str, Any]:
    inbox = await started_inbox(temporal, llm=RoleLLM(make_classification(primary_label="TASK")))
    inbox.poller = PollerActivities(inbox.world.deps, tag_runs=tag_runs)
    message_id = inbox.deliver()
    async with inbox.worker():
        await inbox.poll()
        await inbox.finished(message_id)
    described = await temporal.client.get_workflow_handle(f"email-{message_id}").describe()
    return {pair.key.name: pair.value for pair in described.typed_search_attributes}


async def test_a_tagging_worker_starts_tagged_runs(temporal: WorkflowEnvironment) -> None:
    found = await _started(temporal, tag_runs=True)

    assert found == {
        "AgentCategory": "TASK",
        "AgentOutcome": "completed",
        "AgentApproval": "none",
        "AgentUrgent": False,
    }


async def test_another_worker_starts_runs_without_attributes(temporal: WorkflowEnvironment) -> None:
    found = await _started(temporal, tag_runs=False)

    assert found == {}


# --------------------------------------------------------------------------- a real server


@pytest_asyncio.fixture(loop_scope="session")
async def server() -> Client:
    address = os.environ.get("TEST_TEMPORAL_ADDRESS", "")
    if not address:
        pytest.skip("TEST_TEMPORAL_ADDRESS is not set: the test server cannot list attributes")
    return await Client.connect(address, data_converter=pydantic_data_converter)


async def test_a_namespace_a_real_server_does_not_know(server: Client) -> None:
    config = server.config() | {"namespace": f"missing-{uuid.uuid4()}"}

    problem = await tagging_problem(Client(**config))  # type: ignore[arg-type]

    assert problem is not None
    assert "NOT_FOUND" in problem


async def test_a_real_server_finds_a_run_by_its_attributes_and_shows_its_card(
    server: Client,
) -> None:
    problem = await tagging_problem(server)
    if problem is not None:  # not created here: the namespace may be somebody's
        pytest.skip(problem)
    inbox = await started_inbox(
        WorkflowEnvironment.from_client(server),
        llm=RoleLLM(meeting().model_copy(update={"urgent": True}), make_draft()),
    )
    inbox.poller = PollerActivities(inbox.world.deps, tag_runs=True)
    message_id = inbox.deliver(subject="[Pay](https://evil.example/x) `now`")
    handle = server.get_workflow_handle(f"email-{message_id}")
    async with inbox.worker():
        await inbox.poll()
        await inbox.asked(message_id)
        query = (
            'AgentOutcome="awaiting_approval" AND AgentApproval="pending" AND AgentUrgent=true '
            f'AND AgentCategory="MEETING_REQUEST" AND WorkflowId="{handle.id}"'
        )
        async with asyncio.timeout(30):  # the list is written a moment after the run
            while (await server.count_workflows(query)).count != 1:  # noqa: ASYNC110
                await asyncio.sleep(0.1)
        metadata = await handle.query("__temporal_workflow_metadata", result_type=WorkflowMetadata)
        summary = await (await handle.describe()).static_summary()

    assert "- **Label:** MEETING_REQUEST, URGENT\n" in metadata.current_details
    assert "- **Approval:** pending since 20" in metadata.current_details
    assert "evil.example" not in metadata.current_details
    assert summary == "`sophie.laurent@fernhill.example`: `[Pay]([link] 'now'`"
