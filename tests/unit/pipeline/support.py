"""Fakes and builders shared by the pipeline tests (fictional people, reserved domains only)."""

from __future__ import annotations

import email as email_lib
from collections import deque
from datetime import UTC, datetime, timedelta, timezone
from email import policy
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from assistant.config import Settings
from assistant.domain.models import (
    BusyEvent,
    Classification,
    Email,
    LLMRequest,
    LLMResponse,
    MeetingDetails,
    ModelUsage,
    OutgoingEmail,
    ProposedTime,
    ReplyDraft,
    Signals,
)
from assistant.google.fake_calendar import FakeCalendar
from assistant.google.gmail import compose_message
from assistant.mail.parse import parse_rfc822
from assistant.mail.signals import compute_signals

BERLIN_WINTER = timezone(timedelta(hours=1))
FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "mail"
RECEIVED_AT = datetime(2027, 1, 11, 9, 0, tzinfo=BERLIN_WINTER)


# --------------------------------------------------------------------------- settings


def make_settings(**overrides: Any) -> Settings:
    """Settings independent of the environment and of any .env file."""
    values: dict[str, Any] = {
        "gmail_address": "assistant@northwind.example",
        "manager_email": "dana.weber@northwind.example",
        "manager_name": "Dana Weber",
        "manager_timezone": "Europe/Berlin",
        "internal_domains": "northwind.example",
        "label_prefix": "",
        "sales_decline_mode": "auto",
        "auto_reply_mode": "auto",
        "require_approval_for_all_sends": False,
        "approval_expiry_hours": 72,
    }
    return Settings(_env_file=None, **(values | overrides))  # type: ignore[call-arg]


# --------------------------------------------------------------------------- model fake


def usage(purpose: str, *, input_tokens: int = 1200, output_tokens: int = 80) -> ModelUsage:
    return ModelUsage(
        purpose=purpose,
        provider="scripted",
        model="scripted-model",
        prompt_version="v1",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        latency_ms=5,
    )


def answer(result: BaseModel | dict[str, Any], purpose: str) -> LLMResponse:
    """A model response carrying ``result`` as its JSON data."""
    data = result.model_dump(mode="json") if isinstance(result, BaseModel) else result
    return LLMResponse(data=data, usage=usage(purpose))


class ScriptedLLM:
    """An ``LLMClient`` that answers from a queue (responses or errors) and records requests."""

    def __init__(self, *answers: LLMResponse | Exception) -> None:
        self._answers: deque[LLMResponse | Exception] = deque(answers)
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if not self._answers:
            raise AssertionError(f"unexpected model call for {request.purpose}")
        result = self._answers.popleft()
        if isinstance(result, Exception):
            raise result
        return result


# --------------------------------------------------------------------------- calendar fake


class CountingCalendar(FakeCalendar):
    """The fake calendar, recording every window it was asked to list."""

    def __init__(self, events: list[BusyEvent] | tuple[BusyEvent, ...] = ()) -> None:
        super().__init__()
        self.windows: list[tuple[datetime, datetime]] = []
        for event in events:
            self.add_busy(event.start, event.end, event.summary, event.transparent, event.all_day)

    async def list_events(self, start: datetime, end: datetime) -> list[BusyEvent]:
        self.windows.append((start, end))
        return await super().list_events(start, end)


# --------------------------------------------------------------------------- domain objects


def make_email(**overrides: Any) -> Email:
    values: dict[str, Any] = {
        "message_id": "18c2f0a1b2c3",
        "thread_id": "18c2f0a1b2c3",
        "rfc822_message_id": "<CAF1234@mail.fernhill.example>",
        "references": ["<CAF1000@mail.fernhill.example>"],
        "from_name": "Sophie Laurent",
        "from_address": "sophie.laurent@fernhill.example",
        "to": ["dana.weber@northwind.example"],
        "subject": "Scope of the data-sharing pilot",
        "date": RECEIVED_AT,
        "body_text": "Hi Dana,\nwould Wednesday 13 January at 10:00 work for a call?\nSophie",
    }
    return Email.model_validate(values | overrides)


