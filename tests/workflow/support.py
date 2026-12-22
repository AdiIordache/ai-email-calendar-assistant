"""Fakes and builders shared by the activity and workflow tests."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from temporalio.testing import ActivityEnvironment

from assistant.config import Settings
from assistant.domain.models import (
    AuditEntry,
    CalendarEvent,
    Classification,
    Email,
    LLMRequest,
    LLMResponse,
    Outcome,
    OutgoingEmail,
    ReplyDraft,
    SentMessage,
)
from assistant.google.fake_calendar import FakeCalendar
from assistant.google.fake_gmail import FakeGmail
from assistant.ports import LLMClient, Store
from assistant.store.memory import MemoryStore
from assistant.store.postgres import PostgresStore
from assistant.workflows.activities import Activities
from assistant.workflows.approval_steps import ApprovalActivities
from assistant.workflows.deps import Deps
from tests.builders import RECEIVED_AT, answer, make_email, make_settings

OWN = "assistant@northwind.example"
MANAGER = "dana.weber@northwind.example"
SENDER = "sophie.laurent@fernhill.example"
MESSAGE_ID = "18c2f0a1b2c3"
DMARC_PASS = "mx.google.com; dmarc=pass header.from={domain}"


def dmarc_pass(domain: str = "fernhill.example") -> dict[str, str]:
    return {"authentication-results": DMARC_PASS.format(domain=domain)}


class ManualClock:
    """A clock that only moves when told to."""

    def __init__(self, now: datetime = RECEIVED_AT) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class ObservedGmail(FakeGmail):
    """FakeGmail that counts the calls reaching it and lets a test wait for sent mail."""

    def __init__(self, own_address: str = OWN, **kwargs: Any) -> None:
        super().__init__(own_address, **kwargs)
        self.calls: list[str] = []
        self.send_keys: list[str] = []  # every key a send was attempted with
        self._changed = asyncio.Condition()

    async def get_message(self, message_id: str) -> Email:
        self.calls.append("get_message")
        return await super().get_message(message_id)

    async def modify_labels(self, message_id: str, add: list[str], remove: list[str]) -> None:
        self.calls.append("modify_labels")
        await super().modify_labels(message_id, add, remove)

    async def find_sent(self, key: str, *, thread_id: str | None = None) -> SentMessage | None:
        self.calls.append("find_sent")
        return await super().find_sent(key, thread_id=thread_id)

    async def send(self, mail: OutgoingEmail) -> SentMessage:
        self.calls.append("send")
        self.send_keys.append(mail.message_id)
        try:
            return await super().send(mail)
        finally:
            async with self._changed:
                self._changed.notify_all()

    async def wait_for_sent(self, count: int) -> None:
        async with self._changed, asyncio.timeout(30):
            await self._changed.wait_for(lambda: len(self.sent) >= count)

    def sent_to(self, address: str) -> list[OutgoingEmail]:
        return [mail for mail in self.sent if mail.to == address]


class Observed(Store):
    """Mixed into a store: a test can wait for an audit entry, see every version of it, and
    lose the database once between a provider call and its record."""

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.audits: list[AuditEntry] = []
        self._changed = asyncio.Condition()
        self.fail_next_complete: Exception | None = None

    async def ledger_complete(self, key: str, result: dict[str, Any]) -> None:
        if self.fail_next_complete is not None:
            error, self.fail_next_complete = self.fail_next_complete, None
            raise error
        await super().ledger_complete(key, result)

    async def upsert_audit(self, entry: AuditEntry) -> None:
        await super().upsert_audit(entry)
        async with self._changed:
            self.audits.append(entry)
            self._changed.notify_all()

    async def wait_for_outcome(self, outcome: Outcome) -> AuditEntry:
        async with self._changed, asyncio.timeout(30):
            await self._changed.wait_for(lambda: any(e.outcome is outcome for e in self.audits))
        return next(e for e in self.audits if e.outcome is outcome)


class ObservedStore(Observed, MemoryStore):
    pass


class ObservedPostgresStore(Observed, PostgresStore):
    pass


class ObservedCalendar(FakeCalendar):
    """FakeCalendar that counts the attempts to create an event."""

    def __init__(self) -> None:
        super().__init__()
        self.create_attempts = 0

    async def create_event(self, event: CalendarEvent) -> str:
        self.create_attempts += 1
        return await super().create_event(event)


Reply = LLMResponse | Exception


class RoleLLM(LLMClient):
    """Answers by purpose. Queued replies come first, then the standing one."""

    def __init__(
        self,
        classification: Classification | Exception | None = None,
        draft: ReplyDraft | Exception | None = None,
        *,
        provider: str = "scripted",
    ) -> None:
        self.requests: list[LLMRequest] = []
        self.provider = provider
        self.standing = {"classify": classification, "draft": draft}
        self.queued: dict[str, deque[Exception]] = {"classify": deque(), "draft": deque()}

    def fail_next(self, purpose: str, error: Exception, times: int = 1) -> None:
        self.queued[purpose].extend([error] * times)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if self.queued[request.purpose]:
            raise self.queued[request.purpose].popleft()
        reply = self.standing[request.purpose]
        if reply is None:
            raise AssertionError(f"unexpected model call for {request.purpose}")
        if isinstance(reply, Exception):
            raise reply
        response = answer(reply, request.purpose)
        usage = response.usage.model_copy(update={"provider": self.provider})
        return response.model_copy(update={"usage": usage})


class EmailActivities(Activities, ApprovalActivities):
    """Every step of the email workflow on one object, for the tests; the worker registers the
    two classes one after the other."""

    def __init__(self, deps: Deps) -> None:
        Activities.__init__(self, deps)
        ApprovalActivities.__init__(self, deps)

    def all(self) -> list[Callable[..., Any]]:
        """In the order of a run, where the audit entry is last."""
        *before, audit = Activities.all(self)
        return [*before, *ApprovalActivities.all(self), audit]


class World:
    """One set of fakes and the activities built on them."""

    def __init__(
        self,
        *,
        llm: LLMClient | None = None,
        clock: Callable[[], datetime] | None = None,
        store: Observed | None = None,
        config: Settings | None = None,
        **settings: Any,
    ) -> None:
        self.clock = clock or ManualClock()
        self.settings: Settings = config or make_settings(**settings)
        self.gmail = ObservedGmail(self.settings.gmail_address, clock=self.clock)
        self.calendar = ObservedCalendar()
        self.store: Observed = store or ObservedStore()
        self.llm = llm or RoleLLM()
        self.env = ActivityEnvironment()
        self.deps = Deps(
            gmail=self.gmail,
            calendar=self.calendar,
            llm=self.llm,
            store=self.store,
            settings=self.settings,
            clock=self.clock,
            jitter=lambda: 0.0,
        )
        self.activities = EmailActivities(self.deps)

    def deliver(self, **overrides: Any) -> Email:
        email = make_email(**({"headers": dmarc_pass()} | overrides))
        self.gmail.deliver(email)
        return email
