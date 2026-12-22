"""What to do with one email: the two model calls, the guardrails and policy, the slot search.

``classify``, then ``decide``, then ``draft`` for a reply the manager has to approve. The only
side effects are the model call and the calendar read. The mails that follow from a decision are
built in ``pipeline.outgoing``: read that next.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime

from pydantic import BaseModel, Field

from assistant.config import SchedulingConfig, Settings
from assistant.domain.guardrails import RATE_LIMITED, apply_guardrails
from assistant.domain.models import (
    ActionPlan,
    ActionType,
    BusyEvent,
    Classification,
    Decision,
    DraftPurpose,
    Email,
    MeetingDetails,
    ModelUsage,
    ReplyDraft,
    Signals,
    SlotProposal,
    SlotStatus,
    TimeSlot,
)
from assistant.domain.policy import build_plan, causes_notice, refine_meeting_plan
from assistant.llm.answers import parse_classification, parse_draft
from assistant.llm.prompts import build_classify_request, build_draft_request
from assistant.pipeline.checks import require_aware
from assistant.pipeline.reasons import BLOCK_PHRASES, NO_NOTICE_FOR_AUTOMATIC_MAIL, UNCERTAIN
from assistant.ports import CalendarPort, LLMClient, PermanentError
from assistant.scheduling.slots import propose_slot, search_window
from assistant.scheduling.times import resolve_proposed_times

NO_MEETING_DETAILS_NOTE = "no meeting details were extracted from the email"
HELD_TIME_NOTE = "another meeting that waits for your approval holds a requested time"


class Classified(BaseModel):
    """The model's classification of one email and what the call cost."""

    classification: Classification
    usage: ModelUsage
    shown_summary: str = ""  # the summary, cleaned for the run's card (``workflows.activities``)


class Decided(BaseModel):
    """The decision after guardrails, the action plan, and the slot found for a meeting."""

    decision: Decision
    plan: ActionPlan
    proposal: SlotProposal | None = None  # only for meeting requests that reach the slot finder
    held_back: list[str] = Field(default_factory=list)  # why a reply that was due is not planned


class Drafted(BaseModel):
    """A model-written reply, shown to the manager before anything is sent."""

    draft: ReplyDraft
    usage: ModelUsage


async def classify(
    email: Email, signals: Signals, *, llm: LLMClient, settings: Settings
) -> Classified:
    """Model call 1. Errors from the model propagate unchanged (the caller retries)."""
    with _dates_in_range():
        request = build_classify_request(
            email,
            signals,
            manager_name=settings.manager_name,
            manager_timezone=settings.manager_timezone,
            working_hours=(settings.working_hours_start, settings.working_hours_end),
        )
    response = await llm.complete(request)
    return Classified(classification=parse_classification(response), usage=response.usage)


async def decide(
    email: Email,
    signals: Signals,
    classification: Classification,
    *,
    auto_reply_block: str | None,
    calendar: CalendarPort,
    now: datetime,
    settings: Settings,
    held: Sequence[TimeSlot] = (),
) -> Decided:
    """Guardrails, then policy; for a meeting the plan still books, the slot search.

    ``auto_reply_block`` is the phrase that says why the sender gets no automatic reply now,
    None when one may go out. ``held`` are times other meetings that wait for approval would
    take: they count as busy.

    The calendar is read once, and only when the plan still holds meeting actions (a
    blocked meeting request is handed to the manager without them). Calendar errors
    propagate unchanged; a naive ``now`` is refused before anything is read.
    """
    require_aware(now, "now")
    decision = apply_guardrails(
        classification, signals, recently_auto_replied=auto_reply_block is not None
    )
    plan = build_plan(decision, signals, settings.policy())
    held_back = _held_back(decision, plan, signals, auto_reply_block, settings)
    if decision.urgent and not causes_notice(signals):
        held_back.append(NO_NOTICE_FOR_AUTOMATIC_MAIL)
    if not _books_a_meeting(plan):
        return Decided(decision=decision, plan=plan, held_back=held_back)
    proposal = await _find_slot(
        email,
        decision.meeting,
        held,
        calendar=calendar,
        now=now,
        config=settings.scheduling(),
    )
    return Decided(
        decision=decision,
        plan=refine_meeting_plan(plan, proposal),
        proposal=proposal,
        held_back=held_back,
    )


