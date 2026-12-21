"""The decision pipeline: one parsed email in, what should happen out.

Composes the tested pieces (signals, prompts, guardrails, policy, templates, approval
text, ids, time resolution, slot finder) into the functions that both the workflow
activities and the offline eval runner call, so the eval measures the same logic that
runs in production. The only side effects are the model call and the calendar read;
everything that leaves the system is built here, so recipients and headers are decided
by code in one place.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from assistant.config import SchedulingConfig, Settings
from assistant.domain.guardrails import apply_guardrails
from assistant.domain.models import (
    ActionPlan,
    ActionType,
    Classification,
    Decision,
    DraftPurpose,
    Email,
    MeetingDetails,
    ModelUsage,
    ReplyDraft,
    Signals,
    SlotProposal,
    TimeSlot,
)
from assistant.domain.policy import build_plan, refine_meeting_plan
from assistant.llm.prompts import (
    build_classify_request,
    build_draft_request,
    parse_classification,
    parse_draft,
)
from assistant.ports import CalendarPort, LLMClient, PermanentError
from assistant.scheduling.slots import propose_slot, search_window
from assistant.scheduling.times import resolve_proposed_times

NO_MEETING_DETAILS_NOTE = "no meeting details were extracted from the email"

# --------------------------------------------------------------------------- results


class Classified(BaseModel):
    """The model's classification of one email and what the call cost."""

    classification: Classification
    usage: ModelUsage


class Decided(BaseModel):
    """The decision after guardrails, the action plan, and the slot found for a meeting."""

    decision: Decision
    plan: ActionPlan
    proposal: SlotProposal | None = None  # only for meeting requests that reach the slot finder


class Drafted(BaseModel):
    """A model-written reply, shown to the manager before anything is sent."""

    draft: ReplyDraft
    usage: ModelUsage


# --------------------------------------------------------------------------- model calls


async def classify(
    email: Email, signals: Signals, *, llm: LLMClient, settings: Settings
) -> Classified:
    """Model call 1. Errors from the model propagate unchanged (the caller retries)."""
    request = build_classify_request(
        email,
        signals,
        manager_name=settings.manager_name,
        manager_timezone=settings.manager_timezone,
    )
    response = await llm.complete(request)
    return Classified(classification=parse_classification(response), usage=response.usage)


async def decide(
    email: Email,
    signals: Signals,
    classification: Classification,
    *,
    recently_auto_replied: bool,
    calendar: CalendarPort,
    now: datetime,
    settings: Settings,
) -> Decided:
    """Guardrails, then policy; for a meeting the plan still books, the slot search.

    The calendar is read once, and only when the plan still holds meeting actions (a
    blocked meeting request is handed to the manager without them). Calendar errors
    propagate unchanged; a naive ``now`` is refused before anything is read.
    """
    _require_aware(now, "now")
    decision = apply_guardrails(
        classification, signals, recently_auto_replied=recently_auto_replied
    )
    plan = build_plan(decision, signals, settings.policy())
    if not _books_a_meeting(plan):
        return Decided(decision=decision, plan=plan)
    proposal = await _find_slot(
        email, decision.meeting, calendar=calendar, now=now, config=settings.scheduling()
    )
    return Decided(decision=decision, plan=refine_meeting_plan(plan, proposal), proposal=proposal)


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
    *,
    calendar: CalendarPort,
    now: datetime,
    config: SchedulingConfig,
) -> SlotProposal:
    """The slot proposal, with the notes from reading the proposed times first.

    A meeting request without meeting details is treated as one without a usable time:
    the reply asks the sender for times rather than booking anything.
    """
    _require_aware(email.date, "the email date")
    candidates: list[TimeSlot] = []
    notes = [NO_MEETING_DETAILS_NOTE]
    if meeting is not None:
        candidates, notes = resolve_proposed_times(meeting, email_date=email.date, config=config)
    start, end = search_window(candidates, now=now, config=config)
    busy = await calendar.list_events(start, end)
    proposal = propose_slot(candidates, busy, now=now, config=config)
    return proposal.model_copy(update={"notes": [*notes, *proposal.notes]})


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


# --------------------------------------------------------------------------- helpers


def _require_aware(value: datetime, name: str) -> None:
    """A naive datetime is a caller's bug that no retry can fix."""
    if value.utcoffset() is None:
        raise PermanentError(f"{name} must be timezone-aware")
