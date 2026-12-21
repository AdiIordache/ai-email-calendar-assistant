"""Several workers on one task queue share the work and repeat nothing."""

from __future__ import annotations

import asyncio

import pytest
from temporalio.testing import WorkflowEnvironment

from assistant.domain.models import Outcome
from tests.unit.pipeline.support import make_classification
from tests.workflow.support import dmarc_pass

from .harness import Inbox, LabelLLM, meeting, started_inbox

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]

LABELS = ["TASK", "INFO_ONLY", "SALES_OUTREACH", "MARKETING", "SPAM"]


async def _batch(temporal: WorkflowEnvironment) -> tuple[Inbox, dict[str, str]]:
    """One mail of each label, each from its own sender; message id by label."""
    answers = {label: make_classification(primary_label=label) for label in LABELS}
    answers["MEETING_REQUEST"] = meeting()
    inbox = await started_inbox(temporal, llm=LabelLLM(answers))
    ids = {
        label: inbox.deliver(
            subject=f"[{label}] hello",
            from_address=f"sender@{label.lower().replace('_', '-')}.example",
            headers=dmarc_pass(f"{label.lower().replace('_', '-')}.example"),
        )
        for label in answers
    }
    return inbox, ids


def _assert_nothing_twice(inbox: Inbox, ids: dict[str, str]) -> None:
    keys = inbox.gmail.send_keys
    assert len(keys) == len(set(keys)) == len(inbox.gmail.sent)
    assert len(inbox.world.calendar.created) == inbox.world.calendar.create_attempts == 1
    classified = [r for r in inbox.world.llm.requests if r.purpose == "classify"]  # type: ignore[attr-defined]
    assert len(classified) == len(ids)
    assert inbox.audited() == set(ids.values())
    for label, message_id in ids.items():
        assert label in inbox.gmail.labels_of(message_id)


async def _approve_and_finish(inbox: Inbox, ids: dict[str, str]) -> None:
    await inbox.handled(ids["MEETING_REQUEST"], Outcome.AWAITING_APPROVAL)
    await inbox.manager_replies("APPROVE")
    assert (await inbox.poll()).signalled == 1
    for message_id in ids.values():
        assert (await inbox.finished(message_id)).outcome is Outcome.COMPLETED


async def test_two_workers_share_a_batch(temporal: WorkflowEnvironment) -> None:
    inbox, ids = await _batch(temporal)
    async with inbox.worker(), await inbox.another_worker():
        polls = await asyncio.gather(inbox.poll(), inbox.poll())  # as if both were due
        await _approve_and_finish(inbox, ids)

    assert {poll.failed for poll in polls} == {0}
    _assert_nothing_twice(inbox, ids)


async def test_the_other_worker_finishes_when_one_stops_in_the_middle(
    temporal: WorkflowEnvironment,
) -> None:
    inbox, ids = await _batch(temporal)
    first, second = inbox.new_worker(), await inbox.another_worker()
    async with second:
        async with first:
            handle = await inbox.start_poll()
            await inbox.handled(ids["TASK"])  # the batch is under way
        with temporal.auto_time_skipping_disabled():
            await handle.result()
        await _approve_and_finish(inbox, ids)

    _assert_nothing_twice(inbox, ids)
