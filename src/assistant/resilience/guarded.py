"""The ports behind their circuit breakers.

Each wrapper must define every method of its protocol: one it lacks would be inherited
from the protocol and quietly return None. A test compares them.
"""

from __future__ import annotations

from datetime import datetime

from assistant.domain.models import (
    BusyEvent,
    CalendarEvent,
    Email,
    LLMRequest,
    LLMResponse,
    NewMessages,
    OutgoingEmail,
    SentMessage,
)
from assistant.ports import CalendarPort, GmailPort, LLMClient, RecentMessages
from assistant.resilience.circuit import CircuitBreaker


class GuardedGmail(GmailPort):
    """A ``GmailPort`` whose every call goes through one breaker."""

    def __init__(self, inner: GmailPort, breaker: CircuitBreaker) -> None:
        self._inner = inner
        self._breaker = breaker

    async def get_profile_address(self) -> str:
        return await self._breaker.call(self._inner.get_profile_address)

    async def list_new_messages(self, cursor: str | None) -> NewMessages:
        return await self._breaker.call(lambda: self._inner.list_new_messages(cursor))

    async def list_messages_since(self, since: datetime) -> RecentMessages:
        return await self._breaker.call(lambda: self._inner.list_messages_since(since))

    async def get_message(self, message_id: str) -> Email:
        return await self._breaker.call(lambda: self._inner.get_message(message_id))

    async def modify_labels(self, message_id: str, add: list[str], remove: list[str]) -> None:
        await self._breaker.call(lambda: self._inner.modify_labels(message_id, add, remove))

    async def send(self, mail: OutgoingEmail) -> SentMessage:
        return await self._breaker.call(lambda: self._inner.send(mail))

    async def find_sent(self, key: str, *, thread_id: str | None = None) -> SentMessage | None:
        return await self._breaker.call(lambda: self._inner.find_sent(key, thread_id=thread_id))


class GuardedCalendar(CalendarPort):
    """A ``CalendarPort`` whose every call goes through one breaker."""

    def __init__(self, inner: CalendarPort, breaker: CircuitBreaker) -> None:
        self._inner = inner
        self._breaker = breaker

    async def list_events(self, start: datetime, end: datetime) -> list[BusyEvent]:
        return await self._breaker.call(lambda: self._inner.list_events(start, end))

    async def create_event(self, event: CalendarEvent) -> str:
        return await self._breaker.call(lambda: self._inner.create_event(event))

    async def event_exists(self, event_id: str) -> bool:
        return await self._breaker.call(lambda: self._inner.event_exists(event_id))


class GuardedLLM(LLMClient):
    """An ``LLMClient`` whose every call goes through one breaker."""

    def __init__(self, inner: LLMClient, breaker: CircuitBreaker) -> None:
        self._inner = inner
        self._breaker = breaker

    async def complete(self, request: LLMRequest) -> LLMResponse:
        return await self._breaker.call(lambda: self._inner.complete(request))
