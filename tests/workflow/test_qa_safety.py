"""QA review of slice 9: secrets, parallel workers, and behaviour left open for a decision."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from assistant.domain.models import ActionStatus, ActionType, ApprovalVerdict, Outcome
from assistant.ports import EndpointUnavailableError, PermanentError, TransientError
from assistant.resilience import BreakerPolicy, CircuitBreaker, GuardedLLM, MemoryBreakerStore
from assistant.store.memory import MemoryStore
from assistant.workflows.activities import Activities
from assistant.workflows.email_workflow import EmailWorkflow
from tests.unit.pipeline.support import make_classification, make_draft, make_meeting, proposed

from .harness import Run, new_run
from .support import MANAGER, SENDER, RoleLLM, World
from .test_workflow_approval import SLOT, meeting_run

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]

SALES = make_classification(primary_label="SALES_OUTREACH")
BODY, DRAFT, LEAK = "body-marker-4711", "draft-marker-4712", "leak-marker-4713"


# --------------------------------------------------------------------------- secrets


def _nothing(world: World) -> None:
    pass


def _reply_refused(world: World) -> None:
    world.gmail.fail_next("send", PermanentError("400"))


def _reply_crashes(world: World) -> None:
    world.gmail.fail_next("send", ValueError(f"{LEAK} {BODY}"), times=99)


def _slot_taken(world: World) -> None:
    world.calendar.add_busy(SLOT, SLOT + timedelta(hours=1), f"{LEAK} confidential event title")


@pytest.mark.parametrize("trouble", [_nothing, _reply_refused, _reply_crashes, _slot_taken])
async def test_no_secret_or_content_reaches_the_logs_the_ledger_or_the_audit(
    temporal: WorkflowEnvironment,
    trouble: Callable[[World], None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    classification = make_classification(
        primary_label="MEETING_REQUEST",
        meeting=make_meeting(proposed("2027-01-13T10:00", "Wednesday 13 January at 10:00")),
    )
    draft = make_draft(body=f"Hello, {DRAFT}")
    run = await new_run(
        temporal, llm=RoleLLM(classification, draft), email={"body_text": f"Hi, {BODY}"}
    )

    with caplog.at_level(logging.INFO):
        entry = await run.answered(before=lambda: trouble(run.world))

    token = (await run.request()).token
    store = run.world.store
    assert isinstance(store, MemoryStore)
    shown = {
        "logs": "\n".join(f"{r.getMessage()} {r.exc_text or ''}" for r in caplog.records),
        "ledger": repr(store._ledger),
        "audit": entry.model_dump_json(),
    }
    for place, text in shown.items():
        for secret in (token, BODY, DRAFT, LEAK):
            assert secret not in text, (place, secret)


@pytest.mark.parametrize(
    ("error", "why"),
    [
        (EndpointUnavailableError(f"HTTP 401: API key rejected {LEAK}"), "authentication"),
        (TransientError(f"HTTP 503: {LEAK} {BODY}"), "5 failures in a row"),
        (TransientError(f"HTTP 429: {LEAK}", retry_after_seconds=3600), "asked to wait"),
    ],
)
async def test_an_open_circuit_names_its_reason_and_no_provider_text(
    temporal: WorkflowEnvironment, error: TransientError, why: str
) -> None:
    """The circuit was opened by another run: this one only ever meets it open."""
    run = await new_run(temporal, llm=RoleLLM(SALES), retry_budget_seconds=30)
    world = run.world
    policy = BreakerPolicy.from_settings(world.settings, call_timeout_seconds=60)
    breaker = CircuitBreaker("llm", MemoryBreakerStore(), policy, clock=world.clock)

    async def fails() -> None:
        raise error

    for _ in range(5):
        with pytest.raises(TransientError):
            await breaker.call(fails)
    world.deps = replace(world.deps, llm=GuardedLLM(world.llm, breaker))
    world.activities = Activities(world.deps)

    entry = await run.handled()

    assert entry.outcome is Outcome.NEEDS_REVIEW
    assert why in (entry.error or "")
    assert LEAK not in entry.model_dump_json()
    assert BODY not in entry.model_dump_json()


# --------------------------------------------------------------------------- two workers


async def test_two_workers_share_twelve_messages_without_a_duplicate(
    temporal: WorkflowEnvironment,
) -> None:
    first = await meeting_run(temporal)
    runs = [first]
    for number in range(1, 12):
        run = Run(temporal, first.world, f"{first.message_id}-{number}")
        run.task_queue = first.task_queue
        first.world.deliver(
            message_id=run.message_id,
            thread_id=run.message_id,
            from_address=f"guest{number}@fernhill.example",
        )
        runs.append(run)
    store, gmail = first.world.store, first.world.gmail

    # A second worker on its own connection. It shares the Activities object, and with it the
    # booking lock; two processes do not (test_qa_booking.py).
    client = await Client.connect(
        temporal.client.service_client.config.target_host, data_converter=pydantic_data_converter
    )
    other = Worker(
        client,
        task_queue=first.task_queue,
        workflows=[EmailWorkflow],
        activities=first.world.activities.all(),
        max_cached_workflows=0,
    )

    async with first.worker(), other:
        await asyncio.gather(*(run.start() for run in runs))
        await gmail.wait_for_sent(len(runs))
        for request in await store.list_approvals():
            run = next(r for r in runs if r.message_id == request.message_id)
            await run.answer(ApprovalVerdict.APPROVE, request_id=request.request_id)
        results = [await run.handle.result() for run in runs]

    # They all asked for the same half hour: one gets it, the others go to the manager.
    outcomes = [result.outcome for result in results]
    assert outcomes.count(Outcome.COMPLETED) == 1
    assert outcomes.count(Outcome.NEEDS_REVIEW) == len(runs) - 1
    assert len(first.world.calendar.created) == 1
    assert len(gmail.send_keys) == len(set(gmail.send_keys))
    assert len([mail for mail in gmail.sent if mail.to != MANAGER]) == 1


# --------------------------------------------------------------------------- open decisions


async def _second_pitch(temporal: WorkflowEnvironment, **settings: Any) -> tuple[Run, Run]:
    """Two different pitches from one address, the second an hour after the first."""
    first = await new_run(temporal, llm=RoleLLM(SALES), **settings)
    second = Run(temporal, first.world, f"{first.message_id}-2")
    second.task_queue = first.task_queue
    await first.handled()
    first.world.deliver(
        message_id=second.message_id, thread_id=second.message_id, subject="Another offer"
    )
    await second.handled()
    return first, second


async def test_every_sales_pitch_of_one_sender_is_declined(temporal: WorkflowEnvironment) -> None:
    first, second = await _second_pitch(temporal)

    assert len(first.world.gmail.sent_to(SENDER)) == 2
    assert (await second.audit()).block_reasons == []


async def test_a_pitch_over_the_daily_limit_says_why_it_got_no_decline(
    temporal: WorkflowEnvironment,
) -> None:
    first, second = await _second_pitch(temporal, auto_reply_daily_limit=1)

    assert len(first.world.gmail.sent_to(SENDER)) == 1
    entry = await second.audit()
    assert entry.block_reasons == ["automatic reply limit reached"]
    assert entry.outcome is Outcome.COMPLETED


async def test_a_reply_held_back_at_the_last_moment_is_skipped_and_explained(
    temporal: WorkflowEnvironment,
) -> None:
    """Another mail of the sender was answered between this one's plan and its reply."""
    run = await new_run(temporal, llm=RoleLLM(SALES), auto_reply_daily_limit=1)
    real = run.world.gmail.modify_labels

    async def meanwhile(message_id: str, add: list[str], remove: list[str]) -> None:
        await run.world.store.record_auto_reply(SENDER, run.world.clock())
        await real(message_id, add, remove)

    run.world.gmail.modify_labels = meanwhile  # type: ignore[method-assign]

    entry = await run.handled()

    assert run.world.gmail.sent == []
    [reply] = [a for a in entry.actions if a.type is ActionType.SEND_TEMPLATE_REPLY]
    assert (reply.status, reply.detail) == (ActionStatus.SKIPPED, "automatic reply limit reached")
    assert entry.block_reasons == ["automatic reply limit reached"]
    assert run.world.gmail.labels_of(run.message_id) == {"SALES_OUTREACH"}
    assert entry.outcome is Outcome.COMPLETED


