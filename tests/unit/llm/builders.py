"""Builders for the model-layer tests (fictional people and reserved domains only)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from assistant.domain.models import Email, LLMRequest, Signals

BERLIN_WINTER = timezone(timedelta(hours=1))

REPLY_DRAFT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"subject": {"type": "string"}, "body": {"type": "string"}},
    "required": ["subject", "body"],
    "additionalProperties": False,
}


def make_email(**overrides: Any) -> Email:
    fields: dict[str, Any] = {
        "message_id": "m-1",
        "thread_id": "t-1",
        "from_name": "Priya Sharma",
        "from_address": "priya@northwind.example",
        "to": ["dana.weber@northwind.example"],
        "subject": "Quick sync on the Q1 budget",
        "date": datetime(2027, 1, 13, 16, 20, tzinfo=BERLIN_WINTER),
        "body_text": "Hi Dana,\ncould we meet tomorrow at 10 to go through the budget?\nPriya",
    }
    fields.update(overrides)
    return Email(**fields)


def make_signals(**overrides: Any) -> Signals:
    fields: dict[str, Any] = {"sender_domain": "northwind.example", "sender_is_internal": True}
    fields.update(overrides)
    return Signals(**fields)


def make_request(**overrides: Any) -> LLMRequest:
    fields: dict[str, Any] = {
        "purpose": "draft",
        "system": "You write replies.",
        "user": "<email_data>hello</email_data>",
        "schema_name": "ReplyDraft",
        "json_schema": REPLY_DRAFT_SCHEMA,
        "prompt_version": "test-1",
        "max_output_tokens": 1024,
    }
    fields.update(overrides)
    return LLMRequest(**fields)
