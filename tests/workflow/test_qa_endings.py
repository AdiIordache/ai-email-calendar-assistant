"""QA round 2 of slice 9: how a run ends when an offer is stale, a step runs out of time, the
message is deleted, or the approval request cannot be completed."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from assistant.domain.models import (
    ActionStatus,
    ActionType,
    ApprovalMode,
    ApprovalStatus,
    ApprovalVerdict,
    Outcome,
    TimeSlot,
)
from assistant.ports import PermanentError, TransientError
from assistant.workflows.email_workflow import EmailWorkflow
from tests.unit.pipeline.support import make_classification, make_draft

from .harness import Run, _recorded, new_run, statuses
from .support import MANAGER, SENDER, RoleLLM, World
from .test_workflow_approval import SLOT, meeting_run

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]

SALES = make_classification(primary_label="SALES_OUTREACH")
REPLY = ActionType.SEND_DRAFTED_REPLY
HOUR = timedelta(hours=1)


# --------------------------------------------------------------------------- stale offers


async def _countered(temporal: WorkflowEnvironment) -> Run:
    run = await meeting_run(temporal)
    run.world.calendar.add_busy(SLOT, SLOT + HOUR, "Workshop")
    return run


async def _offered(run: Run) -> list[TimeSlot]:
    _, decided = await _recorded(await run.handle.fetch_history())
    assert decided.proposal is not None
    assert decided.proposal.alternatives
    return decided.proposal.alternatives


async def _assert_not_sent(run: Run) -> None:
    entry = await run.finish()
    assert run.world.gmail.sent_to(SENDER) == []
    assert entry.outcome is Outcome.NEEDS_REVIEW
    assert statuses(entry)[REPLY] is ActionStatus.FAILED
    assert entry.block_reasons == ["an offered time is no longer free"]
    notice = run.world.gmail.sent[-1]
    assert notice.to == MANAGER
    assert "was not sent" in notice.body_text
    [record] = [a for a in entry.actions if a.type is REPLY]
    assert record.detail
    assert record.detail in notice.body_text


async def test_an_offer_with_one_time_taken_meanwhile_is_not_sent(
    temporal: WorkflowEnvironment,
) -> None:
    run = await _countered(temporal)
    async with run.worker():
        await run.start()
        await run.asked()
        last = (await _offered(run))[-1]
        run.world.calendar.add_busy(last.start, last.end, "Confidential title")
        await run.answer(ApprovalVerdict.APPROVE)
        await _assert_not_sent(run)
    assert "Confidential" not in (await run.audit()).model_dump_json()
    assert "Confidential" not in run.world.gmail.sent[-1].body_text


async def test_an_offer_with_a_time_in_the_past_is_not_sent(temporal: WorkflowEnvironment) -> None:
    run = await _countered(temporal)
    async with run.worker():
        await run.start()
        await run.asked()
        await temporal.sleep(timedelta(hours=70))
        await run.answer(ApprovalVerdict.APPROVE)
        await _assert_not_sent(run)


async def test_an_offer_whose_times_are_all_free_is_sent(temporal: WorkflowEnvironment) -> None:
    run = await _countered(temporal)

    entry = await run.answered()

    assert len(run.world.gmail.sent_to(SENDER)) == 1
    assert entry.outcome is Outcome.COMPLETED


async def test_an_offer_that_already_went_out_is_not_checked_again(
    temporal: WorkflowEnvironment,
) -> None:
    """The answer to the send was lost: the reply is out, whatever the calendar says now."""
    run = await _countered(temporal)
    async with run.worker():
        await run.start()
        await run.asked()
        real = run.world.gmail.send

        async def sent_then_taken(mail: Any) -> Any:
            run.world.gmail.send = real  # type: ignore[method-assign]
            await real(mail)
            for slot in offered:
                run.world.calendar.add_busy(slot.start, slot.end, "Taken")
            raise TransientError("timed out")

        offered = await _offered(run)
        run.world.gmail.send = sent_then_taken  # type: ignore[method-assign]
        await run.answer(ApprovalVerdict.APPROVE)
        entry = await run.finish()

    assert entry.outcome is Outcome.COMPLETED
    assert len(run.world.gmail.sent_to(SENDER)) == 1


async def test_a_booking_that_is_held_back_says_why(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal)

    entry = await run.answered(before=lambda: run.world.calendar.add_busy(SLOT, SLOT + HOUR, "X"))

    assert entry.block_reasons == ["the approved time is no longer free"]


# --------------------------------------------------------------------------- one more budget


async def test_a_step_that_runs_out_of_attempts_gets_one_fresh_budget(
    temporal: WorkflowEnvironment,
) -> None:
    run = await new_run(temporal, llm=RoleLLM(SALES), retry_max_attempts=3)
    run.world.gmail.fail_next("modify_labels", TransientError("503"), times=5)

    entry = await run.handled()

    assert entry.outcome is Outcome.COMPLETED
    assert entry.retried_steps == ["change_labels"]


async def test_the_second_budget_is_the_last(temporal: WorkflowEnvironment) -> None:
    llm = RoleLLM(TransientError("503"))
    run = await new_run(temporal, llm=llm, retry_max_attempts=3)

    entry = await run.handled()

    assert len(llm.requests) == 6
    assert entry.outcome is Outcome.NEEDS_REVIEW
    assert entry.retried_steps == ["classify"]


async def test_a_permanent_error_gets_no_second_budget(temporal: WorkflowEnvironment) -> None:
    llm = RoleLLM(PermanentError("400"))
    run = await new_run(temporal, llm=llm)

    entry = await run.handled()

    assert len(llm.requests) == 1
    assert entry.retried_steps == []


async def test_a_worker_stop_longer_than_the_budget_does_not_cost_the_mail(
    temporal: WorkflowEnvironment,
) -> None:
    """The first step is scheduled and then no worker runs activities for two hours."""
    run = await new_run(temporal, llm=RoleLLM(SALES))
    async with Worker(
        temporal.client,
        task_queue=run.task_queue,
        workflows=[EmailWorkflow],
        max_cached_workflows=0,
    ):
        await run.start()
        await temporal.sleep(timedelta(minutes=90))
    async with run.worker():
        entry = await run.finish()

    assert entry.outcome is Outcome.COMPLETED
    assert entry.retried_steps == ["load_options"]


# --------------------------------------------------------------------------- deleted messages


async def test_a_message_deleted_while_it_is_handled_ends_as_completed(
    temporal: WorkflowEnvironment,
) -> None:
    run = await new_run(temporal, llm=RoleLLM(SALES))
    count = run.world.store.count_auto_replies

    async def deleted(*args: Any) -> int:
        run.world.gmail._mailbox.pop(run.message_id)
        return await count(*args)

    run.world.store.count_auto_replies = deleted  # type: ignore[method-assign]

    entry = await run.handled()

    assert entry.outcome is Outcome.COMPLETED
    assert "deleted" in entry.summary
    assert entry.error is None
    assert set(statuses(entry).values()) == {ActionStatus.SKIPPED}
    assert run.world.gmail.sent == []


# --------------------------------------------------------------------------- withdrawn requests


def _thread_not_stored(world: World) -> None:
    async def refused(*args: Any) -> None:
        raise PermanentError("the thread cannot be stored")

    world.store.set_approval_thread = refused  # type: ignore[method-assign]


def _send_unconfirmed(world: World) -> None:
    world.gmail.fail_after_send(TransientError("timed out"))
    world.gmail.fail_next("find_sent", TransientError("503"), times=99)


@pytest.mark.parametrize("trouble", [_thread_not_stored, _send_unconfirmed])
async def test_a_request_the_run_cannot_wait_for_is_withdrawn_openly(
    temporal: WorkflowEnvironment, trouble: Callable[[World], None]
) -> None:
    run = await meeting_run(temporal, retry_max_attempts=3)
    trouble(run.world)

    entry = await run.handled()

    assert (await run.request()).status is ApprovalStatus.EXPIRED
    [_, notice] = run.world.gmail.sent
    assert notice.to == MANAGER
    assert "withdrawn" in notice.body_text
    assert entry.outcome is Outcome.NEEDS_REVIEW
    assert entry.block_reasons == ["the approval request was withdrawn"]


async def test_a_request_that_was_never_mailed_leaves_no_open_request(
    temporal: WorkflowEnvironment,
) -> None:
    run = await meeting_run(temporal)

    async def refused(*args: Any) -> None:
        raise PermanentError("cannot be saved")

    run.world.store.save_approval = refused  # type: ignore[method-assign]

    entry = await run.handled()

    assert run.world.gmail.sent == []
    assert entry.outcome is Outcome.NEEDS_REVIEW


# --------------------------------------------------------------------------- no internal domains


async def test_urgent_mail_without_internal_domains_is_flagged_and_nothing_is_asked(
    temporal: WorkflowEnvironment,
) -> None:
    """INTERNAL_DOMAINS is empty by default: then nobody is internal, which is no error."""
    urgent = make_classification(primary_label="TASK", urgent=True)
    run = await new_run(temporal, llm=RoleLLM(urgent, make_draft()), internal_domains="")

    entry = await run.handled()

    assert run.world.gmail.labels_of(run.message_id) >= {"TASK", "URGENT", "STARRED"}
    assert [mail.to for mail in run.world.gmail.sent] == [MANAGER]  # the note, not a request
    assert await run.world.store.list_approvals() == []
    assert {action.mode for action in entry.actions} == {ApprovalMode.AUTO}
    assert entry.outcome is Outcome.COMPLETED
