"""No domain type holds a datetime without a time zone, whether it is built or loaded."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from assistant.domain.models import (
    ApprovalRequest,
    AuditEntry,
    BusyEvent,
    CalendarEvent,
    Email,
    TimeSlot,
)

AWARE = datetime(2027, 1, 12, 14, 0, tzinfo=UTC)
SPAN = {"start": AWARE, "end": AWARE}
APPROVAL = {
    "request_id": "r1",
    "token": "t",
    "message_id": "m1",
    "workflow_id": "email-m1",
    "summary": "",
    "actions": [],
    "created_at": AWARE,
    "expires_at": AWARE,
    "decided_at": AWARE,
}
AUDIT = {
    "message_id": "m1",
    "thread_id": "t1",
    "workflow_id": "email-m1",
    "from_address": "a@b.example",
    "subject": "",
    "received_at": AWARE,
    "outcome": "completed",
    "updated_at": AWARE,
}
EMAIL = {"message_id": "m1", "thread_id": "t1", "from_address": "a@b.example", "date": AWARE}
CASES: list[tuple[type[BaseModel], dict[str, Any]]] = [
    (Email, EMAIL),
    (TimeSlot, SPAN),
    (BusyEvent, SPAN),
    (CalendarEvent, SPAN | {"event_id": "abcde", "summary": "", "timezone": "UTC"}),
    (ApprovalRequest, APPROVAL),
    (AuditEntry, AUDIT),
]
FIELDS = [
    (model, values, field)
    for model, values in CASES
    for field, value in values.items()
    if value is AWARE
]


@pytest.mark.parametrize(("model", "values", "field"), FIELDS)
def test_a_naive_datetime_is_refused(
    model: type[BaseModel], values: dict[str, Any], field: str
) -> None:
    naive = AWARE.replace(tzinfo=None)

    model.model_validate(values)
    for written in (naive, naive.isoformat()):
        with pytest.raises(ValidationError, match="timezone"):
            model.model_validate(values | {field: written})
