"""Small builders for domain objects with sensible defaults; override any field by keyword."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from assistant.domain.models import (
    Classification,
    Decision,
    Email,
    MeetingDetails,
    ProposedTime,
    Signals,
)


def meeting(**overrides: Any) -> MeetingDetails:
    values: dict[str, Any] = {
        "topic": "Quarterly planning",
        "duration_minutes": 30,
        "location": None,
        "proposed": [
            ProposedTime(
                start_local="2027-01-12T14:00",
                end_local=None,
                timezone="Europe/Berlin",
                source_phrase="Tuesday 12 January at 14:00",
            )
        ],
    }
    return MeetingDetails.model_validate(values | overrides)


def classification(**overrides: Any) -> Classification:
    values: dict[str, Any] = {
        "primary_label": "TASK",
        "urgent": False,
        "is_financial_document": False,
        "language": "en",
        "reply_kind": "none",
        "confidence": "high",
        "summary": "Asks for the signed contract by Friday.",
        "reason": "Direct request for an action.",
        "meeting": None,
    }
    return Classification.model_validate(values | overrides)


def signals(**overrides: Any) -> Signals:
    values: dict[str, Any] = {"sender_domain": "example.com"}
    return Signals.model_validate(values | overrides)


def decision(**overrides: Any) -> Decision:
    values: dict[str, Any] = {
        "primary_label": "TASK",
        "urgent": False,
        "is_financial_document": False,
        "language": "en",
        "reply_kind": "none",
    }
    return Decision.model_validate(values | overrides)


def email(**overrides: Any) -> Email:
    values: dict[str, Any] = {
        "message_id": "18c2f0a1",
        "thread_id": "18c2f0a1",
        "from_name": "Jane Doe",
        "from_address": "jane@example.com",
        "to": ["assistant@example.org"],
        "subject": "Contract",
        "date": datetime(2027, 1, 4, 9, 30, tzinfo=UTC),
        "body_text": "Hello, please send the signed contract by Friday.",
    }
    return Email.model_validate(values | overrides)
