"""Interfaces to the outside world. Real adapters and in-memory fakes implement these.

Label arguments are label *names*: the task's label names, the helper labels, or the
Gmail system names INBOX, SPAM, STARRED. Adapters map names to ids and create missing
user labels.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol

from assistant.domain.models import (
    ApprovalRequest,
    ApprovalStatus,
    AuditEntry,
    BusyEvent,
    CalendarEvent,
    Email,
    LedgerEntry,
    LLMRequest,
    LLMResponse,
    NewMessages,
    OutgoingEmail,
    SentMessage,
    TimeSlot,
)

# Seconds a caller waits for a named lock (``Locks.lock``) before its step fails and is retried:
# several calendar round trips, and well inside the time limit of one attempt.
LOCK_WAIT_SECONDS = 15.0

# The header that carries the idempotency key of a sent mail (``GmailPort.send`` and
# ``find_sent``). It is also how routing knows the assistant's own mail, so trimming an email
# must keep it. Gmail replaces the Message-ID of every mail sent through messages.send (measured
# live), but keeps a custom header unchanged.
KEY_HEADER = "X-Assistant-Key"

# Seconds one call to Gmail or Google Calendar may take (googleapiclient's own default). The
# transport enforces it; the time limits of the activities and polls (``workflows``) and the
# trial lease of the Google circuits (``wiring``) are computed from it, so that none of them
# gives up on a call that is still running.
GOOGLE_CALL_TIMEOUT_SECONDS = 60


class PermanentError(Exception):
    """An error that retrying cannot fix (bad request, invalid schema, missing permission)."""


class NotFoundError(PermanentError):
    """The object asked for does not exist (any more), for example a message deleted after it
    was listed. Callers may skip it; every other PermanentError means something is wrong."""


class CursorExpiredError(PermanentError):
    """The mail server no longer knows this cursor: what came after it can only be found with
    ``GmailPort.list_messages_since``."""


class ContentRefusedError(PermanentError):
    """The model provider refused this content (content filter, refusal). Retrying the same
    provider cannot help; a different provider may answer."""


class TransientError(Exception):
    """An error worth retrying (timeout, rate limit, 5xx).

    ``retry_after_seconds`` carries a wait the server itself asked for (``Retry-After``).
    """

    def __init__(self, *args: object, retry_after_seconds: float | None = None) -> None:
        super().__init__(*args)
        self.retry_after_seconds = retry_after_seconds


class EndpointProblem(StrEnum):
    """What a person has to repair at an endpoint. The values are stored and shown as they are."""

    AUTHENTICATION = "authentication"
    ACCESS_DENIED = "access denied"
    API_NOT_ENABLED = "API not enabled"
    MODEL_NOT_FOUND = "model or deployment not found"
    QUOTA_EXHAUSTED = "quota exhausted"
    BILLING = "billing"
    UNKNOWN = "unknown"


class EndpointUnavailableError(TransientError):
    """The endpoint will fail every request until a person fixes it. Retried and failed over like
    any transient error, but the circuit for that endpoint opens at once and for longer.

    The circuit stores and shows only ``problem``, never the message: that is for the log.
    """

    def __init__(
        self,
        *args: object,
        problem: EndpointProblem = EndpointProblem.UNKNOWN,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(*args, retry_after_seconds=retry_after_seconds)
        self.problem = problem


class RecentMessages(NewMessages):
    """The answer to ``GmailPort.list_messages_since``."""

    truncated: bool  # there was more mail than one listing may hold: the oldest is missing


class GmailPort(Protocol):
    """The monitored mailbox."""

    async def get_profile_address(self) -> str:
        """The address of the authenticated account, lower-cased."""
        ...

    async def list_new_messages(self, cursor: str | None) -> NewMessages:
        """Ids of messages added to the mailbox since ``cursor``, oldest first, and the new cursor.

        ``cursor=None`` starts from now and returns no messages. CursorExpiredError when the
        server no longer knows the cursor.
        """
        ...

    async def list_messages_since(self, since: datetime) -> RecentMessages:
        """A full sync: the inbox messages received since then (to the second), oldest first,
        with the cursor to go on from. Also the manager's approval replies written from the
        inbox itself."""
        ...

    async def get_message(self, message_id: str) -> Email:
        """The parsed message. NotFoundError when it was deleted since it was listed."""
        ...

    async def modify_labels(self, message_id: str, add: list[str], remove: list[str]) -> None:
        """Add and remove labels, by name. Safe to repeat; removing a label the message does
        not have, or that does not exist, changes nothing. NotFoundError when the message is
        gone."""
        ...

    async def send(self, mail: OutgoingEmail) -> SentMessage:
        """Send the mail with its idempotency key in the ``KEY_HEADER`` header.

        Not safe to repeat: after a TransientError the mail may have gone out, so ask
        ``find_sent`` first.
        """
        ...

    async def find_sent(self, key: str, *, thread_id: str | None = None) -> SentMessage | None:
        """A message this account already sent with this idempotency key (in
        ``KEY_HEADER``), if any. Used before re-sending."""
        ...


class CalendarPort(Protocol):
    """The manager's calendar."""

    async def list_events(self, start: datetime, end: datetime) -> list[BusyEvent]:
        """Events overlapping the window, recurring events expanded."""
        ...

    async def create_event(self, event: CalendarEvent) -> str:
        """Create the event and return its id. An existing event with the same id is success."""
        ...

    async def event_exists(self, event_id: str) -> bool:
        """True when an event with this id exists and is not cancelled (deleted)."""
        ...


