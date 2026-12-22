"""GmailAdapter against a hand-written fake of the googleapiclient Gmail resource.

The fake records every call and checks it against the Gmail discovery document bundled
with googleapiclient (method names, parameter names, required parameters, enum values),
so a typo in a parameter name fails here instead of at the first live run.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import email
import email.policy
import json
import ssl
import threading
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any

import httplib2
import pytest
from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpMock
from httplib2.error import ServerNotFoundError

from assistant.domain.approval import APPROVAL_SUBJECT_START
from assistant.domain.models import Email, NewMessages, OutgoingEmail, SentMessage
from assistant.google.gmail import FULL_SYNC_MAX, GmailAdapter, full_sync_query
from assistant.ports import (
    CursorExpiredError,
    EndpointUnavailableError,
    NotFoundError,
    PermanentError,
    RecentMessages,
    TransientError,
)

# --------------------------------------------------------------------------- fake resource

# The real discovery client, used only to validate calls; it never sends a request.
_DISCOVERY = build("gmail", "v1", http=HttpMock(), cache_discovery=False, static_discovery=True)


def _check_against_discovery(method: str, kwargs: dict[str, Any]) -> None:
    """Raise TypeError if the real client would reject these arguments."""
    *resources, name = method.split(".")
    node = _DISCOVERY.users()
    for resource in resources:
        node = getattr(node, resource)()
    getattr(node, name)(**kwargs)


@dataclass(frozen=True)
class Call:
    method: str  # "getProfile", "history.list", "messages.send", ...
    kwargs: dict[str, Any]


class _Request:
    def __init__(self, service: FakeGmailService, method: str) -> None:
        self._service = service
        self._method = method

    def execute(self) -> Any:
        return self._service.outcome_for(self._method)


class _Resource:
    _CHILDREN = frozenset({"messages", "history", "labels", "threads"})

    def __init__(self, service: FakeGmailService, path: tuple[str, ...]) -> None:
        self._service = service
        self._path = path

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name in self._CHILDREN:
            return lambda: _Resource(self._service, (*self._path, name))

        def method(**kwargs: Any) -> _Request:
            return self._service.request(".".join((*self._path, name)), kwargs)

        return method


class FakeGmailService:
    """``service.users().messages().list(...).execute()`` with canned responses per method."""

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.execute_threads: list[int] = []
        self.during_execute: Callable[[], None] | None = None
        self._outcomes: dict[str, deque[Any]] = defaultdict(deque)

    def respond(self, method: str, *outcomes: Any) -> None:
        """Queue responses (dicts) or exceptions for the next calls of ``method``."""
        self._outcomes[method].extend(outcomes)

    def users(self) -> _Resource:
        return _Resource(self, ())

    def request(self, method: str, kwargs: dict[str, Any]) -> _Request:
        _check_against_discovery(method, kwargs)
        self.calls.append(Call(method, copy.deepcopy(kwargs)))
        return _Request(self, method)

    def outcome_for(self, method: str) -> Any:
        self.execute_threads.append(threading.get_ident())
        if self.during_execute is not None:
            self.during_execute()
        if not self._outcomes[method]:
            raise AssertionError(f"unexpected call to {method}")
        outcome = self._outcomes[method].popleft()
        if isinstance(outcome, BaseException):
            raise outcome
        return copy.deepcopy(outcome)

    @property
    def methods(self) -> list[str]:
        return [call.method for call in self.calls]

    def kwargs_of(self, method: str) -> list[dict[str, Any]]:
        return [call.kwargs for call in self.calls if call.method == method]


def http_error(
    status: int,
    *,
    reason: str | None = None,
    in_details: bool = False,
    content: bytes | None = None,
) -> HttpError:
    """An HttpError as googleapiclient raises it, with a Google JSON error body."""
    if content is None:
        error: dict[str, Any] = {"code": status, "message": "error"}
        if reason is not None:
            error["details" if in_details else "errors"] = [{"reason": reason}]
        content = json.dumps({"error": error}).encode()
    return HttpError(httplib2.Response({"status": status}), content)


@dataclass
class RecordingParser:
    """Stands in for the RFC 822 parser; its keyword-only signature is the contract."""

    calls: list[tuple[bytes, dict[str, Any]]] = field(default_factory=list)

    def __call__(
        self,
        raw: bytes,
        *,
        message_id: str,
        thread_id: str,
        label_ids: list[str],
        internal_date: datetime,
    ) -> Email:
        meta = {
            "message_id": message_id,
            "thread_id": thread_id,
            "label_ids": label_ids,
            "internal_date": internal_date,
        }
        self.calls.append((raw, meta))
        return Email(
            message_id=message_id,
            thread_id=thread_id,
            from_address="sender@example.com",
            subject=raw.decode(),
            date=internal_date,
            label_ids=label_ids,
        )


PROFILE = {"emailAddress": "assistant@example.com", "historyId": "900"}


@pytest.fixture
def service() -> FakeGmailService:
    return FakeGmailService()


@pytest.fixture
def parser() -> RecordingParser:
    return RecordingParser()


@pytest.fixture
def adapter(service: FakeGmailService, parser: RecordingParser) -> GmailAdapter:
    return GmailAdapter(service, parser=parser)


def _added(message_id: str, *label_ids: str) -> dict[str, Any]:
    return {
        "message": {"id": message_id, "threadId": f"t-{message_id}", "labelIds": list(label_ids)}
    }


# --------------------------------------------------------------------------- profile


async def test_profile_address_is_lower_cased(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("getProfile", {"emailAddress": "Assistant@Example.COM", "historyId": "1"})

    assert await adapter.get_profile_address() == "assistant@example.com"
    assert service.kwargs_of("getProfile") == [{"userId": "me"}]


# --------------------------------------------------------------------------- list_new_messages


async def test_without_a_cursor_no_ids_are_returned_and_the_cursor_is_the_current_history_id(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("getProfile", PROFILE)

    result = await adapter.list_new_messages(None)

    assert result == NewMessages(message_ids=[], cursor="900")
    assert service.methods == ["getProfile"]


@pytest.mark.parametrize("cursor", ["", "abc", "12a", "-5", " 12", "1.0", "١٢"])
async def test_a_cursor_that_is_not_a_history_id_is_rejected(
    cursor: str, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    with pytest.raises(PermanentError):
        await adapter.list_new_messages(cursor)
    assert service.calls == []


async def test_history_is_followed_across_pages_oldest_first(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond(
        "history.list",
        {
            "history": [
                {"id": "101", "messagesAdded": [_added("m1", "INBOX")]},
                {"id": "102", "messagesAdded": [_added("m2", "INBOX", "UNREAD")]},
            ],
            "nextPageToken": "page-2",
            "historyId": "150",
        },
        {"history": [{"id": "103", "messagesAdded": [_added("m3", "INBOX")]}], "historyId": "150"},
    )

    result = await adapter.list_new_messages("100")

    assert result.message_ids == ["m1", "m2", "m3"]
    first, second = service.kwargs_of("history.list")
    assert first == {"userId": "me", "startHistoryId": "100", "historyTypes": ["messageAdded"]}
    assert second == first | {"pageToken": "page-2"}


async def test_a_message_added_twice_is_listed_once(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond(
        "history.list",
        {
            "history": [
                {"id": "101", "messagesAdded": [_added("m1", "INBOX"), _added("m2", "INBOX")]},
                {"id": "102", "messagesAdded": [_added("m1", "INBOX")]},
            ],
            "historyId": "102",
        },
    )

    result = await adapter.list_new_messages("100")

    assert result.message_ids == ["m1", "m2"]


async def test_drafts_are_skipped_but_sent_and_unlabelled_messages_are_kept(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    unlabelled = {"message": {"id": "m4", "threadId": "t-m4"}}
    service.respond(
        "history.list",
        {
            "history": [
                {"id": "101", "messagesAdded": [_added("draft", "DRAFT")]},
                {"id": "102", "messagesAdded": [_added("approval-reply", "SENT")]},
                {"id": "103", "messagesAdded": [_added("m3", "INBOX")]},
                {"id": "104", "messagesAdded": [unlabelled]},
            ],
            "historyId": "104",
        },
    )

    result = await adapter.list_new_messages("100")

    assert result.message_ids == ["approval-reply", "m3", "m4"]


async def test_the_new_cursor_is_the_first_pages_history_id(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    # Later pages report the mailbox's history id at the time they are fetched. If the
    # page tokens list only what existed at the first page, records between the first and
    # a later page's id are on no page: taking the later id would skip them for good.
    # The first page's id at worst lists those messages again; the store de-duplicates.
    service.respond(
        "history.list",
        {
            "history": [{"id": "120", "messagesAdded": [_added("m1", "INBOX")]}],
            "nextPageToken": "page-2",
            "historyId": "150",
        },
        {"history": [{"id": "140", "messagesAdded": [_added("m2", "INBOX")]}], "historyId": "170"},
    )

    result = await adapter.list_new_messages("100")

    assert result == NewMessages(message_ids=["m1", "m2"], cursor="150")


async def test_without_a_history_id_on_the_first_page_the_cursor_stays(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond(
        "history.list", {"history": [], "nextPageToken": "page-2"}, {"historyId": "170"}
    )

    result = await adapter.list_new_messages("100")

    assert result == NewMessages(message_ids=[], cursor="100")


async def test_the_cursor_never_moves_backwards(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("history.list", {"historyId": "150"})

    result = await adapter.list_new_messages("200")

    assert result == NewMessages(message_ids=[], cursor="200")


async def test_an_expired_cursor_is_reported_as_such(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("history.list", http_error(404))

    with pytest.raises(CursorExpiredError):
        await adapter.list_new_messages("100")
    assert service.methods == ["history.list"]


async def test_a_cursor_may_also_expire_on_a_later_page(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond(
        "history.list",
        {"history": [{"id": "101", "messagesAdded": [_added("m1")]}], "nextPageToken": "p2"},
        http_error(404),
    )

    with pytest.raises(CursorExpiredError):
        await adapter.list_new_messages("100")


# --------------------------------------------------------------------------- full sync

SINCE = datetime(2026, 12, 14, 9, 30, tzinfo=UTC)
SINCE_QUERY = 'after:1797240600 (in:inbox OR (in:sent subject:"Assistant approval"))'


def _page(*ids: str, token: str | None = None) -> dict[str, Any]:
    page: dict[str, Any] = {"messages": [{"id": i, "threadId": "t"} for i in ids]}
    return page | ({"nextPageToken": token} if token else {})


async def test_a_full_sync_lists_the_mail_since_a_time_oldest_first(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("getProfile", PROFILE)
    service.respond("messages.list", _page("newest", "oldest"))

    result = await adapter.list_messages_since(SINCE)

    assert result == RecentMessages(message_ids=["oldest", "newest"], cursor="900", truncated=False)
    # The profile is read before the listing, so a message arriving in between is seen
    # twice rather than missed.
    assert service.methods == ["getProfile", "messages.list"]
    # The query also finds the reply of a manager who is the inbox itself: it is only SENT.
    assert service.kwargs_of("messages.list") == [
        {"userId": "me", "q": SINCE_QUERY, "maxResults": 500}
    ]


def test_the_bound_of_a_full_sync_is_in_whole_seconds_never_later_than_asked() -> None:
    berlin = timezone(timedelta(hours=1))
    late = (SINCE + timedelta(microseconds=999_999)).astimezone(berlin)

    assert full_sync_query(SINCE) == full_sync_query(late) == SINCE_QUERY


def test_the_full_sync_looks_for_sent_approval_requests_by_the_words_of_their_subject() -> None:
    words = APPROVAL_SUBJECT_START.strip("[ ")

    assert f'subject:"{words}"' in full_sync_query(SINCE)


async def test_a_full_sync_follows_every_page_oldest_first(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("getProfile", PROFILE)
    service.respond(
        "messages.list", _page("m5", "m4", token="p2"), _page("m3", "m2", token="p3"), _page("m1")
    )

    result = await adapter.list_messages_since(SINCE)

    assert result.message_ids == ["m1", "m2", "m3", "m4", "m5"]
    pages = service.kwargs_of("messages.list")
    assert [kwargs.get("pageToken") for kwargs in pages] == [None, "p2", "p3"]


async def test_a_full_sync_stops_at_2000_messages_and_keeps_the_newest(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    ids = [f"m{n}" for n in range(2000, 0, -1)]  # newest first, as Gmail lists them
    pages = [_page(*ids[n : n + 500], token=f"p{n}") for n in range(0, 2000, 500)]
    pages.append(_page("m0", token="more"))
    service.respond("getProfile", PROFILE)
    service.respond("messages.list", *pages)

    result = await adapter.list_messages_since(SINCE)

    assert FULL_SYNC_MAX == 2000
    assert result.message_ids == ids[::-1]
    assert result.truncated
    assert [k["maxResults"] for k in service.kwargs_of("messages.list")] == [500] * 4 + [1]


async def test_a_full_sync_asks_for_one_more_than_the_cap_to_know_what_it_cuts_off(
    service: FakeGmailService, parser: RecordingParser
) -> None:
    adapter = GmailAdapter(service, parser=parser, full_sync_max=3)
    service.respond("getProfile", PROFILE)
    service.respond("messages.list", _page("m5", "m4", token="p2"), _page("m3", "m2", token="p3"))

    result = await adapter.list_messages_since(SINCE)

    assert (result.message_ids, result.truncated) == (["m3", "m4", "m5"], True)
    assert [kwargs["maxResults"] for kwargs in service.kwargs_of("messages.list")] == [4, 2]


async def test_a_full_sync_that_ends_exactly_at_the_cap_is_complete(
    service: FakeGmailService, parser: RecordingParser
) -> None:
    adapter = GmailAdapter(service, parser=parser, full_sync_max=2)
    service.respond("getProfile", PROFILE)
    service.respond("messages.list", _page("m2", "m1"))

    result = await adapter.list_messages_since(SINCE)

    assert (result.message_ids, result.truncated) == (["m1", "m2"], False)


async def test_a_full_sync_uses_the_configured_account(
    service: FakeGmailService, parser: RecordingParser
) -> None:
    adapter = GmailAdapter(service, parser=parser, user_id="assistant@example.com")
    service.respond("getProfile", PROFILE)
    service.respond("messages.list", _page("m1"))

    await adapter.list_messages_since(SINCE)

    assert service.kwargs_of("getProfile") == [{"userId": "assistant@example.com"}]
    assert service.kwargs_of("messages.list")[0]["userId"] == "assistant@example.com"


def test_a_full_sync_cap_below_one_is_refused(
    service: FakeGmailService, parser: RecordingParser
) -> None:
    with pytest.raises(ValueError, match="full_sync_max"):
        GmailAdapter(service, parser=parser, full_sync_max=0)


@pytest.mark.parametrize(
    ("error", "expected"), [(http_error(400), PermanentError), (http_error(503), TransientError)]
)
async def test_other_history_errors_do_not_look_like_an_expired_cursor(
    error: HttpError,
    expected: type[Exception],
    service: FakeGmailService,
    adapter: GmailAdapter,
) -> None:
    service.respond("history.list", error)

    with pytest.raises(expected) as caught:
        await adapter.list_new_messages("100")
    assert not isinstance(caught.value, CursorExpiredError)
    assert service.methods == ["history.list"]


# --------------------------------------------------------------------------- error mapping


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (http_error(400), PermanentError),
        (http_error(401), EndpointUnavailableError),
        (http_error(403, reason="insufficientPermissions"), PermanentError),
        (http_error(403, content=b"Forbidden"), PermanentError),
        (http_error(403, reason="rateLimitExceeded"), TransientError),
        (http_error(403, reason="userRateLimitExceeded"), TransientError),
        (http_error(403, reason="RATE_LIMIT_EXCEEDED", in_details=True), TransientError),
        (http_error(404), PermanentError),
        (http_error(408), TransientError),
        (http_error(409), PermanentError),
        (http_error(429), TransientError),
        (http_error(500), TransientError),
        (http_error(502), TransientError),
        (http_error(503), TransientError),
        (TimeoutError("timed out"), TransientError),
        (ConnectionResetError("reset by peer"), TransientError),
        (ssl.SSLError("bad record mac"), TransientError),
        (ServerNotFoundError("Unable to find the server"), TransientError),
        (TransportError("connection aborted"), TransientError),
        (RefreshError("temporarily unavailable", retryable=True), TransientError),
        (
            RefreshError("invalid_grant: Token has been expired or revoked."),
            EndpointUnavailableError,
        ),
    ],
    ids=lambda value: repr(value)[:60] if isinstance(value, BaseException) else value.__name__,
)
async def test_errors_are_mapped_to_transient_or_permanent(
    error: Exception,
    expected: type[Exception],
    service: FakeGmailService,
    adapter: GmailAdapter,
) -> None:
    service.respond("getProfile", error)

    with pytest.raises(expected) as caught:
        await adapter.get_profile_address()
    # The original error is chained. (asyncio re-creates a builtin TimeoutError when it
    # crosses from the worker thread, so compare type and text rather than identity.)
    cause = caught.value.__cause__
    assert type(cause) is type(error)
    assert str(cause) == str(error)


async def test_a_refused_refresh_token_tells_the_operator_to_run_the_auth_step_again(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("getProfile", RefreshError("invalid_grant"))

    with pytest.raises(EndpointUnavailableError, match="make auth"):
        await adapter.get_profile_address()


async def test_unexpected_errors_propagate_unchanged(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    bug = KeyError("emailAddress")
    service.respond("getProfile", bug)

    with pytest.raises(KeyError) as caught:
        await adapter.get_profile_address()
    assert caught.value is bug


# --------------------------------------------------------------------------- threading


async def test_api_calls_run_outside_the_event_loop_thread(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("getProfile", PROFILE)

    await adapter.get_profile_address()

    assert service.execute_threads
    assert threading.get_ident() not in service.execute_threads


class _BlockFirstExecute:
    """Blocks the first execute() until released and records the peak concurrency."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.peak = 0
        self._active = 0
        self._lock = threading.Lock()

    def __call__(self) -> None:
        with self._lock:
            self._active += 1
            self.peak = max(self.peak, self._active)
        if not self.started.is_set():
            self.started.set()
            self.release.wait(timeout=5)
        with self._lock:
            self._active -= 1


