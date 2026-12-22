"""Somebody removes a search attribute from the namespace while workers run."""

from __future__ import annotations

from typing import Any

import pytest
from temporalio.client import (
    Client,
    Interceptor,
    OutboundInterceptor,
    StartWorkflowInput,
    WorkflowHandle,
)
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment

from assistant.workflows.contracts import EMAIL_WORKFLOW
from assistant.workflows.poller import PollerActivities
from tests.builders import make_classification
from tests.workflow.support import RoleLLM

from .harness import started_inbox

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]


class _NoAttributes(Interceptor):
    """Refuses a start with search attributes, as a server does that does not know them."""

    def intercept_client(self, next: OutboundInterceptor) -> OutboundInterceptor:
        return _Refusing(next)


class _Refusing(OutboundInterceptor):
    async def start_workflow(self, input: StartWorkflowInput) -> WorkflowHandle[Any, Any]:
        if input.workflow == EMAIL_WORKFLOW and input.search_attributes:
            raise RPCError("no mapping defined", RPCStatusCode.INVALID_ARGUMENT, b"")
        return await super().start_workflow(input)


@pytest.mark.xfail(
    strict=True,
    reason="known limit: new mail is not started without the attribute, and is given up on "
    "after 10 polls (docs/operations.md, 'Finding runs in Temporal')",
)
async def test_new_mail_is_still_taken_on(temporal: WorkflowEnvironment) -> None:
    llm = RoleLLM(make_classification(primary_label="TASK"))
    inbox = await started_inbox(temporal, llm=llm, retry_max_attempts=2)
    inbox.poller = PollerActivities(inbox.world.deps, tag_runs=True)
    inbox.deliver()
    config = temporal.client.config() | {"interceptors": [_NoAttributes()]}

    async with inbox.new_worker(Client(**config)):  # type: ignore[arg-type]
        result = await inbox.poll()

    assert result.listed == 1
    assert result.started == 1
