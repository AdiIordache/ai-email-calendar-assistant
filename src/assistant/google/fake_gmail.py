"""FakeGmail: an in-memory GmailPort for workflow tests.

It behaves like Gmail where the workflows depend on it: a monotonic history cursor that
can expire, labels by name, threads (a reply joins its thread only as Gmail would let
it), sent mail that shows up in the mailbox with a Message-ID of its own (and in the
inbox, unread, when sent to the account itself), lookup by the X-Assistant-Key
idempotency key with the adapter's bounds, and the same header guards as the adapter.
Failures can be injected per method, including a send that succeeds and then reports an
error, the case the side-effect ledger exists for.
"""

from __future__ import annotations

import re
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from assistant.domain.models import (
    SYS_INBOX,
    SYS_SENT,
    Email,
    NewMessages,
    OutgoingEmail,
    SentMessage,
)
from assistant.google.gmail import (
    FIND_SENT_MAX,
    FIND_SENT_WINDOW,
    FULL_SYNC_MAX,
    SYSTEM_LABELS,
    compose_message,
    idempotency_key,
    parse_history_cursor,
    recipient_address,
)
from assistant.ports import (
    KEY_HEADER,
    CursorExpiredError,
    GmailPort,
    NotFoundError,
    PermanentError,
    RecentMessages,
)

