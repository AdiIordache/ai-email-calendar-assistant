"""What the manager is asked to approve: the exact reply text and the exact calendar event.

The mail that asks is built in ``pipeline.outgoing``, its wording in ``domain.approval``. Read
``pipeline.audit`` next.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from assistant.config import Settings
from assistant.domain import ids
from assistant.domain.models import (
    Action,
    ActionType,
    ApprovalRequest,
    CalendarEvent,
    Decision,
    Email,
    TimeSlot,
)
from assistant.domain.templates import capped_line
from assistant.pipeline.checks import require_aware
from assistant.pipeline.decisions import Decided, Drafted
from assistant.pipeline.outgoing import draft_text, sender_address, template_text
from assistant.ports import PermanentError

EVENT_SUMMARY_CHARS = 120
EVENT_LOCATION_CHARS = 200


def calendar_event(
    email: Email, decision: Decision, slot: TimeSlot, *, settings: Settings
) -> CalendarEvent:
    """The event to create for ``slot``, inviting the sender and nobody else.

    The id is derived from the message and the slot's start in UTC: a retry of the same
    slot gets the same id (Calendar answers 409, which counts as success), while a slot
    proposed again after a conflict gets a new one.
    """
    require_aware(slot.start, "the slot start")
    require_aware(slot.end, "the slot end")
    meeting = decision.meeting
    key = json.dumps([email.message_id, slot.start.astimezone(UTC).isoformat()])
    topic = capped_line(meeting.topic if meeting else "", EVENT_SUMMARY_CHARS)
    location = capped_line(meeting.location or "" if meeting else "", EVENT_LOCATION_CHARS)
    return CalendarEvent(
        event_id=ids.calendar_event_id(key),
        summary=topic or capped_line(email.subject, EVENT_SUMMARY_CHARS) or "Meeting",
        start=slot.start,
        end=slot.end,
        timezone=settings.manager_timezone,
        attendees=[sender_address(email)],
        location=location or None,
    )


def build_approval_request(
    email: Email,
    decided: Decided,
    drafted: Drafted | None,
    *,
    request_id: str,
    token: str,
    workflow_id: str,
    now: datetime,
    settings: Settings,
) -> ApprovalRequest:
    """The request for the plan's gated actions, holding exactly what will be done.

    The reply text is the text that will be sent (the reply subject, not the model's;
    for a gated template, the rendered template), and the event is the one that will be
    created. PermanentError when there is nothing to approve or a piece is missing.
    """
    require_aware(now, "now")
    gated = decided.plan.gated()
    if not gated:
        raise PermanentError("the plan has nothing that needs approval")
    try:
        expires_at = now + timedelta(hours=settings.approval_expiry_hours)
    except (OverflowError, ValueError) as err:
        raise PermanentError("APPROVAL_EXPIRY_HOURS is not a usable duration") from err
    subject, body = _gated_reply_text(email, decided, drafted, gated, settings)
    return ApprovalRequest(
        request_id=request_id,
        token=token,
        message_id=email.message_id,
        workflow_id=workflow_id,
        summary=decided.decision.summary,
        actions=gated,
        draft_subject=subject,
        draft_body=body,
        event=_gated_event(email, decided, gated, settings),
        created_at=now,
        expires_at=expires_at,
    )


def _gated_reply_text(
    email: Email,
    decided: Decided,
    drafted: Drafted | None,
    gated: list[Action],
    settings: Settings,
) -> tuple[str | None, str | None]:
    """The (subject, body) of the reply the plan gates; (None, None) when it gates none."""
    for action in gated:
        if action.type is ActionType.SEND_DRAFTED_REPLY:
            if drafted is None:
                raise PermanentError("the plan sends a drafted reply but no draft was written")
            return draft_text(email, drafted.draft)
        if action.type is ActionType.SEND_TEMPLATE_REPLY and action.template is not None:
            return template_text(email, decided.decision, action.template, settings)
    return None, None


def _gated_event(
    email: Email, decided: Decided, gated: list[Action], settings: Settings
) -> CalendarEvent | None:
    """The event the plan creates, or None when it creates none."""
    if all(action.type is not ActionType.CREATE_CALENDAR_EVENT for action in gated):
        return None
    slot = decided.proposal.slot if decided.proposal else None
    if slot is None:
        raise PermanentError("the plan creates a calendar event but no free slot was found")
    return calendar_event(email, decided.decision, slot, settings=settings)