class LLMClient(Protocol):
    """One model at one provider."""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """One model call returning JSON that matches ``request.json_schema``.

        Raises TransientError or PermanentError. Does not retry by itself.
        """
        ...


# The application's own state (``Store``, at the end) is made of the small interfaces below, one
# for each thing it holds. A component asks for the smallest one that does its job, so its
# signature says which data it can touch, and the two readers say that it changes nothing.
#
# For all of them: each method is atomic, also across processes. Times must be timezone-aware and
# come back in UTC. A value the database cannot hold (a naive time, a NUL character, a key that is
# too long) is a PermanentError, an unreachable database is a TransientError.


class PollProgress(Protocol):
    """How far the polls of the mailbox have come."""

    async def get_cursor(self) -> str | None:
        """The position in the mailbox to list from, or None before the first poll."""
        ...

    async def set_cursor(self, cursor: str) -> None:
        """Store the position. A numeric one never moves back, so a late poll cannot undo a
        newer one."""
        ...

    async def first_time(self, name: str, at: datetime) -> datetime:
        """The time kept under ``name``, in UTC. The first call stores ``at``; later ones change
        nothing and get that first time back."""
        ...

    async def mark_processed(self, message_id: str) -> bool:
        """Record the message as seen. True if recorded now, False if it was already there."""
        ...


class Ledger(Protocol):
    """One entry per side effect, by its key: the intent, then the outcome. It is what makes a
    repeated step act once."""

    async def ledger_begin(self, key: str, kind: str) -> LedgerEntry:
        """Record intent: NEW if created now, IN_FLIGHT if intent existed, DONE if completed."""
        ...

    async def ledger_complete(self, key: str, result: dict[str, Any]) -> None:
        """Record the outcome; the first one stays.

        ``result`` holds only str, int, bool, None, and lists and dicts of those. Anything
        else, floats included, is refused with PermanentError.
        """
        ...

    async def ledger_get(self, key: str) -> LedgerEntry | None:
        """The entry, IN_FLIGHT or DONE, without recording an intent."""
        ...


