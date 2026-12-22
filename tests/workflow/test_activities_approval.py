"""The approval request, the approved actions, the notices to the manager and the audit."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

import pytest
from temporalio.exceptions import ApplicationError

from assistant.domain.ids import ledger_key
from assistant.domain.models import (
    ActionRecord,
    ActionStatus,
    ActionType,
    ApprovalMode,
    ApprovalRequest,
    ApprovalStatus,
    Email,
    LedgerState,
    ModelUsage,
    Outcome,
    ReplyDraft,
    TemplateId,
)
from assistant.pipeline.audit import AuditInput
from assistant.pipeline.decisions import Decided, Drafted
from assistant.pipeline.outgoing import NoticeKind
from assistant.ports import TransientError
from tests.builders import (
    BERLIN_WINTER,
    make_classification,
    make_draft,
    make_meeting,
    make_signals,
    proposed,
    usage,
)

from .support import MANAGER, MESSAGE_ID, SENDER, World

REQUEST_ID = "req-1"
SLOT = datetime(2027, 1, 13, 10, 0, tzinfo=BERLIN_WINTER)
BODY = "Hello Sophie,\n\nWednesday at 10:00 works for me.\n\nBest regards\nDana Weber"


class Meeting:
    """A meeting request whose approval request is ready to be sent."""

    def __init__(self, world: World, email: Email, decided: Decided, request: ApprovalRequest):
        self.world, self.email, self.decided, self.request = world, email, decided, request
        self.reply = next(a for a in request.actions if a.type is not ActionType.APPLY_LABELS)

    async def ask(self) -> None:
        run, activities = self.world.env.run, self.world.activities
        await run(activities.send_approval_request, self.request, self.email, self.decided)

    async def decide(self, status: ApprovalStatus = ApprovalStatus.APPROVED) -> ApprovalStatus:
        record = self.world.activities.record_decision
        return await self.world.env.run(record, REQUEST_ID, status, self.world.clock())

    async def stored(self) -> ApprovalRequest:
        stored = await self.world.store.get_approval(REQUEST_ID)
        assert stored is not None
        return stored


async def _meeting(world: World | None = None, draft: ReplyDraft | None = None) -> Meeting:
    world = world or World()
    email = world.deliver()
    classification = make_classification(
        primary_label="MEETING_REQUEST",
        meeting=make_meeting(proposed("2027-01-13T10:00", "Wednesday 13 January at 10:00")),
    )
    decided = await world.env.run(world.activities.decide, email, make_signals(), classification)
    drafted = Drafted(draft=draft or make_draft(), usage=usage("draft"))
    request = await world.env.run(
        world.activities.prepare_approval, email, decided, drafted, REQUEST_ID
    )
    return Meeting(world, email, decided, request)


async def _approved(world: World | None = None) -> Meeting:
    meeting = await _meeting(world)
    await meeting.ask()
    assert await meeting.decide() is ApprovalStatus.APPROVED
    return meeting


# --------------------------------------------------------------------------- asking


async def test_preparing_a_request_changes_nothing_and_makes_a_new_token_each_time() -> None:
    first = await _meeting()
    second = await _meeting()

    assert first.request.token != second.request.token
    assert len(first.request.token) >= 32
    assert first.request.workflow_id == f"email-{MESSAGE_ID}"
    assert first.request.expires_at - first.request.created_at == timedelta(hours=72)
    assert await first.world.store.get_approval(REQUEST_ID) is None
    assert first.world.gmail.sent == []


async def test_asking_saves_the_request_and_the_thread_of_the_mail() -> None:
    meeting = await _meeting()

    await meeting.ask()

    [mail] = meeting.world.gmail.sent
    stored = await meeting.stored()
    assert mail.to == MANAGER
    assert meeting.request.token in mail.subject
    assert stored.token == meeting.request.token
    assert stored.approval_thread_id in meeting.world.gmail.threads
    assert stored.status is ApprovalStatus.PENDING


async def test_a_retried_request_is_sent_once_and_still_gets_its_thread() -> None:
    meeting = await _meeting()
    meeting.world.gmail.fail_after_send(TransientError("timed out"))
    with pytest.raises(ApplicationError):
        await meeting.ask()
    assert (await meeting.stored()).approval_thread_id is None

    await meeting.ask()
    await meeting.ask()

    assert len(meeting.world.gmail.send_keys) == 1
    assert (await meeting.stored()).approval_thread_id in meeting.world.gmail.threads


async def test_the_first_decision_stands_and_is_returned() -> None:
    meeting = await _meeting()
    await meeting.ask()

    assert await meeting.decide(ApprovalStatus.REJECTED) is ApprovalStatus.REJECTED
    assert await meeting.decide(ApprovalStatus.APPROVED) is ApprovalStatus.REJECTED


# --------------------------------------------------------------------------- booking


async def test_an_approved_meeting_is_booked_once() -> None:
    meeting = await _approved()
    world = meeting.world

    first = await world.env.run(world.activities.book_event, REQUEST_ID)
    again = await world.env.run(world.activities.book_event, REQUEST_ID)

    assert first.booked
    assert again.booked
    [event] = world.calendar.created
    assert (event.start, event.attendees) == (SLOT, [SENDER])
    assert world.calendar.create_attempts == 1


@pytest.mark.parametrize("status", [None, ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED])
async def test_nothing_is_done_without_a_stored_approval(status: ApprovalStatus | None) -> None:
    meeting = await _meeting()
    await meeting.ask()
    if status is not None:
        await meeting.decide(status)
    run, activities = meeting.world.env.run, meeting.world.activities
    sent = len(meeting.world.gmail.sent)

    with pytest.raises(ApplicationError, match="not approved"):
        await run(activities.book_event, REQUEST_ID)
    with pytest.raises(ApplicationError, match="not approved"):
        await run(activities.send_approved_reply, REQUEST_ID, meeting.email, meeting.decided)

    assert meeting.world.calendar.created == []
    assert len(meeting.world.gmail.sent) == sent


async def test_a_booking_whose_answer_was_lost_is_not_a_conflict_with_itself() -> None:
    meeting = await _approved()
    world = meeting.world
    world.calendar.fail_after_create(TransientError("timed out"))
    with pytest.raises(ApplicationError):
        await world.env.run(world.activities.book_event, REQUEST_ID)

    booking = await world.env.run(world.activities.book_event, REQUEST_ID)

    assert booking.booked
    assert len(world.calendar.created) == 1


async def test_a_booking_that_never_arrived_is_made_again() -> None:
    meeting = await _approved()
    world = meeting.world
    world.calendar.fail_next("create_event", TransientError("503"))
    with pytest.raises(ApplicationError):
        await world.env.run(world.activities.book_event, REQUEST_ID)

    assert (await world.env.run(world.activities.book_event, REQUEST_ID)).booked
    assert len(world.calendar.created) == 1


async def test_a_recorded_booking_is_final_even_when_the_event_is_gone() -> None:
    """The manager may delete the event: a repeated step must not bring it back."""
    meeting = await _approved()
    world = meeting.world
    await world.env.run(world.activities.book_event, REQUEST_ID)
    entry = await world.store.ledger_get(ledger_key(MESSAGE_ID, "create_calendar_event"))
    assert entry is not None
    assert entry.state is LedgerState.DONE
    [event] = world.calendar.created
    world.calendar.delete_event(event.event_id)

    booking = await world.env.run(world.activities.book_event, REQUEST_ID)

    assert booking.booked
    assert world.calendar.create_attempts == 1


async def test_a_slot_taken_since_is_not_booked() -> None:
    meeting = await _approved()
    world = meeting.world
    world.calendar.add_busy(SLOT, SLOT + timedelta(minutes=15), "Board call")

    booking = await world.env.run(world.activities.book_event, REQUEST_ID)

    assert not booking.booked
    assert "conflicts with an existing event" in (booking.detail or "")
    assert world.calendar.create_attempts == 0


async def test_a_slot_taken_between_two_attempts_is_not_booked() -> None:
    meeting = await _approved()
    world = meeting.world
    world.calendar.fail_next("create_event", TransientError("503"))
    with pytest.raises(ApplicationError):
        await world.env.run(world.activities.book_event, REQUEST_ID)
    world.calendar.add_busy(SLOT, SLOT + timedelta(minutes=15))

    assert not (await world.env.run(world.activities.book_event, REQUEST_ID)).booked
    assert world.calendar.created == []


async def test_a_slot_that_is_over_is_not_booked() -> None:
    meeting = await _approved()
    meeting.world.clock.advance(days=3)  # type: ignore[attr-defined]

    booking = await meeting.world.env.run(meeting.world.activities.book_event, REQUEST_ID)

    assert not booking.booked
    assert "in the past" in (booking.detail or "")


async def test_an_event_the_manager_deleted_is_not_created_again() -> None:
    meeting = await _approved()
    world = meeting.world
    world.calendar.fail_after_create(TransientError("timed out"))
    with pytest.raises(ApplicationError):
        await world.env.run(world.activities.book_event, REQUEST_ID)
    world.calendar.delete_event(world.calendar.created[0].event_id)

    with pytest.raises(ApplicationError, match="deleted") as caught:
        await world.env.run(world.activities.book_event, REQUEST_ID)
    assert caught.value.non_retryable


# --------------------------------------------------------------------------- approved replies


async def test_the_approved_text_is_sent_to_the_sender_once() -> None:
    meeting = await _approved()
    world = meeting.world

    for _ in range(2):
        await world.env.run(
            world.activities.send_approved_reply, REQUEST_ID, meeting.email, meeting.decided
        )

    [reply] = world.gmail.sent_to(SENDER)
    assert reply.body_text == BODY == (await meeting.stored()).draft_body
    assert reply.thread_id == meeting.email.thread_id
    assert not reply.auto_submitted
    assert await world.store.count_auto_replies(SENDER, world.clock() - timedelta(days=1)) == 0


async def test_an_approved_template_is_sent_as_it_was_shown() -> None:
    world = World(require_approval_for_all_sends=True)
    email = world.deliver()
    run, activities = world.env.run, world.activities
    sales = make_classification(primary_label="SALES_OUTREACH")
    decided = await run(activities.decide, email, make_signals(), sales)
    [gated] = decided.plan.gated()
    assert gated.template is TemplateId.SALES_DECLINE
    request = await run(activities.prepare_approval, email, decided, None, REQUEST_ID)
    shown = request.model_copy(update={"draft_body": "Exactly this text."})
    await run(activities.send_approval_request, shown, email, decided)
    await run(activities.record_decision, REQUEST_ID, ApprovalStatus.APPROVED, world.clock())

    await run(activities.send_approved_reply, REQUEST_ID, email, decided)

    [reply] = world.gmail.sent_to(SENDER)
    assert reply.body_text == "Exactly this text."
    assert reply.auto_submitted
    # The manager decided on it: it is not one of the sender's automatic replies.
    assert await world.store.count_auto_replies(SENDER, world.clock() - timedelta(days=1)) == 0


# --------------------------------------------------------------------------- notices


@pytest.mark.parametrize("kind", list(NoticeKind))
async def test_a_notice_joins_the_approval_thread_and_is_sent_once(kind: NoticeKind) -> None:
    meeting = await _meeting()
    await meeting.ask()
    world = meeting.world

    for _ in range(2):
        await world.env.run(world.activities.send_notice, REQUEST_ID, meeting.email, kind, [])

    [asked, notice] = world.gmail.sent
    assert notice.to == MANAGER
    assert notice.auto_submitted
    assert re.sub(r"^Re: ", "", notice.subject) == asked.subject
    thread = (await meeting.stored()).approval_thread_id
    assert thread is not None
    assert len(world.gmail.threads[thread]) == 2
    # Written by code: nothing from the email's text or the model's draft.
    assert "Sophie" not in notice.body_text
    assert "works for me" not in notice.body_text


async def test_the_reminder_says_how_to_answer_and_until_when() -> None:
    meeting = await _meeting()
    await meeting.ask()
    world = meeting.world

    await world.env.run(
        world.activities.send_notice, REQUEST_ID, meeting.email, NoticeKind.REMINDER, []
    )

    body = world.gmail.sent[-1].body_text
    assert "APPROVE" in body
    assert "REJECT" in body
    assert "2027-01-14 09:00 CET" in body


# --------------------------------------------------------------------------- audit


def _audit(email: Email | None = None, **values: object) -> AuditInput:
    base = {"message_id": MESSAGE_ID, "email": email, "outcome": Outcome.COMPLETED}
    return AuditInput.model_validate(base | values)


async def test_the_audit_entry_holds_the_decision_and_every_action() -> None:
    meeting = await _meeting()
    world = meeting.world
    record = ActionRecord(
        type=ActionType.APPLY_LABELS, mode=ApprovalMode.AUTO, status=ActionStatus.DONE
    )
    used: list[ModelUsage] = [usage("classify")]

    await world.env.run(
        world.activities.write_audit,
        _audit(meeting.email, decided=meeting.decided, actions=[record], usage=used),
    )

    entry = await world.store.get_audit(MESSAGE_ID)
    assert entry is not None
    assert entry.labels == ["MEETING_REQUEST"]
    assert entry.actions == [record]
    assert entry.model_usage == used
    assert entry.workflow_id == f"email-{MESSAGE_ID}"
    assert entry.received_at == meeting.email.date


async def test_audit_entries_of_one_message_never_share_a_timestamp() -> None:
    world = World()
    email = world.deliver()
    for _ in range(3):
        await world.env.run(world.activities.write_audit, _audit(email))

    stamps = [entry.updated_at for entry in world.store.audits]
    assert stamps == sorted(set(stamps))


async def test_a_failure_is_recorded_with_the_review_label() -> None:
    world = World()
    email = world.deliver()
    values = {"outcome": Outcome.NEEDS_REVIEW, "error": "line one\nline two", "marked": True}

    await world.env.run(world.activities.write_audit, _audit(email, **values))

    entry = await world.store.get_audit(MESSAGE_ID)
    assert entry is not None
    assert entry.error == "line one line two"
    assert entry.labels == ["NeedsReview"]


async def test_a_message_that_could_not_be_read_still_gets_an_entry() -> None:
    world = World()

    await world.env.run(world.activities.write_audit, _audit(note="It was deleted."))

    entry = await world.store.get_audit(MESSAGE_ID)
    assert entry is not None
    assert (entry.summary, entry.received_at) == ("It was deleted.", world.clock())


@pytest.mark.parametrize("date", ["9999-12-31T23:59:00+00:00", "0001-01-01T00:00:00+14:00"])
async def test_a_date_the_database_cannot_hold_does_not_cost_the_entry(date: str) -> None:
    world = World()
    email = world.deliver(date=date)

    await world.env.run(world.activities.write_audit, _audit(email))

    entry = await world.store.get_audit(MESSAGE_ID)
    assert entry is not None
    assert entry.received_at == world.clock()
