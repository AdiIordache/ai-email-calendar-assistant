"""A mail client breaks threading: the answer still counts, with both proofs, in any thread."""

from __future__ import annotations

from typing import Any

import pytest
from temporalio.testing import WorkflowEnvironment

from assistant.domain.models import ApprovalStatus, Outcome
from tests.workflow.support import MANAGER, OWN, dmarc_pass

from .harness import MANAGER_VERIFIED, Inbox
from .test_poll_approvals import asked_inbox, notices

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]

EITHER_MANAGER = pytest.mark.parametrize("manager", [MANAGER, OWN])


async def new_thread(inbox: Inbox, body: str, **overrides: Any) -> str:
    """The manager's answer as a mail of its own, with the subject of the request."""
    request = (await inbox.store.list_approvals())[0]
    inside = inbox.settings.manager_is_inbox
    values: dict[str, Any] = {
        "subject": f"Re: [Assistant approval {request.token}] Call",
        "from_address": inbox.settings.manager_address,
        "headers": {} if inside else MANAGER_VERIFIED,
        "label_ids": ["SENT", "INBOX"] if inside else ["INBOX"],
        "body_text": body,
    }
    return inbox.deliver(**(values | overrides))


@EITHER_MANAGER
@pytest.mark.parametrize(
    ("verdict", "status"),
    [("APPROVE", ApprovalStatus.APPROVED), ("REJECT", ApprovalStatus.REJECTED)],
)
async def test_a_verdict_in_a_new_thread_is_obeyed_once(
    temporal: WorkflowEnvironment, manager: str, verdict: str, status: ApprovalStatus
) -> None:
    async with asked_inbox(temporal, manager_email=manager) as (inbox, message_id):
        await new_thread(inbox, verdict)
        summary = await inbox.poll()
        entry = await inbox.finished(message_id)

    assert (summary.signalled, summary.started) == (1, 0)
    assert entry.outcome is Outcome.COMPLETED
    assert (await inbox.request()).status is status
    assert len(inbox.world.calendar.created) == (verdict == "APPROVE")
    assert notices(inbox) == []


async def test_the_token_in_the_text_is_enough(temporal: WorkflowEnvironment) -> None:
    async with asked_inbox(temporal) as (inbox, message_id):
        token = (await inbox.request()).token
        await new_thread(inbox, f"APPROVE\n\n> Ref: {token}", subject="Re: your request")
        summary = await inbox.poll()
        await inbox.finished(message_id)
    assert summary.signalled == 1


async def test_the_thread_of_another_request_is_any_thread(temporal: WorkflowEnvironment) -> None:
    async with asked_inbox(temporal) as (inbox, first):
        old = await inbox.request()
        second = inbox.deliver()
        await inbox.poll()
        await inbox.handled(second, Outcome.AWAITING_APPROVAL)
        [new] = [r for r in await inbox.store.list_approvals() if r.message_id == second]
        await new_thread(
            inbox,
            f"REJECT\n\n> Ref: {new.token}",
            subject="Re: your request",
            thread_id=old.approval_thread_id,
        )
        summary = await inbox.poll()
        await inbox.finished(second)
        states = {r.message_id: r.status for r in await inbox.store.list_approvals()}

    assert summary.signalled == 1
    assert states == {first: ApprovalStatus.PENDING, second: ApprovalStatus.REJECTED}


@pytest.mark.parametrize(
    "forgery",
    [
        {"headers": {}},
        {"headers": dmarc_pass("attacker.example")},
        {"from_address": "m@attacker.example", "headers": dmarc_pass("attacker.example")},
        {"subject": "Re: [Assistant approval AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA] Call"},
        {"subject": "Re: Call"},
    ],
)
async def test_one_proof_is_not_enough(
    temporal: WorkflowEnvironment, forgery: dict[str, Any]
) -> None:
    async with asked_inbox(temporal) as (inbox, _):
        await new_thread(inbox, "APPROVE", **forgery)
        summary = await inbox.poll()
        assert (await inbox.request()).status is ApprovalStatus.PENDING

    assert (summary.signalled, summary.started) == (0, 1)  # somebody sees it, nothing obeys it
    assert inbox.world.calendar.created == []


async def test_a_verdict_that_names_two_requests_is_not_guessed(
    temporal: WorkflowEnvironment,
) -> None:
    async with asked_inbox(temporal) as (inbox, _):
        second = inbox.deliver()
        await inbox.poll()
        await inbox.handled(second, Outcome.AWAITING_APPROVAL)
        tokens = [f"> Ref: {r.token}" for r in await inbox.store.list_approvals()]
        await new_thread(inbox, "\n".join(["APPROVE", *tokens]), subject="Re: your requests")
        summary = await inbox.poll()
        states = {r.status for r in await inbox.store.list_approvals()}

    assert summary.signalled == 0
    assert states == {ApprovalStatus.PENDING}


async def test_outside_mail_is_no_approval_when_the_manager_is_the_inbox(
    temporal: WorkflowEnvironment,
) -> None:
    async with asked_inbox(temporal, manager_email=OWN) as (inbox, _):
        await new_thread(inbox, "APPROVE", label_ids=["INBOX"], headers=MANAGER_VERIFIED)
        summary = await inbox.poll()
        assert (await inbox.request()).status is ApprovalStatus.PENDING
    assert summary.signalled == 0


async def test_a_forwarded_request_is_no_answer(temporal: WorkflowEnvironment) -> None:
    """The manager asks a colleague: only a clear verdict counts outside the thread."""
    async with asked_inbox(temporal, manager_email=OWN) as (inbox, _):
        await new_thread(inbox, "What do you think?", label_ids=["SENT"])
        summary = await inbox.poll()
        assert (await inbox.request()).status is ApprovalStatus.PENDING

    assert summary.ignored_reasons == {"own_mail": 1, "not_in_inbox": 1}
    assert notices(inbox) == []


async def test_an_answer_to_a_closed_request_is_late(temporal: WorkflowEnvironment) -> None:
    async with asked_inbox(temporal) as (inbox, message_id):
        await inbox.manager_replies("REJECT")
        await inbox.poll()
        await inbox.finished(message_id)
        await new_thread(inbox, "APPROVE")
        await new_thread(inbox, "APPROVE")
        summary = await inbox.poll()

    assert (summary.late, summary.started) == (2, 0)
    assert len(notices(inbox)) == 1
    assert inbox.world.calendar.created == []
