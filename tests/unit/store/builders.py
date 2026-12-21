"""Realistic domain objects for the store tests, with every optional field filled in."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from assistant.domain.models import (
    Action,
    ActionRecord,
    ActionStatus,
    ActionType,
    ApprovalMode,
    ApprovalRequest,
    AuditEntry,
    CalendarEvent,
    DraftPurpose,
    ModelUsage,
    Outcome,
    PrimaryLabel,
)

NOW = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
BERLIN = ZoneInfo("Europe/Berlin")


def approval(request_id: str = "req-1", /, **changes: Any) -> ApprovalRequest:
    request = ApprovalRequest(
        request_id=request_id,
        token=f"token-{request_id}-5f1c9a",
        message_id="msg-1",
        workflow_id="email-msg-1",
        approval_thread_id=None,
        summary="Dana asks to meet about the Q2 plan; Tuesday 10:00 is free.",
        actions=[
            Action(type=ActionType.CREATE_CALENDAR_EVENT, mode=ApprovalMode.APPROVAL),
            Action(
                type=ActionType.SEND_DRAFTED_REPLY,
                mode=ApprovalMode.APPROVAL,
                draft_purpose=DraftPurpose.MEETING_CONFIRM,
            ),
        ],
        draft_subject="Re: Q2 plan",
        draft_body="Tuesday at 10:00 works, see you then.",
        event=CalendarEvent(
            event_id="a1b2c3d4e5",
            summary="Q2 plan",
            start=datetime(2026, 3, 3, 10, 0, tzinfo=BERLIN),
            end=datetime(2026, 3, 3, 10, 30, tzinfo=BERLIN),
            timezone="Europe/Berlin",
            attendees=["dana@example.com"],
            location="Room 4",
            description="Proposed by the assistant",
        ),
        created_at=NOW,
        expires_at=NOW + timedelta(hours=72),
    )
    return request.model_copy(update=changes)


def audit_entry(message_id: str = "msg-1", /, **changes: Any) -> AuditEntry:
    entry = AuditEntry(
        message_id=message_id,
        thread_id=f"thread-{message_id}",
        workflow_id=f"email-{message_id}",
        from_address="dana@example.com",
        subject="Q2 plan",
        received_at=NOW - timedelta(minutes=5),
        labels=[PrimaryLabel.MEETING_REQUEST.value],
        urgent=False,
        actions=[
            ActionRecord(
                type=ActionType.APPLY_LABELS,
                mode=ApprovalMode.AUTO,
                status=ActionStatus.DONE,
            ),
            ActionRecord(
                type=ActionType.CREATE_CALENDAR_EVENT,
                mode=ApprovalMode.APPROVAL,
                status=ActionStatus.PENDING_APPROVAL,
                detail="waiting for the manager",
            ),
        ],
        outcome=Outcome.AWAITING_APPROVAL,
        model_usage=[
            ModelUsage(
                purpose="classify",
                provider="anthropic",
                model="model-x",
                prompt_version="v1",
                input_tokens=900,
                output_tokens=120,
                latency_ms=850,
            )
        ],
        summary="Meeting request about the Q2 plan.",
        error=None,
        updated_at=NOW,
    )
    return entry.model_copy(update=changes)