async def _let_other_tasks_run() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


async def test_api_calls_never_run_at_the_same_time(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    gate = _BlockFirstExecute()
    service.during_execute = gate
    service.respond("getProfile", PROFILE, PROFILE)

    first = asyncio.create_task(adapter.get_profile_address())
    second = asyncio.create_task(adapter.get_profile_address())
    await asyncio.to_thread(gate.started.wait, 5)
    await _let_other_tasks_run()
    assert len(service.execute_threads) == 1  # the second call waits for the first
    gate.release.set()
    await asyncio.gather(first, second)

    assert gate.peak == 1


async def test_a_cancelled_call_still_blocks_the_next_one_until_its_thread_finishes(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    gate = _BlockFirstExecute()
    service.during_execute = gate
    service.respond("getProfile", PROFILE, PROFILE)

    first = asyncio.create_task(adapter.get_profile_address())
    await asyncio.to_thread(gate.started.wait, 5)
    first.cancel()
    second = asyncio.create_task(adapter.get_profile_address())
    await _let_other_tasks_run()
    assert not first.done()  # it ends together with its request
    assert len(service.execute_threads) == 1  # the abandoned request is still running
    gate.release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second

    assert gate.peak == 1


# --------------------------------------------------------------------------- get_message


async def test_the_raw_message_is_decoded_and_handed_to_the_parser_with_its_metadata(
    service: FakeGmailService, parser: RecordingParser, adapter: GmailAdapter
) -> None:
    raw = "Subject: Grüße ?>\r\n\r\nHallo ?>".encode()
    encoded = base64.urlsafe_b64encode(raw).decode()
    assert encoded.endswith("=")  # Gmail may drop this padding
    assert "_" in encoded  # and uses the URL-safe alphabet
    service.respond(
        "messages.get",
        {
            "id": "m1",
            "threadId": "t1",
            "labelIds": ["INBOX", "UNREAD"],
            "internalDate": "1734567890123",
            "raw": encoded.rstrip("="),
        },
    )

    email = await adapter.get_message("m1")

    assert service.kwargs_of("messages.get") == [{"userId": "me", "id": "m1", "format": "raw"}]
    [(parsed_raw, meta)] = parser.calls
    assert parsed_raw == raw
    assert meta == {
        "message_id": "m1",
        "thread_id": "t1",
        "label_ids": ["INBOX", "UNREAD"],
        "internal_date": datetime(2024, 12, 19, 0, 24, 50, 123000, tzinfo=UTC),
    }
    assert email.message_id == "m1"


async def test_a_message_without_labels_is_parsed_with_no_label_ids(
    service: FakeGmailService, parser: RecordingParser, adapter: GmailAdapter
) -> None:
    raw = base64.urlsafe_b64encode(b"Subject: x\r\n\r\n").decode()
    service.respond("messages.get", {"id": "m1", "threadId": "t1", "internalDate": "0", "raw": raw})

    await adapter.get_message("m1")

    [(_, meta)] = parser.calls
    assert meta["label_ids"] == []
    assert meta["internal_date"] == datetime(1970, 1, 1, tzinfo=UTC)


async def test_an_undecodable_raw_message_is_a_permanent_error(
    service: FakeGmailService, parser: RecordingParser, adapter: GmailAdapter
) -> None:
    service.respond(
        "messages.get", {"id": "m1", "threadId": "t1", "internalDate": "0", "raw": "abcde"}
    )

    with pytest.raises(PermanentError):
        await adapter.get_message("m1")
    assert parser.calls == []


async def test_a_message_deleted_after_it_was_listed_is_not_found(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("messages.get", http_error(404))

    with pytest.raises(NotFoundError):
        await adapter.get_message("gone")


async def test_labelling_a_deleted_message_is_not_found(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("messages.modify", http_error(404))

    with pytest.raises(NotFoundError):
        await adapter.modify_labels("gone", ["STARRED"], ["INBOX"])
    assert service.methods == ["messages.modify"]  # system labels only: no label reload


@pytest.mark.parametrize(
    ("method", "call"),
    [
        ("messages.send", lambda adapter: adapter.send(_outgoing())),
        ("labels.list", lambda adapter: adapter.modify_labels("m1", ["Finance"], [])),
        ("getProfile", lambda adapter: adapter.get_profile_address()),
    ],
)
async def test_other_404s_are_permanent_but_not_a_missing_message(
    method: str,
    call: Callable[[GmailAdapter], Any],
    service: FakeGmailService,
    adapter: GmailAdapter,
) -> None:
    # A send into a thread Gmail does not know must not look like "skip this message".
    service.respond(method, http_error(404))

    with pytest.raises(PermanentError) as caught:
        await call(adapter)
    assert not isinstance(caught.value, NotFoundError)


# --------------------------------------------------------------------------- modify_labels

LABELS = {
    "labels": [
        {"id": "INBOX", "name": "INBOX", "type": "system"},
        {"id": "Label_1", "name": "Finance", "type": "user"},
        {"id": "Label_2", "name": "URGENT", "type": "user"},
    ]
}


def _modify_bodies(service: FakeGmailService) -> list[dict[str, Any]]:
    return [kwargs["body"] for kwargs in service.kwargs_of("messages.modify")]


async def test_nothing_is_sent_when_there_is_nothing_to_change(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    await adapter.modify_labels("m1", [], [])

    assert service.calls == []


async def test_system_labels_pass_through_as_ids_without_a_label_lookup(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("messages.modify", {"id": "m1"})

    await adapter.modify_labels("m1", ["STARRED", "SPAM", "IMPORTANT"], ["INBOX", "UNREAD"])

    assert service.methods == ["messages.modify"]
    assert service.kwargs_of("messages.modify") == [
        {
            "userId": "me",
            "id": "m1",
            "body": {
                "addLabelIds": ["STARRED", "SPAM", "IMPORTANT"],
                "removeLabelIds": ["INBOX", "UNREAD"],
            },
        }
    ]


async def test_user_labels_resolve_case_insensitively_from_one_cached_listing(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("labels.list", LABELS)
    service.respond("messages.modify", {"id": "m1"}, {"id": "m2"})

    await adapter.modify_labels("m1", ["finance"], [])
    await adapter.modify_labels("m2", ["Urgent", "FINANCE"], [])

    assert service.methods == ["labels.list", "messages.modify", "messages.modify"]
    assert _modify_bodies(service) == [
        {"addLabelIds": ["Label_1"], "removeLabelIds": []},
        {"addLabelIds": ["Label_2", "Label_1"], "removeLabelIds": []},
    ]


async def test_a_label_named_twice_is_sent_once(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("labels.list", LABELS)
    service.respond("messages.modify", {"id": "m1"})

    await adapter.modify_labels("m1", ["Finance", "finance", "STARRED", "STARRED"], [])

    assert _modify_bodies(service) == [
        {"addLabelIds": ["Label_1", "STARRED"], "removeLabelIds": []}
    ]


async def test_a_missing_label_is_created_once_and_then_reused(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("labels.list", LABELS)
    service.respond("labels.create", {"id": "Label_9", "name": "NeedsReview", "type": "user"})
    service.respond("messages.modify", {"id": "m1"}, {"id": "m2"})

    await adapter.modify_labels("m1", ["NeedsReview"], [])
    await adapter.modify_labels("m2", ["needsreview"], [])

    assert service.kwargs_of("labels.create") == [
        {
            "userId": "me",
            "body": {
                "name": "NeedsReview",
                "labelListVisibility": "labelShow",
                "messageListVisibility": "show",
            },
        }
    ]
    assert [body["addLabelIds"] for body in _modify_bodies(service)] == [["Label_9"], ["Label_9"]]


async def test_a_nested_label_gets_its_missing_parents_created_first(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("labels.list", {"labels": []})
    service.respond(
        "labels.create",
        {"id": "Label_A", "name": "Assistant"},
        {"id": "Label_B", "name": "Assistant/Review"},
        {"id": "Label_C", "name": "Assistant/Review/Late"},
    )
    service.respond("messages.modify", {"id": "m1"})

    await adapter.modify_labels("m1", ["Assistant/Review/Late"], [])

    created = [kwargs["body"]["name"] for kwargs in service.kwargs_of("labels.create")]
    assert created == ["Assistant", "Assistant/Review", "Assistant/Review/Late"]
    assert _modify_bodies(service) == [{"addLabelIds": ["Label_C"], "removeLabelIds": []}]


async def test_an_existing_parent_label_is_not_created_again(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("labels.list", {"labels": [{"id": "Label_A", "name": "assistant"}]})
    service.respond("labels.create", {"id": "Label_B", "name": "Assistant/Review"})
    service.respond("messages.modify", {"id": "m1"})

    await adapter.modify_labels("m1", ["Assistant/Review"], [])

    created = [kwargs["body"]["name"] for kwargs in service.kwargs_of("labels.create")]
    assert created == ["Assistant/Review"]


async def test_a_label_created_elsewhere_since_the_listing_is_found_after_a_conflict(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    created_elsewhere = {"id": "Label_7", "name": "Marketing", "type": "user"}
    service.respond("labels.list", LABELS, {"labels": [*LABELS["labels"], created_elsewhere]})
    service.respond("labels.create", http_error(409))
    service.respond("messages.modify", {"id": "m1"})

    await adapter.modify_labels("m1", ["MARKETING"], [])

    assert service.methods == ["labels.list", "labels.create", "labels.list", "messages.modify"]
    assert _modify_bodies(service) == [{"addLabelIds": ["Label_7"], "removeLabelIds": []}]


async def test_a_conflict_without_a_matching_label_is_permanent(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("labels.list", LABELS, LABELS)
    service.respond("labels.create", http_error(409))

    with pytest.raises(PermanentError, match="Marketing"):
        await adapter.modify_labels("m1", ["Marketing"], [])
    assert "messages.modify" not in service.methods


async def test_an_unknown_label_is_never_created_just_to_be_removed(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("labels.list", LABELS)
    service.respond("messages.modify", {"id": "m1"})

    await adapter.modify_labels("m1", ["STARRED"], ["NeverSeen", "Finance"])

    assert "labels.create" not in service.methods
    assert _modify_bodies(service) == [{"addLabelIds": ["STARRED"], "removeLabelIds": ["Label_1"]}]


async def test_removing_only_unknown_labels_sends_nothing(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("labels.list", LABELS)

    await adapter.modify_labels("m1", [], ["NeverSeen"])

    assert service.methods == ["labels.list"]


async def test_applying_the_same_change_twice_is_safe(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("labels.list", LABELS)
    service.respond("messages.modify", {"id": "m1"}, {"id": "m1"})

    await adapter.modify_labels("m1", ["Finance", "STARRED"], ["INBOX"])
    await adapter.modify_labels("m1", ["Finance", "STARRED"], ["INBOX"])

    assert service.methods == ["labels.list", "messages.modify", "messages.modify"]
    first, second = service.kwargs_of("messages.modify")
    assert first == second


async def test_a_failed_label_listing_is_not_cached(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("labels.list", http_error(503), LABELS)
    service.respond("messages.modify", {"id": "m1"})

    with pytest.raises(TransientError):
        await adapter.modify_labels("m1", ["Finance"], [])
    await adapter.modify_labels("m1", ["Finance"], [])

    assert _modify_bodies(service) == [{"addLabelIds": ["Label_1"], "removeLabelIds": []}]


async def test_a_label_deleted_in_gmail_is_looked_up_again_created_and_applied(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    # The cached id of "Finance" is stale: the user deleted the label while the worker ran.
    without_finance = {
        "labels": [label for label in LABELS["labels"] if label["name"] != "Finance"]
    }
    service.respond("labels.list", LABELS, without_finance)
    service.respond("messages.modify", http_error(400), {"id": "m1"})
    service.respond("labels.create", {"id": "Label_9", "name": "Finance", "type": "user"})

    await adapter.modify_labels("m1", ["Finance", "STARRED"], ["INBOX"])

    assert service.methods == [
        "labels.list",
        "messages.modify",
        "labels.list",
        "labels.create",
        "messages.modify",
    ]
    assert _modify_bodies(service) == [
        {"addLabelIds": ["Label_1", "STARRED"], "removeLabelIds": ["INBOX"]},
        {"addLabelIds": ["Label_9", "STARRED"], "removeLabelIds": ["INBOX"]},
    ]


async def test_the_label_lookup_is_retried_once_only(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("labels.list", LABELS, LABELS)
    service.respond("messages.modify", http_error(400), http_error(400))

    with pytest.raises(PermanentError):
        await adapter.modify_labels("m1", ["Finance"], [])
    assert service.methods == ["labels.list", "messages.modify", "labels.list", "messages.modify"]


async def test_a_deleted_message_with_user_labels_is_not_found_after_one_lookup(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("labels.list", LABELS, LABELS)
    service.respond("messages.modify", http_error(404), http_error(404))

    with pytest.raises(NotFoundError):
        await adapter.modify_labels("gone", ["Finance"], [])
    assert service.methods == ["labels.list", "messages.modify", "labels.list", "messages.modify"]


async def test_a_bad_request_with_only_system_labels_is_not_retried(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("messages.modify", http_error(400))

    with pytest.raises(PermanentError):
        await adapter.modify_labels("m1", ["STARRED"], ["INBOX"])
    assert service.methods == ["messages.modify"]


async def test_removing_a_label_deleted_in_gmail_needs_no_second_change(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    without_finance = {
        "labels": [label for label in LABELS["labels"] if label["name"] != "Finance"]
    }
    service.respond("labels.list", LABELS, without_finance)
    service.respond("messages.modify", http_error(400))

    await adapter.modify_labels("m1", [], ["Finance"])

    assert service.methods == ["labels.list", "messages.modify", "labels.list"]
    assert "labels.create" not in service.methods


# --------------------------------------------------------------------------- send


def _outgoing(**overrides: Any) -> OutgoingEmail:
    values: dict[str, Any] = {
        "to": "Bob Sender <bob@example.com>",
        "subject": "Re: Termin nächste Woche",
        "body_text": "Hallo Bob,\n\nGrüße aus Berlin.\n",
        "message_id": "<reply.abc123@assistant.example.com>",
        "thread_id": "t1",
        "in_reply_to": "<orig-1@example.com>",
        "references": ["<root@example.com>", "<orig-1@example.com>"],
    }
    return OutgoingEmail(**(values | overrides))


SENT = {"id": "s1", "threadId": "t1", "labelIds": ["SENT"]}


def _sent_bytes(service: FakeGmailService) -> bytes:
    [kwargs] = service.kwargs_of("messages.send")
    return base64.urlsafe_b64decode(kwargs["body"]["raw"])


def _sent_message(service: FakeGmailService) -> EmailMessage:
    message = email.message_from_bytes(_sent_bytes(service), policy=email.policy.default)
    assert isinstance(message, EmailMessage)
    return message


async def test_a_reply_is_sent_as_plain_utf8_text_with_threading_headers(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("messages.send", SENT)

    sent = await adapter.send(_outgoing())

    assert sent == SentMessage(message_id="s1", thread_id="t1")
    [kwargs] = service.kwargs_of("messages.send")
    assert kwargs["userId"] == "me"
    assert set(kwargs["body"]) == {"raw", "threadId"}
    assert kwargs["body"]["threadId"] == "t1"
    message = _sent_message(service)
    assert message["To"] == "Bob Sender <bob@example.com>"
    assert message["Subject"] == "Re: Termin nächste Woche"
    # Gmail replaces any Message-ID; the idempotency key travels in its own header.
    assert "Message-ID" not in message
    assert message["X-Assistant-Key"] == "reply.abc123@assistant.example.com"
    assert message["In-Reply-To"] == "<orig-1@example.com>"
    assert message["References"] == "<root@example.com> <orig-1@example.com>"
    assert message.get_content_type() == "text/plain"
    assert message.get_content_charset() == "utf-8"
    assert message.get_content().replace("\r\n", "\n") == "Hallo Bob,\n\nGrüße aus Berlin.\n"


async def test_from_date_and_auto_submitted_are_left_out_by_default(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("messages.send", SENT)

    await adapter.send(_outgoing())

    message = _sent_message(service)
    assert "From" not in message
    assert "Date" not in message
    assert "Auto-Submitted" not in message


async def test_the_message_uses_crlf_line_endings_and_short_lines(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("messages.send", SENT)

    await adapter.send(_outgoing(body_text="word " * 200))

    lines = _sent_bytes(service).split(b"\r\n")
    assert all(b"\n" not in line and b"\r" not in line for line in lines)
    assert max(len(line) for line in lines) <= 78


async def test_auto_replies_are_marked_and_extra_headers_are_added(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("messages.send", SENT)

    await adapter.send(_outgoing(auto_submitted=True, extra_headers={"X-Assistant-Token": "tok-1"}))

    message = _sent_message(service)
    assert message["Auto-Submitted"] == "auto-replied"
    assert message["X-Assistant-Token"] == "tok-1"


async def test_a_message_starting_a_new_thread_has_no_thread_headers(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("messages.send", {"id": "s2", "threadId": "s2"})

    sent = await adapter.send(_outgoing(thread_id=None, in_reply_to=None, references=[]))

    assert sent == SentMessage(message_id="s2", thread_id="s2")
    [kwargs] = service.kwargs_of("messages.send")
    assert set(kwargs["body"]) == {"raw"}
    message = _sent_message(service)
    assert "In-Reply-To" not in message
    assert "References" not in message


@pytest.mark.parametrize(
    "overrides",
    [
        {"subject": "Hi\r\nBcc: eve@example.net"},
        {"subject": "Hi\nBcc: eve@example.net"},
        {"subject": "Hi\rBcc: eve@example.net"},
        {"subject": "Hi\x00"},
        {"to": "bob@example.com\r\nBcc: eve@example.net"},
        {"message_id": "<a@example.com>\r\nBcc: eve@example.net"},
        {"in_reply_to": "<a@example.com>\nBcc: eve@example.net"},
        {"references": ["<a@example.com>", "<b@example.com>\rBcc: eve@example.net"]},
        {"extra_headers": {"X-Assistant-Token": "tok\r\nBcc: eve@example.net"}},
    ],
)
async def test_line_breaks_or_nul_in_a_header_are_refused_before_sending(
    overrides: dict[str, Any], service: FakeGmailService, adapter: GmailAdapter
) -> None:
    with pytest.raises(PermanentError):
        await adapter.send(_outgoing(**overrides))
    assert service.calls == []


@pytest.mark.parametrize(
    "to",
    [
        "",
        "   ",
        "bob@example.com, eve@example.net",
        "bob@example.com; eve@example.net",
        "bob@example.com eve@example.net",
        "Bob <bob@example.com> <eve@example.net>",
        "team: bob@example.com, eve@example.net;",
        "team: bob@example.com;",
        "not-an-address",
        "bob@",
        "@example.com",
        "bob@exämple.com",
        "bøb@example.com",
    ],
)
async def test_the_recipient_must_be_exactly_one_plain_address(
    to: str, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    with pytest.raises(PermanentError):
        await adapter.send(_outgoing(to=to))
    assert service.calls == []


@pytest.mark.parametrize(
    "to",
    [
        "bob@example.com",
        "Bob <bob@example.com>",
        '"Doe, Jane" <jane@example.com>',
        "Jörg <joerg@example.com>",
    ],
)
async def test_a_single_recipient_with_or_without_a_display_name_is_accepted(
    to: str, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("messages.send", SENT)

    await adapter.send(_outgoing(to=to))

    assert len(_sent_message(service)["To"].addresses) == 1


@pytest.mark.parametrize("name", ["X Token", "X:Token", "", "X-Tökén", "X-Token\n"])
async def test_extra_header_names_must_be_valid_field_names(
    name: str, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    with pytest.raises(PermanentError):
        await adapter.send(_outgoing(extra_headers={name: "value"}))
    assert service.calls == []


@pytest.mark.parametrize(
    "name",
    [
        "To",
        "cc",
        "BCC",
        "From",
        "Sender",
        "Subject",
        "Message-ID",
        "message-id",
        "In-Reply-To",
        "References",
        "Auto-Submitted",
        "Content-Type",
        "content-transfer-encoding",
        "MIME-Version",
        "Resent-To",
        "resent-bcc",
        "Resent-From",
    ],
)
async def test_extra_headers_cannot_set_reserved_headers(
    name: str, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    with pytest.raises(PermanentError):
        await adapter.send(_outgoing(extra_headers={name: "eve@example.net"}))
    assert service.calls == []


@pytest.mark.parametrize(
    "message_id",
    [
        "",
        "reply@assistant.example.com",
        "<reply.assistant.example.com>",
        "<reply@>",
        "<@assistant.example.com>",
        "<re ply@assistant.example.com>",
        '<"reply"@assistant.example.com>',
        "<a@example.com> <b@example.com>",
        "<a@b@example.com>",
        f"<{'k' * 900}@assistant.example.com>",  # the header line would pass 998 octets
    ],
)
async def test_the_idempotency_key_must_be_a_bracketed_dot_atom_id(
    message_id: str, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    with pytest.raises(PermanentError):
        await adapter.send(_outgoing(message_id=message_id))
    assert service.calls == []


async def test_a_body_that_cannot_be_encoded_is_a_permanent_error(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    with pytest.raises(PermanentError):
        await adapter.send(_outgoing(body_text="lone surrogate \udcff"))
    assert service.calls == []


@pytest.mark.parametrize(
    ("error", "expected"), [(http_error(400), PermanentError), (http_error(500), TransientError)]
)
async def test_send_failures_are_mapped(
    error: HttpError, expected: type[Exception], service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("messages.send", error)

    with pytest.raises(expected):
        await adapter.send(_outgoing())


# --------------------------------------------------------------------------- find_sent

KEY = "reply.abc123@assistant.example.com"
NOW = datetime(2026, 12, 21, 9, 30, tzinfo=UTC)
RECENT_MS = str(int((NOW - timedelta(hours=1)).timestamp() * 1000))
OLD_MS = str(int((NOW - timedelta(days=3, minutes=1)).timestamp() * 1000))


def _metadata(
    message_id: str,
    *,
    key: str | None = None,
    labels: tuple[str, ...] = ("SENT",),
    internal_date: str = RECENT_MS,
    thread_id: str = "t1",
    header_name: str = "X-Assistant-Key",
) -> dict[str, Any]:
    headers = [] if key is None else [{"name": header_name, "value": key}]
    return {
        "id": message_id,
        "threadId": thread_id,
        "labelIds": list(labels),
        "internalDate": internal_date,
        "payload": {"headers": headers},
    }


@pytest.fixture
def clocked(service: FakeGmailService, parser: RecordingParser) -> GmailAdapter:
    return GmailAdapter(service, parser=parser, clock=lambda: NOW)


async def test_find_sent_with_a_thread_reads_only_that_thread(
    service: FakeGmailService, clocked: GmailAdapter
) -> None:
    service.respond(
        "threads.get",
        {
            "id": "t1",
            "messages": [
                _metadata("in1", labels=("INBOX",)),
                _metadata("s1", key=KEY),
                _metadata("in2", labels=("INBOX", "UNREAD")),
            ],
        },
    )

    found = await clocked.find_sent(f"<{KEY}>", thread_id="t1")

    assert found == SentMessage(message_id="s1", thread_id="t1")
    assert service.calls == [
        Call(
            "threads.get",
            {
                "userId": "me",
                "id": "t1",
                "format": "metadata",
                "metadataHeaders": ["X-Assistant-Key"],
            },
        )
    ]


async def test_a_copied_key_on_mail_from_outside_never_matches(
    service: FakeGmailService, clocked: GmailAdapter
) -> None:
    # Someone quotes the header in a reply: it arrives in the thread, but not as SENT.
    service.respond(
        "threads.get", {"id": "t1", "messages": [_metadata("in1", key=KEY, labels=("INBOX",))]}
    )
    service.respond("messages.list", {"messages": [{"id": "in1", "threadId": "t1"}]})
    service.respond("messages.get", _metadata("in1", key=KEY, labels=("INBOX",)))

    assert await clocked.find_sent(KEY, thread_id="t1") is None


async def test_a_reply_gmail_put_in_a_new_thread_is_still_found(
    service: FakeGmailService, clocked: GmailAdapter
) -> None:
    # Gmail starts a new thread when the subject or the reply headers do not match; the
    # lookup then goes on to the recent sent mail instead of sending a second copy.
    service.respond("threads.get", {"id": "t1", "messages": [_metadata("in1", labels=("INBOX",))]})
    service.respond("messages.list", {"messages": [{"id": "s9", "threadId": "t9"}]})
    service.respond("messages.get", _metadata("s9", key=KEY, thread_id="t9"))

    found = await clocked.find_sent(KEY, thread_id="t1")

    assert found == SentMessage(message_id="s9", thread_id="t9")
    assert service.methods == ["threads.get", "messages.list", "messages.get"]


async def test_a_thread_that_no_longer_exists_falls_back_to_the_recent_sent_mail(
    service: FakeGmailService, clocked: GmailAdapter
) -> None:
    service.respond("threads.get", http_error(404))
    service.respond("messages.list", {})

    assert await clocked.find_sent(KEY, thread_id="gone") is None
    assert service.methods == ["threads.get", "messages.list"]


async def test_find_sent_without_a_thread_reads_the_newest_sent_mail_by_label(
    service: FakeGmailService, clocked: GmailAdapter
) -> None:
    service.respond(
        "messages.list",
        {
            "messages": [
                {"id": "s3", "threadId": "t3"},
                {"id": "s2", "threadId": "t2"},
                {"id": "s1", "threadId": "t1"},
            ]
        },
    )
    service.respond(
        "messages.get",
        _metadata("s3", key="other@assistant.example.com", thread_id="t3"),
        _metadata("s2", key=KEY, thread_id="t2", header_name="x-assistant-key"),
    )

    found = await clocked.find_sent(KEY)

    assert found == SentMessage(message_id="s2", thread_id="t2")
    # A label listing, not a search: it does not wait for the search index.
    assert service.kwargs_of("messages.list") == [
        {"userId": "me", "labelIds": ["SENT"], "maxResults": 50, "includeSpamTrash": True}
    ]
    assert service.kwargs_of("messages.get") == [
        {
            "userId": "me",
            "id": message_id,
            "format": "metadata",
            "metadataHeaders": ["X-Assistant-Key"],
        }
        for message_id in ("s3", "s2")
    ]


async def test_find_sent_stops_at_sent_mail_older_than_three_days(
    service: FakeGmailService, clocked: GmailAdapter
) -> None:
    service.respond(
        "messages.list",
        {
            "messages": [
                {"id": "s3", "threadId": "t"},
                {"id": "s2", "threadId": "t"},
                {"id": "s1", "threadId": "t"},
            ],
            "nextPageToken": "p2",
        },
    )
    service.respond("messages.get", _metadata("s3"), _metadata("s2", internal_date=OLD_MS))

    assert await clocked.find_sent(KEY) is None
    assert service.methods == ["messages.list", "messages.get", "messages.get"]


async def test_find_sent_reads_at_most_100_sent_messages_in_pages_of_50(
    service: FakeGmailService, clocked: GmailAdapter
) -> None:
    def page(first: int, token: str) -> dict[str, Any]:
        ids = [{"id": f"s{n}", "threadId": "t"} for n in range(first, first + 50)]
        return {"messages": ids, "nextPageToken": token}

    service.respond("messages.list", page(0, "p2"), page(50, "p3"))
    service.respond("messages.get", *[_metadata(f"s{n}") for n in range(100)])

    assert await clocked.find_sent(KEY) is None
    assert [kwargs.get("pageToken") for kwargs in service.kwargs_of("messages.list")] == [
        None,
        "p2",
    ]
    assert len(service.kwargs_of("messages.get")) == 100


async def test_sent_mail_deleted_while_it_is_read_is_skipped(
    service: FakeGmailService, clocked: GmailAdapter
) -> None:
    service.respond(
        "messages.list",
        {"messages": [{"id": "gone", "threadId": "t"}, {"id": "s1", "threadId": "t1"}]},
    )
    service.respond("messages.get", http_error(404), _metadata("s1", key=KEY))

    assert await clocked.find_sent(KEY) == SentMessage(message_id="s1", thread_id="t1")


async def test_find_sent_failures_are_mapped(
    service: FakeGmailService, clocked: GmailAdapter
) -> None:
    service.respond("messages.list", {"messages": [{"id": "s1", "threadId": "t1"}]})
    service.respond("messages.get", http_error(503))

    with pytest.raises(TransientError):
        await clocked.find_sent(KEY)


@pytest.mark.parametrize(
    "message_id",
    [
        "",
        "<>",
        "<a b@example.com>",
        "<a@example.com>\t",
        "<a@example.com>\n",
        '<"a"@example.com>',
        "<a'@example.com>",
        "<a@example.com> OR in:inbox",
    ],
)
async def test_find_sent_refuses_keys_that_send_would_refuse(
    message_id: str, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    with pytest.raises(PermanentError):
        await adapter.find_sent(message_id)
    with pytest.raises(PermanentError):
        await adapter.find_sent(message_id, thread_id="t1")
    assert service.calls == []
