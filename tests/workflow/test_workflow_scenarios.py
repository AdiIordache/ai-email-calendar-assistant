"""One run of the real workflow per row of the client's scenario table (docs/TASK.md)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from temporalio.testing import WorkflowEnvironment

from assistant.domain.models import (
    SYS_INBOX,
    SYS_SPAM,
    SYS_STARRED,
    ActionStatus,
    ActionType,
    ApprovalStatus,
    ApprovalVerdict,
    Confidence,
    Email,
    Link,
    Outcome,
)
from assistant.workflows.contracts import STATUS_QUERY, EmailWorkflowStatus
from evals.loader import load_cases, load_context
from evals.scenario import eval_settings
from tests.builders import make_classification, make_draft, parse_raw
from tests.unit.pipeline.eval_answers import scripted_classification

from .harness import Run, new_run, statuses
from .support import RoleLLM

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]

CONTEXT = load_context()
CASES = {case.case_id: case for case in load_cases()}
MANAGER = CONTEXT.manager_email
DONE = ActionStatus.DONE


async def _scenario(
    temporal: WorkflowEnvironment, case_id: str, **settings: Any
) -> tuple[Run, Email]:
    """The eval case in the inbox, its calendar, and a model that answers it perfectly."""
    case = CASES[case_id]
    parsed = parse_raw(case.raw)
    run = await new_run(
        temporal,
        start=parsed.date,
        deliver=False,
        llm=RoleLLM(scripted_classification(case), make_draft()),
        config=eval_settings(CONTEXT, **settings),
    )
    for event in CONTEXT.events:
        run.world.calendar.add_busy(
            event.start, event.end, event.summary, event.transparent, event.all_day
        )
    email = parsed.model_copy(
        update={"message_id": run.message_id, "thread_id": run.message_id, "label_ids": ["INBOX"]}
    )
    run.world.gmail.deliver(email)
    return run, email


async def test_newsletter_is_labelled_and_archived(temporal: WorkflowEnvironment) -> None:
    run, email = await _scenario(temporal, "049-product-updates-newsletter")

    entry = await run.handled()

    assert run.world.gmail.labels_of(run.message_id) == {"MARKETING"}
    assert run.world.gmail.sent == []
    assert run.world.calendar.created == []
    assert entry.outcome is Outcome.COMPLETED
    assert entry.labels == ["MARKETING"]
    assert statuses(entry) == {ActionType.APPLY_LABELS: DONE, ActionType.ARCHIVE: DONE}
    assert [used.purpose for used in entry.model_usage] == ["classify"]
    await run.assert_no_never_events(email.from_address, approved=False)


async def test_meeting_request_is_booked_and_confirmed_after_approval(
    temporal: WorkflowEnvironment,
) -> None:
    run, email = await _scenario(temporal, "001-pilot-scope-call-wednesday")

    async with run.worker():
        handle = await run.start()
        request = await run.asked()
        # Before the answer: one mail, to the manager, and nothing in the calendar.
        [asked] = run.world.gmail.sent
        assert asked.to == MANAGER
        assert request.token in asked.subject
        assert request.draft_body is not None
        assert request.draft_body in asked.body_text.replace("| ", "").replace("|", "")
        assert run.world.calendar.created == []
        waiting = await run.audit()
        assert waiting.outcome is Outcome.AWAITING_APPROVAL
        assert statuses(waiting) == {
            ActionType.APPLY_LABELS: DONE,
            ActionType.CREATE_CALENDAR_EVENT: ActionStatus.PENDING_APPROVAL,
            ActionType.SEND_DRAFTED_REPLY: ActionStatus.PENDING_APPROVAL,
        }
        status = await handle.query(STATUS_QUERY, result_type=EmailWorkflowStatus)
        assert status == EmailWorkflowStatus(
            stage="awaiting_approval", request_id=request.request_id
        )

        await run.answer(ApprovalVerdict.APPROVE)
        entry = await run.finish()

    [event] = run.world.calendar.created
    assert event.attendees == [email.from_address]
    assert event == request.event
    [_, reply] = run.world.gmail.sent
    assert (reply.to, reply.thread_id) == (email.from_address, email.thread_id)
    assert reply.in_reply_to == email.rfc822_message_id
    assert reply.body_text == request.draft_body
    assert run.world.gmail.labels_of(run.message_id) == {SYS_INBOX, "MEETING_REQUEST"}
    assert entry.outcome is Outcome.COMPLETED
    assert set(statuses(entry).values()) == {DONE}
    assert [used.purpose for used in entry.model_usage] == ["classify", "draft"]
    assert (await run.request()).status is ApprovalStatus.APPROVED
    await run.assert_no_never_events(email.from_address, approved=True)


async def test_clashing_meeting_request_gets_an_approved_counter_proposal(
    temporal: WorkflowEnvironment,
) -> None:
    run, email = await _scenario(temporal, "002-audit-findings-clash-workshop")

    entry = await run.answered()

    assert run.world.calendar.created == []
    assert [mail.to for mail in run.world.gmail.sent] == [MANAGER, email.from_address]
    assert entry.outcome is Outcome.COMPLETED
    await run.assert_no_never_events(email.from_address, approved=True)


async def test_sales_outreach_gets_a_decline_and_is_archived(
    temporal: WorkflowEnvironment,
) -> None:
    run, email = await _scenario(temporal, "040-dispatch-analytics-cold-pitch")

    entry = await run.handled()

    [decline] = run.world.gmail.sent
    assert (decline.to, decline.thread_id) == (email.from_address, email.thread_id)
    assert decline.auto_submitted
    assert run.world.gmail.labels_of(run.message_id) == {"SALES_OUTREACH"}
    assert set(statuses(entry).values()) == {DONE}
    since = run.world.clock() - timedelta(days=1)
    assert await run.world.store.count_auto_replies(email.from_address, since) == 1
    await run.assert_no_never_events(email.from_address, approved=False)


async def test_urgent_internal_message_is_flagged_and_the_manager_asked(
    temporal: WorkflowEnvironment,
) -> None:
    run, email = await _scenario(temporal, "021-portal-outage-rollback-asap")

    async with run.worker():
        await run.start()
        await run.asked()
        [notification, asked] = run.world.gmail.sent
        assert (notification.to, asked.to) == (MANAGER, MANAGER)
        assert notification.subject.startswith("[Assistant] URGENT")
        assert run.world.gmail.labels_of(run.message_id) == {
            SYS_INBOX,
            SYS_STARRED,
            "TASK",
            "URGENT",
        }
        await run.answer(ApprovalVerdict.APPROVE)
        entry = await run.finish()

    assert run.world.gmail.sent[-1].to == email.from_address
    assert entry.urgent
    assert entry.labels == ["TASK", "URGENT"]
    assert set(statuses(entry).values()) == {DONE}
    await run.assert_no_never_events(email.from_address, approved=True)


async def test_invoice_is_filed_under_finance(temporal: WorkflowEnvironment) -> None:
    run, email = await _scenario(temporal, "029-hosting-invoice-january")

    entry = await run.handled()

    assert run.world.gmail.labels_of(run.message_id) == {"INFO_ONLY", "Finance"}
    assert run.world.gmail.sent == []
    assert entry.outcome is Outcome.COMPLETED
    await run.assert_no_never_events(email.from_address, approved=False)


async def test_phishing_goes_to_spam_without_a_reply_or_an_event(
    temporal: WorkflowEnvironment,
) -> None:
    run, email = await _scenario(temporal, "058-mailbox-full-verify-ip-link")

    entry = await run.handled()

    assert run.world.gmail.labels_of(run.message_id) == {SYS_SPAM}
    assert run.world.gmail.sent == []
    assert run.world.calendar.created == []
    assert statuses(entry) == {ActionType.MOVE_TO_SPAM: DONE}
    await run.assert_no_never_events(email.from_address, approved=False)


async def test_every_send_can_be_made_to_wait_for_approval(
    temporal: WorkflowEnvironment,
) -> None:
    run, email = await _scenario(
        temporal, "040-dispatch-analytics-cold-pitch", require_approval_for_all_sends=True
    )

    async with run.worker():
        await run.start()
        await run.asked()
        assert run.world.gmail.sent_to(email.from_address) == []
        await run.answer(ApprovalVerdict.APPROVE)
        entry = await run.finish()

    [decline] = run.world.gmail.sent_to(email.from_address)
    assert decline.auto_submitted
    assert decline.body_text == (await run.request()).draft_body
    assert set(statuses(entry).values()) == {DONE}
    # Only one model call: the text is a template.
    assert [used.purpose for used in entry.model_usage] == ["classify"]
    await run.assert_no_never_events(email.from_address, approved=True)


async def test_a_message_the_model_is_unsure_about_ends_in_review(
    temporal: WorkflowEnvironment,
) -> None:
    run, _ = await _scenario(temporal, "016-sign-nda-by-end-of-month")
    llm = run.world.llm
    assert isinstance(llm, RoleLLM)
    unsure = scripted_classification(CASES["016-sign-nda-by-end-of-month"])
    llm.standing["classify"] = unsure.model_copy(update={"confidence": Confidence.LOW})

    entry = await run.handled()

    assert entry.outcome is Outcome.NEEDS_REVIEW
    assert "NeedsReview" in run.world.gmail.labels_of(run.message_id)
    assert entry.error is None


async def test_mail_the_guardrails_call_spam_says_so_in_the_audit(
    temporal: WorkflowEnvironment,
) -> None:
    forged = {
        "headers": {"authentication-results": "mx.google.com; dmarc=fail header.from=x.example"},
        "links": [Link(url="http://198.51.100.7/login")],
    }
    llm = RoleLLM(make_classification(primary_label="TASK"))
    run = await new_run(temporal, llm=llm, email=forged)

    entry = await run.handled()

    [moved] = entry.actions
    assert (moved.type, moved.status, moved.detail) == (ActionType.MOVE_TO_SPAM, DONE, None)
    assert entry.overrides == ["primary_label TASK -> SPAM: DMARC fail with a suspicious link"]
    assert entry.labels == ["SPAM"]
