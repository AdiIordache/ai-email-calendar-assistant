"""Repeated answers to an approval request: the first one counts, and only once."""

from __future__ import annotations

import asyncio

import pytest
from temporalio.testing import WorkflowEnvironment

from assistant.domain.models import ApprovalStatus, Outcome
from assistant.workflows.poller import RouteKind
from tests.workflow.support import MANAGER, OWN

from .test_poll_approvals import asked_inbox, notices

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]


@pytest.mark.parametrize("manager", [MANAGER, OWN])
@pytest.mark.parametrize("verdict", ["APPROVE", "REJECT"])
async def test_an_answer_routed_again_after_a_crash_is_not_called_late(
    temporal: WorkflowEnvironment, manager: str, verdict: str
) -> None:
    """The worker dies after the signal and before the ledger row. The run has acted on the
    answer by the time it is routed again: telling the manager that "your answer changed
    nothing, please handle the email yourself" would be false."""
    async with asked_inbox(temporal, manager_email=manager) as (inbox, message_id):
        reply = await inbox.manager_replies(verdict)
        await inbox.poll()
        entry = await inbox.finished(message_id)
        del inbox.store._ledger[f"{reply}:route"]  # type: ignore[attr-defined]

        again = await inbox.world.env.run(inbox.poller.route_message, reply)

    assert entry.outcome is Outcome.COMPLETED
    assert again.kind is RouteKind.SIGNALLED
    assert notices(inbox) == []


async def test_the_first_of_two_answers_in_one_poll_counts(
    temporal: WorkflowEnvironment,
) -> None:
    async with asked_inbox(temporal) as (inbox, message_id):
        await inbox.manager_replies("APPROVE")
        await inbox.manager_replies("REJECT")
        await inbox.poll()
        await inbox.finished(message_id)

    assert (await inbox.request()).status is ApprovalStatus.APPROVED
    assert len(inbox.world.calendar.created) == 1


async def test_two_polls_at_once_read_one_answer_once(temporal: WorkflowEnvironment) -> None:
    async with asked_inbox(temporal) as (inbox, message_id):
        await inbox.manager_replies("APPROVE")
        await asyncio.gather(*(inbox.poll() for _ in range(3)))
        await inbox.finished(message_id)

    assert notices(inbox) == []
    assert len(inbox.world.calendar.created) == 1
