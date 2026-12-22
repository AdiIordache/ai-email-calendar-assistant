"""The worker as it runs in production, on PostgreSQL: only Google and the model are fakes."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import psycopg
import pytest
from temporalio import activity
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from assistant.config import Settings
from assistant.domain.ids import workflow_id
from assistant.domain.models import (
    ActionStatus,
    ActionType,
    ApprovalStatus,
    AuditEntry,
    LLMRequest,
    Outcome,
    OutgoingEmail,
    SentMessage,
)
from assistant.google.fake_calendar import FakeCalendar
from assistant.llm.bridge import list_pending, store_answer
from assistant.llm.factory import build_llm_client
from assistant.ports import TransientError
from assistant.resilience.guarded import GuardedCalendar, GuardedGmail, GuardedLLM
from assistant.resilience.rules import CALENDAR, GMAIL, LLM, CircuitState
from assistant.store.breakers import PostgresBreakerStore
from assistant.store.postgres import Pool, PostgresStore
from assistant.wiring import build_breakers
from assistant.worker.process import run, serve
from assistant.workflows import activities as activity_module
from assistant.workflows import deps as workflow_deps
from tests.builders import (
    make_classification,
    make_draft,
    make_email,
    make_settings,
)
from tests.unit.store.support import fetch
from tests.workflow.poller.harness import Inbox, LabelLLM, UniqueGmail, meeting, new_inbox
from tests.workflow.support import ObservedPostgresStore, RoleLLM, dmarc_pass
from tests.workflow.test_deps import COMPLETE

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.workflow,
    pytest.mark.asyncio(loop_scope="session"),
]

PLAIN = ["TASK", "INFO_ONLY", "SALES_OUTREACH", "MARKETING", "SPAM"]
SECOND = "SECOND_MEETING"


class HangingGmail(UniqueGmail):
    """Can send a mail and never answer, so the worker is killed with the mail gone out."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.hang_to: str | None = None
        self.hanging = asyncio.Event()

    async def send(self, mail: OutgoingEmail) -> SentMessage:
        sent = await super().send(mail)
        if mail.to == self.hang_to:
            self.hang_to = None
            self.hanging.set()
            await asyncio.Future()
        return sent


class Stack:
    """An inbox handled by ``worker.serve`` over PostgreSQL."""

    def __init__(self, inbox: Inbox, pool: Pool) -> None:
        self.inbox, self.pool = inbox, pool
        self.breakers = PostgresBreakerStore(pool)
        self.gmail = HangingGmail(inbox.settings.gmail_address, clock=inbox.world.clock)
        inbox.gmail = inbox.world.gmail = self.gmail
        inbox.task_queue = inbox.settings.temporal_task_queue
        guards = build_breakers(inbox.settings, self.breakers, clock=inbox.world.clock)
        inbox.rebuild(
            gmail=GuardedGmail(self.gmail, guards[GMAIL]),
            calendar=GuardedCalendar(inbox.world.calendar, guards[CALENDAR]),
            llm=GuardedLLM(inbox.world.llm, guards[LLM]),
        )

    @asynccontextmanager
    async def worker(self) -> AsyncIterator[None]:
        stop = asyncio.Event()
        client = self.inbox.temporal.client
        serving = asyncio.create_task(serve(self.inbox.world.deps, self.breakers, client, stop))
        try:
            yield
        finally:
            stop.set()
            await serving

    def deliver(self, mark: str, sender: str | None = None) -> str:
        domain = f"{mark.lower().replace('_', '-')}.example"
        return self.inbox.deliver(
            subject=f"[{mark}] hello",
            from_address=sender or f"sender@{domain}",
            headers=dmarc_pass(domain),
        )

    async def answer(self, message_id: str, body: str) -> None:
        """The manager replies to the request about ``message_id``; one poll picks it up."""
        await self.inbox.handled(message_id, Outcome.AWAITING_APPROVAL)
        [request] = [
            r for r in await self.inbox.store.list_approvals() if r.message_id == message_id
        ]
        assert request.approval_thread_id is not None
        self.gmail.reply_from(
            self.inbox.settings.manager_address,
            request.approval_thread_id,
            body,
            headers=dmarc_pass("northwind.example"),
        )
        assert (await self.inbox.poll()).signalled == 1

    async def assert_ledger_complete(self, dsn: str) -> None:
        assert await fetch(dsn, "SELECT key FROM ledger WHERE completed_at IS NULL") == []
        [(rows,)] = await fetch(dsn, "SELECT count(*) FROM ledger")
        assert rows > 0