class ApprovalReader(Protocol):
    """The requests for the manager's approval, to look at."""

    async def get_approval(self, request_id: str) -> ApprovalRequest | None: ...
    async def get_approval_by_thread(self, thread_id: str) -> ApprovalRequest | None:
        """The most recent approval request whose approval thread is ``thread_id``."""
        ...

    async def list_approvals(
        self, status: ApprovalStatus | None = None, limit: int | None = None
    ) -> list[ApprovalRequest]:
        """Newest first; at most ``limit`` of them (None: all)."""
        ...

    async def list_message_approvals(self, message_id: str) -> list[ApprovalRequest]:
        """The requests made for one message, newest first."""
        ...


class Approvals(ApprovalReader, Protocol):
    """The requests for the manager's approval, each decided once."""

    async def save_approval(self, request: ApprovalRequest) -> None:
        """Insert the request, or replace it while it is pending; a decided one stays as it is.

        A save without a thread keeps the thread already known. PermanentError when the token
        belongs to another request.
        """
        ...

    async def set_approval_thread(self, request_id: str, thread_id: str) -> None:
        """Record the thread of the approval email, also on a decided request. PermanentError
        for an unknown request."""
        ...

    async def set_approval_status(
        self, request_id: str, status: ApprovalStatus, decided_at: datetime | None
    ) -> None:
        """Decide a pending request. The first decision stays, a later one is ignored.
        PermanentError for an unknown request, or for PENDING, which is no decision."""
        ...


class AuditReader(Protocol):
    """What was done with each message, to look at."""

    async def get_audit(self, message_id: str) -> AuditEntry | None: ...
    async def list_audit(self, limit: int = 100, offset: int = 0) -> list[AuditEntry]:
        """Most recently updated first."""
        ...

    async def unfinished_since(self, since: datetime, limit: int) -> list[datetime]:
        """When each email was taken on, after ``since``, that has a run but no entry yet: the
        oldest first, at most ``limit``."""
        ...


class AuditTrail(AuditReader, Protocol):
    """What was done with each message: one entry per message."""

    async def upsert_audit(self, entry: AuditEntry) -> None:
        """Store the message's one entry, unless the stored one has a later ``updated_at``."""
        ...


class StateReader(ApprovalReader, AuditReader, Protocol):
    """All that the pages and the metrics show. Nothing here changes anything."""


class SenderLimits(Protocol):
    """How many mails one address may cause in a while: the automatic replies to it, and the
    notifications to the manager about it. Addresses are compared without regard to case."""

    async def count_auto_replies(self, address: str, since: datetime) -> int:
        """How many automatic replies the address got after ``since``."""
        ...

    async def reserve_auto_reply(
        self, key: str, address: str, at: datetime, *, since: datetime, limit: int
    ) -> bool:
        """Count one more automatic reply unless ``limit`` went out after ``since``.

        Atomic, so replies prepared at the same time cannot exceed the limit together.
        ``key`` names the reply: asking again for one already counted is True and adds nothing.
        """
        ...

    async def reserve_notice(
        self, key: str, address: str, at: datetime, *, since: datetime, limit: int
    ) -> bool:
        """The same for the notifications to the manager about urgent mail from ``address``,
        counted apart from the automatic replies."""
        ...


class SlotHolds(Protocol):
    """Meeting times held between the decision and the approval request."""

    async def hold_slot(self, message_id: str, slot: TimeSlot, until: datetime) -> None:
        """Hold one time for the message; a later hold of the same message replaces it."""
        ...

    async def held_slots(self, now: datetime) -> dict[str, TimeSlot]:
        """The times held at ``now``, by message. A message with an approval request, whatever
        its status, holds nothing here: the request itself then says what it holds."""
        ...


class Locks(Protocol):
    """One at a time, across processes."""

    def lock(
        self, name: str, *, wait_seconds: float = LOCK_WAIT_SECONDS
    ) -> AbstractAsyncContextManager[None]:
        """Hold the named lock for the ``async with`` block. TransientError when it does not
        come free within ``wait_seconds``. A holder that dies releases it."""
        ...


class Store(PollProgress, Ledger, Approvals, AuditTrail, SenderLimits, SlotHolds, Locks, Protocol):
    """The application's own state, shared by every worker and the dashboard."""
