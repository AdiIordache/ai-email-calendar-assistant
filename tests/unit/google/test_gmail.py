"""GmailAdapter against a hand-written fake of the googleapiclient Gmail resource.

The fake records every call and checks it against the Gmail discovery document bundled
with googleapiclient (method names, parameter names, required parameters, enum values),
so a typo in a parameter name fails here instead of at the first live run.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import ssl
import threading
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httplib2
import pytest
from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpMock
from httplib2.error import ServerNotFoundError

from assistant.domain.models import Email, NewMessages
from assistant.google.gmail import GmailAdapter
from assistant.ports import PermanentError, TransientError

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
    _CHILDREN = frozenset({"messages", "history", "labels"})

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


async def test_the_new_cursor_is_the_largest_history_id_seen(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond(
        "history.list",
        {"history": [], "nextPageToken": "page-2", "historyId": "170"},
        {"historyId": "160"},
    )

    result = await adapter.list_new_messages("100")

    assert result == NewMessages(message_ids=[], cursor="170")


async def test_the_cursor_never_moves_backwards(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("history.list", {"historyId": "150"})

    result = await adapter.list_new_messages("200")

    assert result == NewMessages(message_ids=[], cursor="200")


async def test_an_expired_cursor_falls_back_to_a_full_sync_oldest_first(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("history.list", http_error(404))
    service.respond("getProfile", PROFILE)
    service.respond(
        "messages.list",
        {
            "messages": [{"id": "newest", "threadId": "t1"}, {"id": "oldest", "threadId": "t2"}],
            "resultSizeEstimate": 2,
        },
    )

    result = await adapter.list_new_messages("100")

    assert result == NewMessages(message_ids=["oldest", "newest"], cursor="900")
    # The profile is read before the listing, so a message arriving in between is seen
    # twice rather than missed.
    assert service.methods == ["history.list", "getProfile", "messages.list"]
    assert service.kwargs_of("messages.list") == [
        {"userId": "me", "q": "in:inbox newer_than:2d", "maxResults": 50}
    ]


async def test_a_cursor_expiring_on_a_later_page_also_falls_back_to_a_full_sync(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond(
        "history.list",
        {"history": [{"id": "101", "messagesAdded": [_added("m1")]}], "nextPageToken": "p2"},
        http_error(404),
    )
    service.respond("getProfile", PROFILE)
    service.respond("messages.list", {"resultSizeEstimate": 0})

    result = await adapter.list_new_messages("100")

    assert result == NewMessages(message_ids=[], cursor="900")


async def test_full_sync_uses_the_configured_account_query_and_limit(
    service: FakeGmailService, parser: RecordingParser
) -> None:
    adapter = GmailAdapter(
        service,
        parser=parser,
        user_id="assistant@example.com",
        full_sync_query="label:inbox newer_than:1d",
        full_sync_max=10,
    )
    service.respond("history.list", http_error(404))
    service.respond("getProfile", PROFILE)
    service.respond("messages.list", {"messages": [{"id": "m1", "threadId": "t1"}]})

    await adapter.list_new_messages("100")

    assert service.kwargs_of("history.list")[0]["userId"] == "assistant@example.com"
    assert service.kwargs_of("getProfile") == [{"userId": "assistant@example.com"}]
    assert service.kwargs_of("messages.list") == [
        {"userId": "assistant@example.com", "q": "label:inbox newer_than:1d", "maxResults": 10}
    ]


@pytest.mark.parametrize("full_sync_max", [0, 501])
def test_full_sync_limit_must_fit_one_page(
    full_sync_max: int, service: FakeGmailService, parser: RecordingParser
) -> None:
    with pytest.raises(ValueError, match="full_sync_max"):
        GmailAdapter(service, parser=parser, full_sync_max=full_sync_max)


@pytest.mark.parametrize(
    ("error", "expected"), [(http_error(400), PermanentError), (http_error(503), TransientError)]
)
async def test_other_history_errors_do_not_trigger_a_full_sync(
    error: HttpError,
    expected: type[Exception],
    service: FakeGmailService,
    adapter: GmailAdapter,
) -> None:
    service.respond("history.list", error)

    with pytest.raises(expected):
        await adapter.list_new_messages("100")
    assert service.methods == ["history.list"]


# --------------------------------------------------------------------------- error mapping


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (http_error(400), PermanentError),
        (http_error(401), PermanentError),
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
        (RefreshError("invalid_grant: Token has been expired or revoked."), PermanentError),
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

    with pytest.raises(PermanentError, match="make auth"):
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
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.create_task(adapter.get_profile_address())
    await _let_other_tasks_run()
    assert len(service.execute_threads) == 1  # the abandoned request is still running
    gate.release.set()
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


async def test_a_missing_message_is_a_permanent_error(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    service.respond("messages.get", http_error(404))

    with pytest.raises(PermanentError):
        await adapter.get_message("gone")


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
