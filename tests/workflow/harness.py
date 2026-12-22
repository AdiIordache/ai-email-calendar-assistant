"""Runs the real workflow and activities over the fakes on Temporal's test server.

The server skips time only while a test waits for a workflow result (or sleeps through
the environment), so an approval can be given before the reminder is due.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from temporalio import activity
from temporalio.client import WorkflowHandle, WorkflowHistory
from temporalio.common import WorkflowIDReusePolicy
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from assistant.domain.ids import workflow_id
from assistant.domain.models import (
    ActionStatus,
    ActionType,
    ApprovalRequest,
    ApprovalVerdict,
    AuditEntry,
    Outcome,
)
from assistant.pipeline.decisions import Decided
from assistant.workflows.activities import Fetched
from assistant.workflows.contracts import (
    APPROVAL_SIGNAL,
    EMAIL_WORKFLOW,
    ApprovalDecision,
    EmailWorkflowInput,
    EmailWorkflowResult,
)
from assistant.workflows.email_workflow import EmailWorkflow
from assistant.workflows.tags import RunTags
from evals.effects import never_events_from_effects
from evals.never_events import never_events
from tests.builders import RECEIVED_AT

from .support import World

Handle = WorkflowHandle[Any, EmailWorkflowResult]


class ServerClock:
    """The scenario's time: ``start`` when the run is created, then as the server skips."""

    def __init__(self, server_start: datetime, start: datetime = RECEIVED_AT) -> None:
        self._server_start = server_start
        self._start = start

    def __call__(self) -> datetime:
        if not activity.in_activity():
            return self._start
        return self._start + (activity.info().started_time - self._server_start)


class Run:
    """One message in one world, and the workflow handling it."""

    def __init__(self, temporal: WorkflowEnvironment, world: World, message_id: str) -> None:
        self.temporal, self.world, self.message_id = temporal, world, message_id
        self.task_queue = f"test-{uuid.uuid4()}"
        self.tagged = False
        self._handle: Handle | None = None

    @property
    def handle(self) -> Handle:
        assert self._handle is not None
        return self._handle

    @asynccontextmanager
    async def worker(self) -> AsyncIterator[Worker]:
        async with Worker(
            self.temporal.client,
            task_queue=self.task_queue,
            workflows=[EmailWorkflow],
            activities=self.world.activities.all(),
            # Nothing is cached, so every step replays the history so far: a workflow that
            # is not deterministic fails here and not in production.
            max_cached_workflows=0,
        ) as worker:
            yield worker

    async def start(self) -> Handle:
        self._handle = await self.temporal.client.start_workflow(
            EMAIL_WORKFLOW,
            EmailWorkflowInput(message_id=self.message_id, tagged=self.tagged),
            id=workflow_id(self.message_id),
            task_queue=self.task_queue,
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            result_type=EmailWorkflowResult,
            search_attributes=RunTags().attributes() if self.tagged else None,
        )
        return self._handle

    async def finish(self) -> AuditEntry:
        """Wait for the result (skipping time); the last audit entry must agree with it."""
        result = await self.handle.result()
        entry = await self.audit()
        assert entry.outcome is result.outcome
        return entry

    async def handled(self) -> AuditEntry:
        """Start, run and finish the workflow on a worker of its own."""
        async with self.worker():
            await self.start()
            return await self.finish()

    async def answered(
        self,
        verdict: ApprovalVerdict = ApprovalVerdict.APPROVE,
        *,
        before: Callable[[], None] | None = None,
    ) -> AuditEntry:
        """Run to the approval request, answer it, and finish."""
        async with self.worker():
            await self.start()
            await self.asked()
            if before is not None:
                before()
            await self.answer(verdict)
            return await self.finish()

    async def asked(self) -> ApprovalRequest:
        await self.world.store.wait_for_outcome(Outcome.AWAITING_APPROVAL)
        return await self.request()

    async def request(self) -> ApprovalRequest:
        [request] = await self.world.store.list_approvals()
        return request

    async def answer(self, verdict: ApprovalVerdict, *, request_id: str | None = None) -> None:
        decision = ApprovalDecision(
            request_id=request_id or (await self.request()).request_id,
            verdict=verdict,
            reply_message_id="reply-1",
            received_at=RECEIVED_AT,
        )
        await self.handle.signal(APPROVAL_SIGNAL, decision)

    async def audit(self) -> AuditEntry:
        entry = await self.world.store.get_audit(self.message_id)
        assert entry is not None
        return entry

    # ----------------------------------------------------------------- checks

    async def assert_no_never_events(self, sender: str, *, approved: bool) -> None:
        """The eval's never-events, on the plan the run recorded and on its effects."""
        fetched, decided = await _recorded(await self.handle.fetch_history())
        found = never_events(fetched.signals, decided.decision, decided.plan)
        found += never_events_from_effects(
            self.world.gmail.sent,
            self.world.calendar.created,
            sender=sender,
            manager=self.world.settings.manager_address,
            approved=approved,
            plan=decided.plan,
        )
        assert found == []
        # FakeGmail refuses a second send of a key, which a retry could hide.
        went_out = [mail.message_id for mail in self.world.gmail.sent]
        assert len(went_out) == len(set(went_out))


async def _recorded(history: WorkflowHistory) -> tuple[Fetched, Decided]:
    """The results of the fetch and decide activities, read back from the history."""
    types: dict[str, Any] = {"fetch_and_analyse": Fetched, "decide": Decided}
    names: dict[int, str] = {}
    results: dict[str, Any] = {}
    for event in history.events:
        if event.HasField("activity_task_scheduled_event_attributes"):
            scheduled = event.activity_task_scheduled_event_attributes
            names[event.event_id] = scheduled.activity_type.name
        if event.HasField("activity_task_completed_event_attributes"):
            done = event.activity_task_completed_event_attributes
            name = names[done.scheduled_event_id]
            if name in types:
                [results[name]] = await pydantic_data_converter.decode(
                    done.result.payloads, [types[name]]
                )
    return results["fetch_and_analyse"], results["decide"]


async def new_run(
    temporal: WorkflowEnvironment,
    *,
    start: datetime = RECEIVED_AT,
    deliver: bool = True,
    email: dict[str, Any] | None = None,
    **world: Any,
) -> Run:
    """A world on the server's clock with one message in the inbox. Its id is new each time:
    the server is shared, and with it the workflow ids."""
    clock = ServerClock(await temporal.get_current_time(), start)
    message_id = uuid.uuid4().hex[:16]
    made = World(clock=clock, **world)
    if deliver:
        made.deliver(message_id=message_id, thread_id=message_id, **(email or {}))
    return Run(temporal, made, message_id)


def statuses(entry: AuditEntry) -> dict[ActionType, ActionStatus]:
    return {action.type: action.status for action in entry.actions}