_PORT_METHODS: Final = frozenset(
    {
        "get_profile_address",
        "list_new_messages",
        "list_messages_since",
        "get_message",
        "modify_labels",
        "send",
        "find_sent",
    }
)
_DRAFT: Final = "DRAFT"
_UNREAD: Final = "UNREAD"
# Reply and forward prefixes Gmail ignores when it compares subjects (English, German,
# Dutch, Scandinavian, full-width), any number of them, with optional "[n]" counters.
_SUBJECT_PREFIX: Final = re.compile(
    r"^(?:\s*(?:re|aw|antw(?:ort)?|sv|fwd?|wg|vs|\uff52\uff45)(?:\[\d+\])?\s*[:\uff1a])+",
    re.IGNORECASE,
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class _Stored:
    email: Email  # its label_ids are not used; ``labels`` is the current state
    labels: set[str]


class FakeGmail(GmailPort):
    """One mailbox owned by ``own_address``. ``clock`` stamps sent mail and replies."""

    def __init__(self, own_address: str, *, clock: Callable[[], datetime] | None = None) -> None:
        self.own_address = own_address.strip().lower()
        self.sent: list[OutgoingEmail] = []
        self._clock = clock or _utc_now
        self._mailbox: dict[str, _Stored] = {}  # in arrival order
        self._added: list[tuple[int, str]] = []  # (history id, message id)
        self._history_id = 1000
        self._expired_below = 0  # cursors below this are no longer known
        self._label_names: dict[str, str] = {}  # case-folded user label -> first spelling
        self._failures: dict[str, deque[Exception]] = defaultdict(deque)
        self._error_after_send: Exception | None = None
        self._last_id = 0

    # ----------------------------------------------------------------------- test helpers

    def deliver(self, email: Email) -> str:
        """Add an inbound message; it shows up in the next ``list_new_messages``.

        An empty ``message_id`` gets a generated one, an empty ``thread_id`` starts a new
        thread, and no ``label_ids`` means INBOX.
        """
        message_id = email.message_id or self._new_id()
        if message_id in self._mailbox:
            raise ValueError(f"message {message_id} is already in the mailbox")
        update = {"message_id": message_id, "thread_id": email.thread_id or message_id}
        self._add(email.model_copy(update=update, deep=True), email.label_ids or [SYS_INBOX])
        return message_id

    def reply_from(
        self,
        address: str,
        to_thread_id: str,
        body_text: str,
        labels: list[str] | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> str:
        """Simulate a reply from ``address`` arriving in a thread; returns its message id.

        ``headers`` are added to the reply's headers (names lower-cased, as the parser
        stores them) and win over the generated ones, e.g. Authentication-Results for an
        external manager's reply.
        """
        thread = [s.email for s in self._mailbox.values() if s.email.thread_id == to_thread_id]
        if not thread:
            raise ValueError(f"thread {to_thread_id} is not in the mailbox")
        subject, parent = thread[0].subject, thread[-1]
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        references = list(parent.references)
        reply_headers: dict[str, str] = {}
        if parent.rfc822_message_id:
            references.append(parent.rfc822_message_id)
            reply_headers["in-reply-to"] = parent.rfc822_message_id
        reply_headers.update({name.lower(): value for name, value in (headers or {}).items()})
        message_id = self._new_id()
        reply = Email(
            message_id=message_id,
            thread_id=to_thread_id,
            rfc822_message_id=f"<{message_id}@fake-gmail.invalid>",
            references=references,
            from_address=address.strip().lower(),
            to=[self.own_address],
            subject=subject,
            date=self._clock(),
            body_text=body_text,
            headers=reply_headers,
            label_ids=list(labels or [SYS_INBOX]),
        )
        return self.deliver(reply)

    def expire_cursor(self) -> None:
        """Make every cursor handed out so far behave like a history id Gmail has dropped."""
        self._history_id += 1
        self._expired_below = self._history_id

    def labels_of(self, message_id: str) -> set[str]:
        return set(self._mailbox[message_id].labels)

    def fail_next(self, method_name: str, error: Exception, times: int = 1) -> None:
        """Make the next ``times`` calls of a port method raise ``error`` before doing anything."""
        if method_name not in _PORT_METHODS:
            raise ValueError(f"{method_name!r} is not a GmailPort method")
        if times < 1:
            raise ValueError(f"times must be at least 1, got {times}")
        self._failures[method_name].extend([error] * times)

    def fail_after_send(self, error: Exception) -> None:
        """Make the next send go out and then raise ``error`` (a timeout after success)."""
        self._error_after_send = error

    @property
    def messages(self) -> dict[str, Email]:
        """Every message by id, in arrival order, with its current labels (copies)."""
        return {message_id: self._view(stored) for message_id, stored in self._mailbox.items()}

    @property
    def threads(self) -> dict[str, list[Email]]:
        """Messages grouped by thread id, each thread in arrival order (copies)."""
        threads: dict[str, list[Email]] = {}
        for stored in self._mailbox.values():
            threads.setdefault(stored.email.thread_id, []).append(self._view(stored))
        return threads

    # ----------------------------------------------------------------------- GmailPort

    async def get_profile_address(self) -> str:
        self._raise_injected("get_profile_address")
        return self.own_address

    async def list_new_messages(self, cursor: str | None) -> NewMessages:
        self._raise_injected("list_new_messages")
        current = str(self._history_id)
        if cursor is None:
            return NewMessages(message_ids=[], cursor=current)
        start = parse_history_cursor(cursor)
        if start < self._expired_below:
            raise CursorExpiredError(f"the history cursor {start} has expired")
        added = [
            message_id
            for history_id, message_id in self._added
            if history_id > start and _DRAFT not in self._mailbox[message_id].labels
        ]
        return NewMessages(message_ids=added, cursor=str(max(start, self._history_id)))

    async def list_messages_since(self, since: datetime) -> RecentMessages:
        """As the adapter's query: the date of an email is the time Gmail received it."""
        self._raise_injected("list_messages_since")
        bound = since.replace(microsecond=0)
        found = [
            message_id
            for message_id, stored in self._mailbox.items()
            if stored.email.date >= bound and _in_full_sync(stored)
        ]
        return RecentMessages(
            message_ids=found[-FULL_SYNC_MAX:],
            cursor=str(self._history_id),
            truncated=len(found) > FULL_SYNC_MAX,
        )

    async def get_message(self, message_id: str) -> Email:
        self._raise_injected("get_message")
        return self._view(self._stored(message_id))

    async def modify_labels(self, message_id: str, add: list[str], remove: list[str]) -> None:
        self._raise_injected("modify_labels")
        # Like the adapter: a label nobody ever used is on no message. When that leaves nothing
        # to change, Gmail is not asked, so a missing message goes unnoticed.
        added = {self._label(name) for name in add}
        removed = {self._existing_label(name) for name in remove} - {None}
        if not added and not removed:
            return
        stored = self._stored(message_id)
        stored.labels.update(added)
        stored.labels.difference_update(removed)

    async def send(self, mail: OutgoingEmail) -> SentMessage:
        self._raise_injected("send")
        compose_message(mail)  # the real adapter's guards
        # Gmail would send it again. Here it fails the test: preventing it is the ledger's job.
        if any(earlier.message_id == mail.message_id for earlier in self.sent):
            raise AssertionError(f"duplicate send of idempotency key {mail.message_id}")
        if mail.thread_id and mail.thread_id not in self._thread_ids():
            raise PermanentError(f"thread {mail.thread_id} not found")
        recipient = recipient_address(mail.to)
        message_id = self._new_id()
        thread_id = mail.thread_id if self._joins_thread(mail) else message_id
        rfc822_message_id = f"<fake-{message_id}@mail.gmail.com>"  # Gmail sets its own
        to_self = recipient == self.own_address
        self._add(
            Email(
                message_id=message_id,
                thread_id=thread_id,
                rfc822_message_id=rfc822_message_id,
                references=list(mail.references),
                from_address=self.own_address,
                to=[recipient],
                subject=mail.subject,
                date=self._clock(),
                body_text=mail.body_text,
                headers=_headers_of(mail, rfc822_message_id),
            ),
            [SYS_SENT, SYS_INBOX, _UNREAD] if to_self else [SYS_SENT],
        )
        self.sent.append(mail.model_copy(deep=True))
        if self._error_after_send is not None:
            error, self._error_after_send = self._error_after_send, None
            raise error
        return SentMessage(message_id=message_id, thread_id=thread_id)

    async def find_sent(self, key: str, *, thread_id: str | None = None) -> SentMessage | None:
        self._raise_injected("find_sent")
        wanted = idempotency_key(key)
        newest_first = list(reversed(self._mailbox.values()))  # spam and trash included
        if thread_id:
            for stored in newest_first:
                if stored.email.thread_id == thread_id and _is_sent_with_key(stored, wanted):
                    return _sent_message(stored)
        # Like the adapter: then the newest sent mail, within the same bounds.
        oldest = self._clock() - FIND_SENT_WINDOW
        sent = [stored for stored in newest_first if SYS_SENT in stored.labels]
        for stored in sent[:FIND_SENT_MAX]:
            if _is_sent_with_key(stored, wanted):
                return _sent_message(stored)
            if stored.email.date < oldest:
                return None
        return None

    # ----------------------------------------------------------------------- internals

    def _raise_injected(self, method_name: str) -> None:
        if self._failures[method_name]:
            raise self._failures[method_name].popleft()

    def _new_id(self) -> str:
        self._last_id += 1
        return f"{self._last_id:016x}"

    def _add(self, email: Email, labels: list[str]) -> None:
        names = {self._label(name) for name in labels}
        self._mailbox[email.message_id] = _Stored(email=email, labels=names)
        self._history_id += 1
        self._added.append((self._history_id, email.message_id))

    def _stored(self, message_id: str) -> _Stored:
        try:
            return self._mailbox[message_id]
        except KeyError:
            raise NotFoundError(f"message {message_id} not found") from None

    def _thread_ids(self) -> set[str]:
        return {stored.email.thread_id for stored in self._mailbox.values()}

    def _joins_thread(self, mail: OutgoingEmail) -> bool:
        """Gmail's rule for a sent mail with a threadId: it joins that thread only when
        In-Reply-To or References name a message of the thread and the subject matches
        that message's once reply prefixes are removed; otherwise it starts a new thread."""
        if not mail.thread_id:
            return False
        named = {*mail.references, *([mail.in_reply_to] if mail.in_reply_to else [])}
        subject = _base_subject(mail.subject)
        return any(
            stored.email.thread_id == mail.thread_id
            and stored.email.rfc822_message_id in named
            and _base_subject(stored.email.subject) == subject
            for stored in self._mailbox.values()
        )

    def _label(self, name: str) -> str:
        """The label's canonical name, registering a new user label under this spelling."""
        if name.upper() in SYSTEM_LABELS:  # the adapter finds "inbox" as INBOX in labels.list
            return name.upper()
        return self._label_names.setdefault(name.casefold(), name)

    def _existing_label(self, name: str) -> str | None:
        """The label's canonical name, or None for a user label never used before."""
        if name.upper() in SYSTEM_LABELS:
            return name.upper()
        return self._label_names.get(name.casefold())

    @staticmethod
    def _view(stored: _Stored) -> Email:
        return stored.email.model_copy(update={"label_ids": sorted(stored.labels)}, deep=True)


def _base_subject(subject: str) -> str:
    """The subject without reply or forward prefixes, case and runs of white space."""
    return " ".join(_SUBJECT_PREFIX.sub("", subject).split()).casefold()


def _in_full_sync(stored: _Stored) -> bool:
    """What the adapter's full-sync query matches, without its time bound: the inbox, and sent
    mail whose subject carries the approval tag."""
    approval = "assistant approval" in stored.email.subject.casefold()
    return SYS_INBOX in stored.labels or (SYS_SENT in stored.labels and approval)


def _is_sent_with_key(stored: _Stored, key: str) -> bool:
    """Only mail this account sent counts: mail from outside may copy the header."""
    found = stored.email.headers.get(KEY_HEADER.lower())
    return SYS_SENT in stored.labels and found is not None and found.strip() == key


def _sent_message(stored: _Stored) -> SentMessage:
    return SentMessage(message_id=stored.email.message_id, thread_id=stored.email.thread_id)


def _headers_of(mail: OutgoingEmail, rfc822_message_id: str) -> dict[str, str]:
    """The headers of a sent mail as Gmail stores it, names lower-cased as the parser stores
    them: Gmail's Message-ID, the idempotency key in X-Assistant-Key."""
    headers = {
        "to": mail.to,
        "subject": mail.subject,
        "message-id": rfc822_message_id,
        KEY_HEADER.lower(): idempotency_key(mail.message_id),
    }
    if mail.in_reply_to:
        headers["in-reply-to"] = mail.in_reply_to
    if mail.references:
        headers["references"] = " ".join(mail.references)
    if mail.auto_submitted:
        headers["auto-submitted"] = "auto-replied"
    headers.update({name.lower(): value for name, value in mail.extra_headers.items()})
    return headers