@pytest.mark.xfail(
    strict=True,
    reason="open decision: only a booking is checked again on approval; a counter-proposal is "
    "sent although the times it offers are over",
)
async def test_a_counter_proposal_that_is_out_of_date_is_not_sent(
    temporal: WorkflowEnvironment,
) -> None:
    run = await meeting_run(temporal)
    run.world.calendar.add_busy(SLOT, SLOT + timedelta(hours=1), "Workshop")
    async with run.worker():
        await run.start()
        await run.asked()
        await temporal.sleep(timedelta(hours=70))
        run.world.calendar.add_busy(SLOT, SLOT + timedelta(days=30), "Leave")
        await run.answer(ApprovalVerdict.APPROVE)
        await run.finish()

    assert run.world.gmail.sent_to(SENDER) == []


@pytest.mark.xfail(
    strict=True,
    reason="open decision: a message deleted after it was classified ends as failed, one "
    "deleted a moment earlier as completed",
)
async def test_a_message_deleted_while_it_is_handled_ends_as_completed(
    temporal: WorkflowEnvironment,
) -> None:
    run = await new_run(temporal, llm=RoleLLM(SALES))
    decide = run.world.store.count_auto_replies

    async def deleted(address: str, since: datetime) -> int:
        run.world.gmail._mailbox.pop(run.message_id)
        return await decide(address, since)

    run.world.store.count_auto_replies = deleted  # type: ignore[assignment,method-assign]

    assert (await run.handled()).outcome is Outcome.COMPLETED
