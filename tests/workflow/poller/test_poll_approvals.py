"""The manager's answers, from the mailbox to the waiting workflow."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from temporalio.testing import WorkflowEnvironment

from assistant.domain.ids import workflow_id
from assistant.domain.models import (
    ActionStatus,
    ActionType,
    ApprovalRequest,
    ApprovalStatus,
    Outcome,
    OutgoingEmail,
)
from assistant.ports import TransientError
from assistant.workflows.manager_answers import MAX_CLARIFICATIONS
from tests.workflow.harness import statuses
from tests.workflow.support import MANAGER, OWN, SENDER, dmarc_pass

from .harness import Inbox, started_inbox

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]

EITHER_MANAGER = pytest.mark.parametrize("manager", [MANAGER, OWN])


@asynccontextmanager
async def asked_inbox(
    temporal: WorkflowEnvironment, **options: Any
) -> AsyncIterator[tuple[Inbox, str]]:
    """An inbox with a worker, whose one meeting request waits for the manager; its id."""
    inbox = await started_inbox(temporal, **options)
    message_id = inbox.deliver()
    async with inbox.worker():
        await inbox.poll()
        await inbox.asked(message_id)
        yield inbox, message_id


def notices(inbox: Inbox) -> list[OutgoingEmail]:
    """Mail to the manager after the approval request itself."""
    return inbox.gmail.sent_to(inbox.settings.manager_address)[1:]


def assert_in_thread(inbox: Inbox, request: ApprovalRequest, count: int) -> None:
    thread = inbox.gmail.threads[str(request.approval_thread_id)]
    assert sum("x-assistant-key" in m.headers for m in thread) == count


@EITHER_MANAGER
async def test_an_approve_books_the_meeting_and_answers_the_sender(
    temporal: WorkflowEnvironment, manager: str
) -> None:
    async with asked_inbox(temporal, manager_email=manager) as (inbox, message_id):
        await inbox.manager_replies("APPROVE")
        summary = await inbox.poll()
        entry = await inbox.finished(message_id)

    assert summary.signalled == 1
    assert summary.started == 0
    assert entry.outcome is Outcome.COMPLETED
    assert len(inbox.world.calendar.created) == 1
    assert len(inbox.gmail.sent_to(SENDER)) == 1
    assert notices(inbox) == []


async def test_a_reject_does_nothing(temporal: WorkflowEnvironment) -> None:
    async with asked_inbox(temporal) as (inbox, message_id):
        await inbox.manager_replies("Reject.")
        summary = await inbox.poll()
        entry = await inbox.finished(message_id)

    assert summary.signalled == 1
    assert statuses(entry)[ActionType.CREATE_CALENDAR_EVENT] is ActionStatus.REJECTED
    assert inbox.world.calendar.created == []
    assert inbox.gmail.sent_to(SENDER) == []


@EITHER_MANAGER
async def test_an_unclear_answer_is_asked_about_and_a_later_approve_works(
    temporal: WorkflowEnvironment, manager: str
) -> None:
    async with asked_inbox(temporal, manager_email=manager) as (inbox, message_id):
        request = await inbox.request()
        await inbox.manager_replies("Which room is it?")
        unclear = await inbox.poll()
        await inbox.poll()  # reads the assistant's own question

        [question] = notices(inbox)
        assert (await inbox.request()).status is ApprovalStatus.PENDING
        assert_in_thread(inbox, request, 2)

        await inbox.manager_replies("APPROVE")
        await inbox.poll()
        entry = await inbox.finished(message_id)

    assert unclear.unclear == 1
    assert question.auto_submitted
    assert "APPROVE" in question.body_text
    assert "Which room" not in question.body_text
    assert entry.outcome is Outcome.COMPLETED
    assert len(inbox.world.calendar.created) == 1
    assert inbox.audited() == {message_id}


async def test_at_most_three_questions_are_asked(temporal: WorkflowEnvironment) -> None:
    async with asked_inbox(temporal) as (inbox, message_id):
        for number in range(MAX_CLARIFICATIONS + 2):
            await inbox.manager_replies(f"hm {number}")
            assert (await inbox.poll()).unclear == 1
        assert len(notices(inbox)) == MAX_CLARIFICATIONS == 3

        await inbox.manager_replies("APPROVE")
        await inbox.poll()
        await inbox.finished(message_id)

    assert len(inbox.world.calendar.created) == 1


async def test_the_mails_about_an_answer_are_worded_by_code_and_answer_it_in_its_thread(
    temporal: WorkflowEnvironment,
) -> None:
    async with asked_inbox(temporal) as (inbox, message_id):
        request = await inbox.request()
        unclear = await inbox.manager_replies("Which room is it?")
        await inbox.poll()
        await inbox.manager_replies("REJECT")
        await inbox.poll()
        await inbox.finished(message_id)
        late = await inbox.manager_replies("APPROVE")
        await inbox.poll()
        [asked, *_] = inbox.gmail.sent_to(inbox.settings.manager_address)
        answered = [await inbox.gmail.get_message(reply) for reply in (unclear, late)]

    expires = request.expires_at.astimezone(ZoneInfo(inbox.settings.manager_timezone))
    question, notice = notices(inbox)
    assert question.body_text == (
        "I could not read your answer, so nothing was done yet.\n"
        "Reply with only APPROVE or only REJECT on the first line.\n"
        f"The request expires on {expires:%Y-%m-%d %H:%M %Z}."
    )
    assert notice.body_text == (
        "This approval request was already rejected when your answer arrived.\n"
        "Your answer changed nothing. If something still has to be done, "
        "please handle the email yourself."
    )
    for mail, reply in zip((question, notice), answered, strict=True):
        assert mail.subject == f"Re: {asked.subject}"
        assert mail.thread_id == request.approval_thread_id
        assert mail.in_reply_to == reply.rfc822_message_id
        assert mail.references == [reply.rfc822_message_id]
        assert mail.auto_submitted


async def test_a_question_whose_answer_was_lost_is_not_sent_twice(
    temporal: WorkflowEnvironment,
) -> None:
    async with asked_inbox(temporal) as (inbox, _):
        await inbox.manager_replies("hm")
        inbox.gmail.fail_after_send(TransientError("timed out"))
        handle = await inbox.start_poll()
        await inbox.gmail.wait_for_sent(2)
        await temporal.sleep(60)  # past the retry, far from the reminder
        await handle.result()

    assert len(notices(inbox)) == 1


async def test_a_second_answer_gets_one_notice_and_changes_nothing(
    temporal: WorkflowEnvironment,
) -> None:
    async with asked_inbox(temporal) as (inbox, message_id):
        await inbox.manager_replies("APPROVE")
        await inbox.poll()
        await inbox.finished(message_id)
        await inbox.manager_replies("REJECT")
        late = await inbox.poll()
        await inbox.manager_replies("REJECT!")
        again = await inbox.poll()

    assert (late.late, late.signalled) == (1, 0)
    assert again.late == 1
    [notice] = notices(inbox)
    assert "approved" in notice.body_text
    assert (await inbox.request()).status is ApprovalStatus.APPROVED
    assert len(inbox.world.calendar.created) == 1


async def test_an_answer_after_the_expiry_is_late(temporal: WorkflowEnvironment) -> None:
    async with asked_inbox(temporal) as (inbox, message_id):
        await inbox.expired(message_id)
        await inbox.manager_replies("APPROVE")
        summary = await inbox.poll()

    assert summary.late == 1
    [_, _, notice] = notices(inbox)  # reminder, expired, late
    assert "expired" in notice.body_text
    assert inbox.world.calendar.created == []
    assert inbox.gmail.sent_to(SENDER) == []


async def test_an_answer_to_a_run_that_is_gone_is_late(temporal: WorkflowEnvironment) -> None:
    """The store still says pending, but nobody waits: an operator ended the run."""
    async with asked_inbox(temporal) as (inbox, message_id):
        await temporal.client.get_workflow_handle(workflow_id(message_id)).terminate()
        await inbox.manager_replies("APPROVE")
        summary = await inbox.poll()

    assert (summary.late, summary.signalled, summary.failed) == (1, 0, 0)
    assert len(notices(inbox)) == 1


@pytest.mark.parametrize(
    ("address", "headers", "reason"),
    [
        ("mallory@attacker.example", dmarc_pass("attacker.example"), "wrong_sender"),
        (MANAGER, {}, "unverified_sender"),
        (MANAGER, dmarc_pass("attacker.example"), "unverified_sender"),
    ],
)
async def test_a_forged_approval_is_neither_obeyed_nor_answered(
    temporal: WorkflowEnvironment, address: str, headers: dict[str, str], reason: str
) -> None:
    async with asked_inbox(temporal) as (inbox, message_id):
        thread_id = str((await inbox.request()).approval_thread_id)
        inbox.gmail.reply_from(address, thread_id, "APPROVE", headers=headers)
        summary = await inbox.poll()

    assert summary.ignored_reasons == {"own_mail": 1, reason: 1}
    assert (await inbox.request()).status is ApprovalStatus.PENDING
    assert len(inbox.gmail.sent) == 1
    assert inbox.audited() == {message_id}


async def test_an_answer_that_overtakes_the_record_of_the_thread_waits_for_it(
    temporal: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request was mailed, but the store does not know its thread yet."""
    async with asked_inbox(temporal) as (inbox, message_id):
        request = await inbox.request()
        known = inbox.store.get_approval_by_thread
        calls: list[str] = []

        async def late(thread_id: str) -> ApprovalRequest | None:
            calls.append(thread_id)
            return await known(thread_id) if len(calls) > 1 else None

        async def unlinked(*_: Any, **__: Any) -> list[ApprovalRequest]:
            return [request.model_copy(update={"approval_thread_id": None})]

        await inbox.manager_replies("APPROVE")
        monkeypatch.setattr(inbox.store, "get_approval_by_thread", late)
        with monkeypatch.context() as patch:
            patch.setattr(inbox.store, "list_approvals", unlinked)
            summary = await inbox.poll()
        entry = await inbox.finished(message_id)

    assert (summary.signalled, summary.started) == (1, 0)
    assert entry.outcome is Outcome.COMPLETED