async def _stack(
    temporal: WorkflowEnvironment, pool: Pool, llm: Any = None, **settings: Any
) -> Stack:
    answers = {label: make_classification(primary_label=label) for label in PLAIN}
    answers["MEETING_REQUEST"], answers[SECOND] = meeting(day=13), meeting(day=14)
    inbox = await new_inbox(
        temporal,
        llm=llm or LabelLLM(answers),
        store=ObservedPostgresStore(pool),
        temporal_task_queue=f"stack-{uuid.uuid4()}",
        metrics_port=0,
        **settings,
    )
    stack = Stack(inbox, pool)
    async with stack.worker():
        assert (await inbox.poll()).listed == 0  # the first start is from "now"
    return stack


def _action(entry: AuditEntry, kind: ActionType) -> ActionStatus:
    [record] = [record for record in entry.actions if record.type is kind]
    return record.status


async def test_one_mail_of_each_label_an_approval_and_a_rejection(
    temporal: WorkflowEnvironment, pool: Pool, dsn: str
) -> None:
    stack = await _stack(temporal, pool)
    inbox, world = stack.inbox, stack.inbox.world
    ids = {mark: stack.deliver(mark) for mark in (*PLAIN, "MEETING_REQUEST", SECOND)}
    stack.gmail.fail_next("get_message", TransientError("one hiccup"))  # reaches the breaker

    async with stack.worker():
        assert (await inbox.poll()).started == len(ids)
        await stack.answer(ids["MEETING_REQUEST"], "APPROVE")
        await stack.answer(ids[SECOND], "REJECT")
        entries = {mark: await inbox.finished(message_id) for mark, message_id in ids.items()}
        assert (await inbox.poll()).started == 0  # what the assistant sent is not new mail

    assert {entry.outcome for entry in entries.values()} == {Outcome.COMPLETED}
    for mark in PLAIN:
        assert mark in stack.gmail.labels_of(ids[mark])
        assert mark in entries[mark].labels
    assert len(world.calendar.created) == 1
    booked = ActionType.CREATE_CALENDAR_EVENT
    assert _action(entries["MEETING_REQUEST"], booked) is ActionStatus.DONE
    assert _action(entries[SECOND], booked) is ActionStatus.REJECTED
    assert len(stack.gmail.sent_to("sender@meeting-request.example")) == 1
    assert stack.gmail.sent_to("sender@second-meeting.example") == []
    statuses = {r.message_id: r.status for r in await inbox.store.list_approvals()}
    assert statuses == {
        ids["MEETING_REQUEST"]: ApprovalStatus.APPROVED,
        ids[SECOND]: ApprovalStatus.REJECTED,
    }
    assert {entry.message_id for entry in await inbox.store.list_audit()} == set(ids.values())
    await stack.assert_ledger_complete(dsn)
    circuits = await stack.breakers.snapshot()
    assert circuits[GMAIL].state is CircuitState.CLOSED
    assert circuits[GMAIL].consecutive_failures == 0  # the success after the hiccup