def _held_back(
    decision: Decision,
    plan: ActionPlan,
    signals: Signals,
    auto_reply_block: str | None,
    settings: Settings,
) -> list[str]:
    """Why the plan lacks a reply that the policy would otherwise hold; empty when it lacks none."""
    unblocked = decision.model_copy(update={"block_reasons": [], "needs_review": False})
    if _has_reply(plan) or not _has_reply(build_plan(unblocked, signals, settings.policy())):
        return []
    phrases = dict(BLOCK_PHRASES)
    if auto_reply_block is not None:
        phrases[RATE_LIMITED] = auto_reply_block
    reasons = [phrases[reason] for reason in decision.block_reasons if reason in phrases]
    return [*reasons, UNCERTAIN] if decision.needs_review else reasons


def _has_reply(plan: ActionPlan) -> bool:
    kinds = (ActionType.SEND_TEMPLATE_REPLY, ActionType.SEND_DRAFTED_REPLY)
    return any(action.type in kinds for action in plan.actions)


def _books_a_meeting(plan: ActionPlan) -> bool:
    """Whether the plan holds the meeting actions the slot search refines (see policy)."""
    return any(
        action.type is ActionType.CREATE_CALENDAR_EVENT
        or action.draft_purpose is DraftPurpose.MEETING_CONFIRM
        for action in plan.actions
    )


async def _find_slot(
    email: Email,
    meeting: MeetingDetails | None,
    held: Sequence[TimeSlot],
    *,
    calendar: CalendarPort,
    now: datetime,
    config: SchedulingConfig,
) -> SlotProposal:
    """The slot proposal; its notes start with those from reading the proposed times.

    A meeting request without meeting details is treated as one without a usable time:
    the reply asks the sender for times rather than booking anything.
    """
    candidates: list[TimeSlot] = []
    notes = [NO_MEETING_DETAILS_NOTE]
    with _dates_in_range():
        if meeting is not None:
            candidates, notes = resolve_proposed_times(
                meeting, email_date=email.date, config=config
            )
        start, end = search_window(candidates, now=now, config=config)
    busy = await calendar.list_events(start, end)
    waiting = [BusyEvent(start=slot.start, end=slot.end) for slot in held]
    with _dates_in_range():
        proposal = propose_slot(candidates, [*busy, *waiting], now=now, config=config)
        if waiting and propose_slot(candidates, busy, now=now, config=config).slot != proposal.slot:
            # The manager's calendar shows nothing at that time, so the request has to say why.
            notes = [*notes, HELD_TIME_NOTE]
    return proposal.model_copy(update={"notes": [*notes, *proposal.notes]})


async def slot_problem(
    slots: list[TimeSlot], *, calendar: CalendarPort, now: datetime, settings: Settings
) -> str | None:
    """Why the first unusable one of ``slots`` cannot be used any more (over, taken, outside
    the working hours), or None when all are free: the slot search's own rules, on a fresh
    look at the calendar. Fixed words and times only."""
    config = settings.scheduling()
    start, end = search_window(slots, now=now, config=config)
    busy = await calendar.list_events(start, end)
    for slot in slots:
        proposal = propose_slot([slot], busy, now=now, config=config)
        if proposal.status is not SlotStatus.PROPOSED_FREE:
            return proposal.notes[0]
    return None


async def draft(
    email: Email,
    decision: Decision,
    purpose: DraftPurpose,
    proposal: SlotProposal | None,
    *,
    llm: LLMClient,
    settings: Settings,
) -> Drafted:
    """Model call 2, only for an approval-gated reply. Errors propagate unchanged."""
    with _dates_in_range():
        request = build_draft_request(
            email,
            decision,
            purpose,
            proposal=proposal,
            manager_name=settings.manager_name,
            manager_timezone=settings.manager_timezone,
        )
    response = await llm.complete(request)
    return Drafted(draft=parse_draft(response), usage=response.usage)


@contextmanager
def _dates_in_range() -> Iterator[None]:
    """A date at the edge of what datetime can hold (the sender writes the
    proposed times, and the Date header, which counts when Gmail gave no time) fails for good:
    retrying the step would never help."""
    try:
        yield
    except OverflowError as err:
        raise PermanentError("a date in the email is out of range") from err