def make_signals(**overrides: Any) -> Signals:
    values: dict[str, Any] = {
        "sender_domain": "fernhill.example",
        "spf": "pass",
        "dkim": "pass",
        "dmarc": "pass",
    }
    return Signals.model_validate(values | overrides)


def proposed(start_local: str, source_phrase: str, **overrides: Any) -> ProposedTime:
    values: dict[str, Any] = {
        "start_local": start_local,
        "end_local": None,
        "timezone": None,
        "source_phrase": source_phrase,
    }
    return ProposedTime.model_validate(values | overrides)


def make_meeting(*times: ProposedTime, **overrides: Any) -> MeetingDetails:
    values: dict[str, Any] = {
        "topic": "Data-sharing pilot scope",
        "duration_minutes": 30,
        "location": "video call",
        "proposed": list(times),
    }
    return MeetingDetails.model_validate(values | overrides)


def make_classification(**overrides: Any) -> Classification:
    values: dict[str, Any] = {
        "primary_label": "TASK",
        "urgent": False,
        "is_financial_document": False,
        "language": "en",
        "reply_kind": "none",
        "confidence": "high",
        "summary": "Sophie asks for the signed pilot agreement.",
        "reason": "A direct request to the manager.",
        "meeting": None,
    }
    return Classification.model_validate(values | overrides)


def make_draft(**overrides: Any) -> ReplyDraft:
    values: dict[str, Any] = {
        "subject": "Re: Scope of the data-sharing pilot",
        "body": (
            "Hello Sophie,\r\n\r\nWednesday at 10:00 works for me.\r\n\r\n"
            "Best regards\r\nDana Weber"
        ),
    }
    return ReplyDraft.model_validate(values | overrides)


# --------------------------------------------------------------------------- real mail


def _arrival(raw: bytes) -> datetime:
    """When Gmail would have received this mail: the moment it was sent, else a fixed one."""
    written = email_lib.message_from_bytes(raw).get("Date")
    try:
        sent = parsedate_to_datetime(str(written))
    except ValueError:
        return RECEIVED_AT
    return sent if sent.utcoffset() is not None else sent.replace(tzinfo=UTC)


def parse_raw(raw: bytes, *, message_id: str = "msg-1", thread_id: str = "thr-1") -> Email:
    return parse_rfc822(
        raw,
        message_id=message_id,
        thread_id=thread_id,
        label_ids=["INBOX"],
        internal_date=_arrival(raw),
    )


def signals_for(email: Email, settings: Settings) -> Signals:
    return compute_signals(
        email,
        internal_domains=settings.internal_domain_list,
        own_address=settings.gmail_address,
    )


# --------------------------------------------------------------------------- sent mail

# Every header the Gmail adapter may write. X-Assistant-Key is the send idempotency key
# (DESIGN.md 5.3: Gmail replaces the Message-ID of sent mail but keeps that header).
SENT_HEADERS = frozenset(
    {
        "to",
        "subject",
        "message-id",
        "x-assistant-key",
        "in-reply-to",
        "references",
        "auto-submitted",
        "content-type",
        "content-transfer-encoding",
        "mime-version",
    }
)


def assert_sent_only_to(mail: OutgoingEmail, recipient: str) -> None:
    """Compose ``mail`` with the Gmail adapter's own code and parse it back: one recipient,
    no header outside SENT_HEADERS, none twice, no line break in any header value."""
    assert mail.to == recipient
    message = email_lib.message_from_bytes(compose_message(mail), policy=policy.default)
    names = [name.lower() for name in message]
    assert set(names) <= SENT_HEADERS
    assert len(names) == len(set(names))
    assert [address for _, address in getaddresses(message.get_all("To", []))] == [recipient]
    for value in (mail.subject, mail.message_id, mail.in_reply_to or "", *mail.references):
        assert not set(value) & set("\r\n\x00")