async def test_a_worker_killed_in_the_middle_of_a_batch_repeats_nothing(
    temporal: WorkflowEnvironment, pool: Pool, dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = await _stack(temporal, pool)
    inbox, world = stack.inbox, stack.inbox.world
    ids = {mark: stack.deliver(mark) for mark in (*PLAIN, "MEETING_REQUEST")}
    stack.gmail.hang_to = inbox.settings.manager_address  # the approval request

    with monkeypatch.context() as patch:
        patch.setattr("assistant.worker.process.GRACEFUL_STOP", timedelta(0))
        async with stack.worker():
            polling = await inbox.start_poll()
            await asyncio.wait_for(stack.gmail.hanging.wait(), 30)
    assert (await inbox.store.list_approvals())[0].approval_thread_id is None  # not recorded

    inbox.rebuild()  # a new process: nothing in memory
    async with stack.worker():
        with temporal.auto_time_skipping_disabled():
            await polling.result()
        await inbox.poll()
        await stack.answer(ids["MEETING_REQUEST"], "APPROVE")
        for message_id in ids.values():
            assert (await inbox.finished(message_id)).outcome is Outcome.COMPLETED

    keys = [mail.message_id for mail in stack.gmail.sent]
    assert len(keys) == len(set(keys))
    assert len(stack.gmail.sent_to("sender@meeting-request.example")) == 1
    assert len(world.calendar.created) == world.calendar.create_attempts == 1
    assert {entry.message_id for entry in await inbox.store.list_audit()} == set(ids.values())
    await stack.assert_ledger_complete(dsn)


async def test_a_bridge_answer_may_take_longer_than_the_model_timeout(
    temporal: WorkflowEnvironment, pool: Pool, dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The development bridge: the model call waits, heartbeating, until a person answers."""
    monkeypatch.setattr(activity_module, "GOOGLE_CALL_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(activity_module, "_TIMEOUT_MARGIN_SECONDS", 0)
    bridge = {"llm_provider": "bridge", "llm_allow_dev_bridge": True, "database_url": dsn}
    normal = activity_module._run_options(make_settings(llm_timeout_seconds=1)).model_timeout
    waiting: list[float] = []
    long_enough = asyncio.Event()

    def heartbeat() -> None:
        activity.heartbeat()
        waiting.append(time.monotonic())
        if waiting[-1] - waiting[0] > normal.total_seconds() + 1:
            long_enough.set()

    llm = build_llm_client(make_settings(**bridge), on_wait=heartbeat)
    stack = await _stack(temporal, pool, llm=llm, llm_timeout_seconds=1, **bridge)
    inbox = stack.inbox
    message_id = stack.deliver("TASK")

    async with stack.worker():
        assert (await inbox.poll()).started == 1
        await asyncio.wait_for(long_enough.wait(), 30)
        run = temporal.client.get_workflow_handle(workflow_id(message_id))
        [pending] = (await run.describe()).raw_description.pending_activities
        assert pending.attempt == 1  # it did not time out
        assert pending.HasField("last_heartbeat_time")
        await _answer_as_the_script_does(dsn, "classify")
        entry = await inbox.finished(message_id)

    assert entry.outcome is Outcome.COMPLETED
    assert "TASK" in stack.gmail.labels_of(message_id)
    assert [(usage.provider, usage.model) for usage in entry.model_usage] == [
        ("bridge", "a person")
    ]


async def _answer_as_the_script_does(dsn: str, purpose: str) -> None:
    """``scripts/llm_bridge.py pending`` and ``answer``, without the files in between."""
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
        [pending] = await list_pending(conn)
        assert pending.request.purpose == purpose
        answer = make_classification(primary_label="TASK").model_dump(mode="json")
        await store_answer(conn, pending.id, answer, model="a person")


async def test_the_process_polls_on_its_schedule_until_it_is_stopped(
    pool: Pool, dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``worker.run`` itself: the real connections, schedule and clock."""
    address = os.environ.get("TEST_TEMPORAL_ADDRESS", "")
    if not address:
        pytest.skip("TEST_TEMPORAL_ADDRESS is not set: the test server has no schedules")
    schedule_id = f"test-{uuid.uuid4()}"
    settings = make_settings(
        **COMPLETE
        | {
            "database_url": dsn,
            "temporal_address": address,
            "temporal_namespace": "default",  # that of the client below
            "temporal_task_queue": schedule_id,
            "poll_interval_seconds": 1,
            "metrics_port": 0,
        }
    )
    gmail = UniqueGmail(settings.gmail_address)
    asked: list[LLMRequest] = []

    def model(_: Settings, **__: Any) -> RoleLLM:
        llm = RoleLLM(make_classification(primary_label="TASK"), make_draft())
        llm.requests = asked
        return llm

    monkeypatch.setattr("assistant.worker.schedule.POLL_SCHEDULE_ID", schedule_id)
    monkeypatch.setattr(workflow_deps, "GmailAdapter", lambda *_, **__: gmail)
    monkeypatch.setattr(workflow_deps, "CalendarAdapter", lambda *_, **__: FakeCalendar())
    monkeypatch.setattr(workflow_deps, "build_llm_client", model)
    store = PostgresStore(pool)
    stop = asyncio.Event()
    running = asyncio.create_task(run(settings, stop))
    client = await Client.connect(address, data_converter=pydantic_data_converter)
    try:
        async with asyncio.timeout(60):
            await _until(lambda: store.get_cursor(), running)  # the first poll, from "now"
            email = make_email(message_id="", thread_id="", headers=dmarc_pass())
            message_id = gmail.deliver(email)
            await _until(lambda: _completed(store, message_id), running)
    finally:
        await client.get_schedule_handle(schedule_id).delete()
        stop.set()
        await running

    assert len(asked) == 1
    assert "TASK" in gmail.labels_of(message_id)


async def _completed(store: PostgresStore, message_id: str) -> bool:
    entry = await store.get_audit(message_id)
    return entry is not None and entry.outcome is Outcome.COMPLETED


async def _until(reached: Any, running: asyncio.Task[None]) -> None:
    while not await reached():
        if running.done():
            await running  # raises why
            pytest.fail("the worker stopped by itself")
        await asyncio.wait([running], timeout=0.1)
