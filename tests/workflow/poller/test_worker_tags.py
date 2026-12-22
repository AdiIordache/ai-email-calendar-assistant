"""Whether a worker tags the runs it starts: only in a namespace that has the attributes."""

from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Any

import pytest
from temporalio.api.enums.v1 import IndexedValueType
from temporalio.api.operatorservice.v1 import (
    ListSearchAttributesRequest,
    ListSearchAttributesResponse,
)
from temporalio.client import Client
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment

from assistant.worker import check
from assistant.worker.search_attributes import runs_can_be_tagged, tagging_problem
from assistant.workflows.poller import PollerActivities
from tests.builders import make_classification, make_settings
from tests.workflow.support import RoleLLM

from .harness import started_inbox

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


async def test_a_real_server_says_which_attributes_it_has() -> None:
    address = os.environ.get("TEST_TEMPORAL_ADDRESS", "")
    if not address:
        pytest.skip("TEST_TEMPORAL_ADDRESS is not set: the test server cannot list attributes")
    client = await Client.connect(address, namespace=f"missing-{uuid.uuid4()}")

    problem = await tagging_problem(client)  # the namespace does not exist

    assert problem is not None
    assert "NOT_FOUND" in problem
