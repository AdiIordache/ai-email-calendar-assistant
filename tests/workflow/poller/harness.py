"""One mailbox, polled by the real poll and email workflows over the fakes."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from temporalio.client import Client, WorkflowHandle
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.service import RPCError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from assistant.config import Settings
from assistant.domain.ids import workflow_id
from assistant.domain.models import (
    ApprovalRequest,
    AuditEntry,
    Classification,
    LLMRequest,
    LLMResponse,
    Outcome,
)
from assistant.workflows.activities import Activities
from assistant.workflows.contracts import POLL_WORKFLOW
from assistant.workflows.email_workflow import EmailWorkflow
from assistant.workflows.poll_workflow import PollInboxWorkflow
from assistant.workflows.poller import PollerActivities, PollSummary
from tests.builders import (
    answer,
    make_classification,
    make_draft,
    make_email,
    make_meeting,
    make_settings,
    proposed,
)
from tests.workflow.harness import ServerClock
from tests.workflow.support import (
    Observed,
    ObservedGmail,
    RoleLLM,
    World,
    dmarc_pass,
)

MANAGER_VERIFIED = dmarc_pass("northwind.example")


def meeting(day: int = 13, hour: int = 10) -> Classification:
    return make_classification(
        primary_label="MEETING_REQUEST",
        meeting=make_meeting(proposed(f"2027-01-{day:02d}T{hour:02d}:00", f"{day} January")),
    )


class LabelLLM(RoleLLM):
    """Classifies by the first ``[MARK]`` of ``answers`` that the prompt contains."""

    def __init__(self, answers: dict[str, Classification]) -> None:
        super().__init__(make_classification(primary_label="TASK"), make_draft())
        self.answers = answers

    async def complete(self, request: LLMRequest) -> LLMResponse:
        if request.purpose == "classify":
            for mark, classification in self.answers.items():
                if f"[{mark}]" in request.user:
                    self.requests.append(request)
                    return answer(classification, request.purpose)
        return await super().complete(request)


class UniqueGmail(ObservedGmail):
    """Message ids never repeat: the tests share one server, and with it the workflow ids."""

    def _new_id(self) -> str:
        return uuid.uuid4().hex[:16]


INBOXES: list[Inbox] = []  # of the running test

# Real seconds a test waits for an audit entry. A worker stopped in the middle of a workflow
# task leaves that task to Temporal's workflow task timeout (10 s by default) before another
# worker gets it, and 30 s was once too short on a slow CI machine. A passing test never
# comes near this limit.
_WAIT_SECONDS = 120


async def end_open_runs() -> None:
    """End what the test left waiting. The server is shared, and a run without a worker makes
    skipping hours in a later test very slow: its workflow task times out every ten seconds."""
    while INBOXES:
        inbox = INBOXES.pop()
        for message_id in inbox.gmail.messages:
            handle = inbox.temporal.client.get_workflow_handle(workflow_id(message_id))
            with suppress(RPCError):  # it has ended, or there never was one
                await handle.terminate()


class Inbox:
    """A world whose mailbox is polled. Cursor and history start at the first ``poll``."""

    def __init__(
        self,
        temporal: WorkflowEnvironment,
        clock: ServerClock,
        *,
        llm: RoleLLM | None = None,
        store: Observed | None = None,
        config: Settings | None = None,
        **settings: Any,
    ) -> None:
        self.temporal = temporal
        self.world = World(
            llm=llm or RoleLLM(meeting(), make_draft()),
            clock=clock,
            store=store,
            config=config or make_settings(**({"retry_initial_seconds": 0.01} | settings)),
        )
        self.gmail = UniqueGmail(self.world.settings.gmail_address, clock=clock)
        self.world.gmail = self.gmail
        self.rebuild(gmail=self.gmail)
        self.task_queue = f"poll-{uuid.uuid4()}"
        self.summaries: list[PollSummary] = []
        INBOXES.append(self)

    def rebuild(self, **ports: Any) -> None:
        """Build the activities again on changed ports."""
        self.world.deps = replace(self.world.deps, **ports)
        self.world.activities = Activities(self.world.deps)
        self.poller = PollerActivities(self.world.deps, on_poll=self._observe)

    def _observe(self, summary: PollSummary) -> None:
        self.summaries.append(summary)

    @property
    def store(self) -> Observed:
        return self.world.store

    @property
    def settings(self) -> Settings:
        return self.world.settings

    def new_worker(self, client: Client | None = None, **options: Any) -> Worker:
        return Worker(
            client or self.temporal.client,
            task_queue=self.task_queue,
            workflows=[EmailWorkflow, PollInboxWorkflow],
            activities=[*self.world.activities.all(), *self.poller.all()],
            max_cached_workflows=0,  # every step replays the history: finds non-determinism
            **options,
        )

    async def another_worker(self) -> Worker:
        """A second worker, on a connection of its own as in a second process."""
        client = await Client.connect(
            self.temporal.client.service_client.config.target_host,
            data_converter=pydantic_data_converter,
        )
        return self.new_worker(client)

    @asynccontextmanager
    async def worker(self) -> AsyncIterator[Worker]:
        async with self.new_worker() as worker:
            yield worker

    async def start_poll(self) -> WorkflowHandle[Any, PollSummary]:
        return await self.temporal.client.start_workflow(
            POLL_WORKFLOW,
            id=f"poll-{uuid.uuid4()}",
            task_queue=self.task_queue,
            result_type=PollSummary,
        )

    async def poll(self) -> PollSummary:
        """One run. Time is not skipped meanwhile, so no approval deadline passes."""
        handle = await self.start_poll()
        with self.temporal.auto_time_skipping_disabled():
            return await handle.result()

    # ----------------------------------------------------------------- mail

    def deliver(self, **overrides: Any) -> str:
        values: dict[str, Any] = {"message_id": "", "thread_id": "", "headers": dmarc_pass()}
        email = make_email(**(values | overrides))
        return self.gmail.deliver(email)

    async def request(self) -> ApprovalRequest:
        [request] = await self.store.list_approvals()
        return request

    async def manager_replies(self, body: str, **overrides: Any) -> str:
        """The manager answers in the approval thread, from the inbox or from outside."""
        thread_id = (await self.request()).approval_thread_id
        assert thread_id is not None
        inside = self.settings.manager_is_inbox
        values: dict[str, Any] = {
            "labels": ["SENT"] if inside else None,
            "headers": None if inside else MANAGER_VERIFIED,
        }
        return self.gmail.reply_from(
            self.settings.manager_address, thread_id, body, **(values | overrides)
        )

    # ----------------------------------------------------------------- waiting

    async def handled(self, message_id: str, *outcomes: Outcome) -> AuditEntry:
        """Wait for the message's audit entry with one of ``outcomes`` (default: any)."""
        wanted = set(outcomes) or set(Outcome)

        def found() -> AuditEntry | None:
            mine = (e for e in self.store.audits if e.message_id == message_id)
            return next((e for e in mine if e.outcome in wanted), None)

        async with self.store._changed, asyncio.timeout(_WAIT_SECONDS):
            await self.store._changed.wait_for(lambda: found() is not None)
        entry = found()
        assert entry is not None
        return entry

    async def finished(self, message_id: str) -> AuditEntry:
        """Wait, in real time, for the email workflow's end; its last audit entry."""
        await self.temporal.client.get_workflow_handle(workflow_id(message_id)).result()
        entry = await self.store.get_audit(message_id)
        assert entry is not None
        return entry

    async def expired(self, message_id: str) -> AuditEntry:
        """Let the reminder and the approval deadline of the message pass."""
        await self.temporal.sleep(timedelta(hours=73))
        return await self.finished(message_id)

    async def asked(self, message_id: str) -> ApprovalRequest:
        await self.handled(message_id, Outcome.AWAITING_APPROVAL)
        return await self.request()

    def audited(self) -> set[str]:
        return {entry.message_id for entry in self.store.audits}


async def new_inbox(temporal: WorkflowEnvironment, **options: Any) -> Inbox:
    return Inbox(temporal, ServerClock(await temporal.get_current_time()), **options)


async def started_inbox(temporal: WorkflowEnvironment, **options: Any) -> Inbox:
    """An inbox whose cursor is set, so what is delivered now is new."""
    inbox = await new_inbox(temporal, **options)
    async with inbox.worker():
        await inbox.poll()
    return inbox


def poll_lines(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    lines = [json.loads(r.message) for r in caplog.records if r.message.startswith("{")]
    return [line for line in lines if line["event"] == "poll_completed"]
