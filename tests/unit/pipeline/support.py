"""Fakes and checks of the pipeline tests."""

from __future__ import annotations

import email as email_lib
from collections import deque
from datetime import datetime
from email import policy
from email.utils import getaddresses
from pathlib import Path

from assistant.config import Settings
from assistant.domain.models import (
    BusyEvent,
    Email,
    LLMRequest,
    LLMResponse,
    OutgoingEmail,
    Signals,
)
from assistant.google.fake_calendar import FakeCalendar
from assistant.google.gmail import compose_message
from assistant.mail.signals import compute_signals

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "mail"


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
