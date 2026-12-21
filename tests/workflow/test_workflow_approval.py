"""The approval flow: answers, deadlines, stray signals, a taken slot, restarts."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.testing import WorkflowEnvironment

from assistant.domain.models import (
    ActionStatus,
    ActionType,
    ApprovalStatus,
    ApprovalVerdict,
    Outcome,
)
from assistant.ports import PermanentError, TransientError
from assistant.workflows.contracts import APPROVAL_SIGNAL
from tests.unit.pipeline.support import (
    BERLIN_WINTER,
    RECEIVED_AT,
    make_classification,
    make_draft,
    make_meeting,
    proposed,
)

from .harness import Run, new_run, statuses
from .support import MANAGER, SENDER, RoleLLM

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]

APPROVE, REJECT = ApprovalVerdict.APPROVE, ApprovalVerdict.REJECT
SLOT = datetime(2027, 1, 13, 10, 0, tzinfo=BERLIN_WINTER)
EVENT, REPLY = ActionType.CREATE_CALENDAR_EVENT, ActionType.SEND_DRAFTED_REPLY


async def meeting_run(temporal: WorkflowEnvironment, **settings: Any) -> Run:
    classification = make_classification(
        primary_label="MEETING_REQUEST",
        meeting=make_meeting(proposed("2027-01-13T10:00", "Wednesday 13 January at 10:00")),
    )
    return await new_run(temporal, llm=RoleLLM(classification, make_draft()), **settings)


def nothing_reached_the_sender(run: Run) -> bool:
    return run.world.gmail.sent_to(SENDER) == [] and run.world.calendar.created == []


async def test_a_rejected_request_does_nothing(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal)

    entry = await run.answered(REJECT)

    assert nothing_reached_the_sender(run)
    assert statuses(entry)[EVENT] is ActionStatus.REJECTED
    assert statuses(entry)[REPLY] is ActionStatus.REJECTED
    assert entry.outcome is Outcome.COMPLETED
    assert (await run.request()).status is ApprovalStatus.REJECTED
    await run.assert_no_never_events(SENDER, approved=False)


async def test_one_reminder_and_then_the_request_expires(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal)

    entry = await run.handled()

    [asked, reminder, expired] = run.world.gmail.sent
    assert {mail.to for mail in run.world.gmail.sent} == {MANAGER}
    assert reminder.subject == expired.subject == f"Re: {asked.subject}"
    assert "Reminder" in reminder.body_text
    assert "expired" in expired.body_text
    times = [m.date - RECEIVED_AT for m in run.world.gmail.messages.values()][1:]
    assert timedelta(hours=24) <= times[1] < timedelta(hours=24, minutes=1)
    assert timedelta(hours=72) <= times[2] < timedelta(hours=72, minutes=1)
    assert nothing_reached_the_sender(run)
    assert statuses(entry)[EVENT] is ActionStatus.EXPIRED
    assert statuses(entry)[REPLY] is ActionStatus.EXPIRED
    assert (await run.request()).status is ApprovalStatus.EXPIRED
    await run.assert_no_never_events(SENDER, approved=False)


async def test_an_answer_after_the_reminder_still_counts(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal)
    async with run.worker():
        await run.start()
        await run.asked()
        await temporal.sleep(timedelta(hours=25))
        await run.world.gmail.wait_for_sent(2)
        await run.answer(APPROVE)
        entry = await run.finish()

    assert len(run.world.calendar.created) == 1
    assert len(run.world.gmail.sent) == 3  # request, one reminder, reply
    assert entry.outcome is Outcome.COMPLETED


async def test_no_reminder_when_it_would_come_after_the_expiry(
    temporal: WorkflowEnvironment,
) -> None:
    run = await meeting_run(temporal, approval_reminder_hours=48, approval_expiry_hours=24)

    await run.handled()

    assert len(run.world.gmail.sent) == 2  # request, expiry notice


async def test_an_answer_is_not_held_up_by_a_reminder_that_cannot_be_sent(
    temporal: WorkflowEnvironment,
) -> None:
    run = await meeting_run(temporal)
    async with run.worker():
        await run.start()
        await run.asked()
        run.world.gmail.fail_next("send", TransientError("503"), times=1)
        run.world.calendar.fail_next("list_events", TransientError("503"), times=1)
        await temporal.sleep(timedelta(hours=24, seconds=1))
        await run.answer(APPROVE)
        entry = await run.finish()

    assert entry.outcome is Outcome.COMPLETED
    assert len(run.world.calendar.created) == 1
    assert len(run.world.gmail.sent_to(SENDER)) == 1


async def test_no_reminder_once_the_manager_has_answered(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal, approval_reminder_hours=0.01)  # 36 seconds

    # Booking is retried for a minute, past the time the reminder was due.
    entry = await run.answered(
        before=lambda: run.world.calendar.fail_next("list_events", TransientError("503"), times=5)
    )

    assert entry.outcome is Outcome.COMPLETED
    assert len(run.world.gmail.sent) == 2  # request and reply


async def test_a_failed_reminder_does_not_end_the_wait(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal)
    async with run.worker():
        await run.start()
        await run.asked()
        run.world.gmail.fail_next("send", PermanentError("400"))
        await temporal.sleep(timedelta(hours=26))
        await run.answer(APPROVE)
        entry = await run.finish()

    assert entry.outcome is Outcome.COMPLETED
    assert entry.error is None


async def test_signals_that_do_not_answer_this_request_are_ignored(
    temporal: WorkflowEnvironment,
) -> None:
    run = await meeting_run(temporal)
    async with run.worker():
        await run.start()
        await run.asked()
        await run.answer(APPROVE, request_id="another-request")
        await run.answer(ApprovalVerdict.UNCLEAR)
        entry = await run.finish()

    assert nothing_reached_the_sender(run)
    assert statuses(entry)[EVENT] is ActionStatus.EXPIRED


async def test_only_the_first_answer_counts(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal)
    async with run.worker():
        await run.start()
        await run.asked()
    # No worker is running: both signals are waiting when the workflow goes on.
    await run.answer(REJECT)
    await run.answer(APPROVE)
    async with run.worker():
        entry = await run.finish()

    assert nothing_reached_the_sender(run)
    assert statuses(entry)[EVENT] is ActionStatus.REJECTED


async def test_a_repeated_approval_books_and_replies_once(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal)
    async with run.worker():
        await run.start()
        await run.asked()
    await run.answer(APPROVE)
    await run.answer(APPROVE)
    async with run.worker():
        await run.finish()

    assert len(run.world.calendar.created) == 1
    assert len(run.world.gmail.sent_to(SENDER)) == 1
    await run.assert_no_never_events(SENDER, approved=True)


async def test_an_answer_that_arrives_before_the_wait_is_honoured(
    temporal: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await meeting_run(temporal)
    set_thread = run.world.store.set_approval_thread

    async def answered_at_once(request_id: str, thread_id: str) -> None:
        await set_thread(request_id, thread_id)
        await run.answer(APPROVE)  # while the approval request activity is still running

    monkeypatch.setattr(run.world.store, "set_approval_thread", answered_at_once)

    entry = await run.handled()

    assert len(run.world.calendar.created) == 1
    assert len(run.world.gmail.sent) == 2  # no reminder: the answer was already there
    assert entry.outcome is Outcome.COMPLETED


async def test_a_slot_taken_before_the_approval_is_not_booked(
    temporal: WorkflowEnvironment,
) -> None:
    run = await meeting_run(temporal)

    entry = await run.answered(
        before=lambda: run.world.calendar.add_busy(SLOT, SLOT + timedelta(hours=1), "Board call")
    )

    assert nothing_reached_the_sender(run)
    notice = run.world.gmail.sent[-1]
    assert notice.to == MANAGER
    assert "conflicts with an existing event" in notice.body_text
    assert entry.outcome is Outcome.NEEDS_REVIEW
    assert statuses(entry)[EVENT] is ActionStatus.FAILED
    assert statuses(entry)[REPLY] is ActionStatus.SKIPPED
    assert "conflicts with an existing event" in (entry.error or "")
    assert "NeedsReview" in run.world.gmail.labels_of(run.message_id)
    assert "NeedsReview" in entry.labels


async def test_an_event_deleted_during_a_retry_is_handed_to_the_manager(
    temporal: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await meeting_run(temporal)
    calendar = run.world.calendar
    create = calendar.create_event

    async def lost_then_deleted(event: Any) -> str:
        monkeypatch.setattr(calendar, "create_event", create)
        await create(event)
        calendar.delete_event(event.event_id)
        raise TransientError("timed out")

    monkeypatch.setattr(calendar, "create_event", lost_then_deleted)

    entry = await run.answered()

    assert run.world.gmail.sent_to(SENDER) == []
    assert "create the calendar event: failed" in run.world.gmail.sent[-1].body_text
    assert entry.outcome is Outcome.NEEDS_REVIEW
    assert "deleted" in (entry.error or "")


async def test_a_new_worker_continues_a_waiting_run(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal)
    async with run.worker():
        await run.start()
        request = await run.asked()

    async with run.worker():
        await run.answer(APPROVE)
        entry = await run.finish()

    assert entry.outcome is Outcome.COMPLETED
    assert (await run.request()).token == request.token
    assert len(run.world.gmail.sent) == len(run.world.gmail.send_keys) == 2
    assert run.world.calendar.create_attempts == 1
    assert [r.purpose for r in _model_calls(run)] == ["classify", "draft"]


async def test_a_message_started_twice_is_handled_once(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal)
    async with run.worker():
        await run.start()
        await run.asked()
        with pytest.raises(WorkflowAlreadyStartedError):
            await run.temporal.client.start_workflow(
                "EmailWorkflow",
                id=run.handle.id,
                task_queue=run.task_queue,
            )
        await run.answer(APPROVE)
        await run.finish()
        handle = run.handle
        with pytest.raises(WorkflowAlreadyStartedError):
            await run.start()  # also after it finished
    assert handle.id == f"email-{run.message_id}"
    assert len(run.world.gmail.sent) == 2
    assert len(run.world.calendar.created) == 1


async def test_a_malformed_signal_does_not_disturb_the_run(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal)
    async with run.worker():
        await run.start()
        await run.asked()
        await run.handle.signal(APPROVAL_SIGNAL, {"verdict": "approve"})
        await run.answer(APPROVE)
        entry = await run.finish()

    assert entry.outcome is Outcome.COMPLETED


def _model_calls(run: Run) -> list[Any]:
    assert isinstance(run.world.llm, RoleLLM)
    return run.world.llm.requests
