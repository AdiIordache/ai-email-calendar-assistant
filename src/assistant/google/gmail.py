"""Gmail adapter: GmailPort over the Gmail REST API (the googleapiclient discovery client).

Every request runs in a worker thread, one at a time (httplib2 is not thread-safe), and
API failures are mapped to TransientError or PermanentError so the caller can decide
whether to retry. Label arguments are final label names; no prefix is added here.
"""

from __future__ import annotations

import asyncio
import base64
import json
import ssl
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.errors import HttpError
from httplib2.error import ServerNotFoundError  # type: ignore[import-untyped]

from assistant.domain.models import Email, NewMessages
from assistant.ports import GmailPort, PermanentError, TransientError

# Gmail system labels: their names are their ids. Every other name is a user label.
SYSTEM_LABELS: Final = frozenset(
    {"INBOX", "SPAM", "STARRED", "UNREAD", "IMPORTANT", "TRASH", "SENT"}
)

_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
_MAX_PAGE_SIZE: Final = 500  # Gmail's limit for maxResults
_RATE_LIMIT_REASONS: Final = frozenset(
    {"rateLimitExceeded", "userRateLimitExceeded", "RATE_LIMIT_EXCEEDED"}
)
_NETWORK_ERRORS: Final = (
    TimeoutError,
    ConnectionError,
    ssl.SSLError,
    ServerNotFoundError,
    TransportError,
)


def parse_history_cursor(cursor: str) -> int:
    """A Gmail historyId cursor as an int; PermanentError for anything but ASCII digits."""
    if not (cursor.isascii() and cursor.isdigit()):
        raise PermanentError(f"invalid Gmail history cursor {cursor!r}: expected digits")
    return int(cursor)


def _decode_raw(raw: str) -> bytes:
    """Decode Gmail's base64url ``raw`` field, which may come without padding."""
    try:
        return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    except ValueError as exc:  # binascii.Error, or non-ASCII input
        raise PermanentError(f"Gmail returned an undecodable raw message: {exc}") from exc


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


# --------------------------------------------------------------------------- errors


class _ClientError(PermanentError):
    """A response that retrying cannot fix. Keeps the status for the callers that expect one
    (404 on an expired history cursor, 409 on creating a label that exists)."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


def _error_reasons(content: bytes) -> set[str]:
    """The ``reason`` values in a Google JSON error body (old ``errors`` and new ``details``)."""
    try:
        body: Any = json.loads(content)
    except ValueError:
        return set()
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return set()
    reasons: set[str] = set()
    for key in ("errors", "details"):
        entries = error.get(key)
        if isinstance(entries, list):
            reasons.update(
                entry["reason"]
                for entry in entries
                if isinstance(entry, dict) and isinstance(entry.get("reason"), str)
            )
    return reasons


def _map_http_error(exc: Any, operation: str) -> PermanentError | TransientError:
    status = int(exc.status_code)
    message = f"Gmail {operation} failed with HTTP {status}: {exc.reason}"
    rate_limited = status == 403 and bool(_error_reasons(exc.content) & _RATE_LIMIT_REASONS)
    if status in (408, 429) or status >= 500 or rate_limited:
        return TransientError(message)
    return _ClientError(message, status)


def _map_error(exc: Exception, operation: str) -> PermanentError | TransientError | None:
    """The port error for a failed API call, or None when ``exc`` is not an API failure."""
    if isinstance(exc, HttpError):
        return _map_http_error(exc, operation)
    if isinstance(exc, RefreshError):
        if exc.retryable:
            return TransientError(f"Gmail {operation}: refreshing the access token failed: {exc}")
        return PermanentError(
            f"Gmail {operation}: Google refused the refresh token ({exc}). "
            "Run `make auth` again and update GOOGLE_REFRESH_TOKEN."
        )
    if isinstance(exc, _NETWORK_ERRORS):
        return TransientError(f"Gmail {operation}: network error: {exc!r}")
    return None


# --------------------------------------------------------------------------- adapter


class GmailAdapter(GmailPort):
    """GmailPort over a googleapiclient Gmail resource (``build("gmail", "v1", ...)``).

    ``parser`` turns raw RFC 822 bytes into an Email and is called as
    ``parser(raw, message_id=..., thread_id=..., label_ids=..., internal_date=...)``.
    """

    def __init__(
        self,
        service: Any,
        *,
        parser: Callable[..., Email],
        user_id: str = "me",
        full_sync_query: str = "in:inbox newer_than:2d",
        full_sync_max: int = 50,
    ) -> None:
        if not 1 <= full_sync_max <= _MAX_PAGE_SIZE:
            raise ValueError(f"full_sync_max must be 1 to {_MAX_PAGE_SIZE}, got {full_sync_max}")
        self._service = service
        self._parser = parser
        self._user_id = user_id
        self._full_sync_query = full_sync_query
        self._full_sync_max = full_sync_max
        # One request at a time. The asyncio lock queues callers without tying up threads;
        # the thread lock also covers a request whose caller was cancelled while its thread
        # was still running.
        self._lock = asyncio.Lock()
        self._thread_lock = threading.Lock()
        self._label_cache: dict[str, str] | None = None  # case-folded name -> label id

    # ----------------------------------------------------------------------- plumbing

    def _users(self) -> Any:
        return self._service.users()

    def _execute_blocking(self, request: Any) -> Any:
        with self._thread_lock:
            return request.execute()

    async def _execute(self, request: Any, operation: str) -> dict[str, Any]:
        """Run one prepared request in a worker thread and map its failure to a port error."""
        async with self._lock:
            try:
                response: dict[str, Any] = await asyncio.to_thread(self._execute_blocking, request)
            except Exception as exc:
                mapped = _map_error(exc, operation)
                if mapped is None:
                    raise
                raise mapped from exc
        return response

    async def _profile(self) -> dict[str, Any]:
        return await self._execute(self._users().getProfile(userId=self._user_id), "getProfile")

    # ----------------------------------------------------------------------- reading

    async def get_profile_address(self) -> str:
        profile = await self._profile()
        return str(profile["emailAddress"]).lower()

    async def list_new_messages(self, cursor: str | None) -> NewMessages:
        if cursor is None:
            profile = await self._profile()
            return NewMessages(message_ids=[], cursor=str(profile["historyId"]))
        start = parse_history_cursor(cursor)
        try:
            return await self._history_since(start)
        except _ClientError as exc:
            if exc.status != 404:
                raise
            # Gmail no longer has the history behind this cursor (it keeps about a week).
            return await self._full_sync()

    async def _history_since(self, start: int) -> NewMessages:
        """Messages added after ``start``, drafts excluded; not filtered by INBOX on purpose:
        a manager who is the inbox itself replies with mail that only has the SENT label."""
        message_ids: list[str] = []
        newest = start
        params: dict[str, Any] = {
            "userId": self._user_id,
            "startHistoryId": str(start),
            "historyTypes": ["messageAdded"],
        }
        while True:
            page = await self._execute(self._users().history().list(**params), "history.list")
            if "historyId" in page:
                newest = max(newest, int(page["historyId"]))
            for record in page.get("history", []):  # chronological, oldest first
                for added in record.get("messagesAdded", []):
                    message = added["message"]
                    if "DRAFT" not in message.get("labelIds", []):
                        message_ids.append(message["id"])
            page_token = page.get("nextPageToken")
            if not page_token:
                return NewMessages(message_ids=_unique(message_ids), cursor=str(newest))
            params["pageToken"] = page_token

    async def _full_sync(self) -> NewMessages:
        # Read the cursor first: a message arriving during the listing is then seen twice
        # (the store de-duplicates) rather than missed.
        profile = await self._profile()
        listing = await self._execute(
            self._users()
            .messages()
            .list(userId=self._user_id, q=self._full_sync_query, maxResults=self._full_sync_max),
            "messages.list",
        )
        # messages.list order is undocumented but newest first in practice; reverse it so
        # the result is oldest first like the history listing.
        message_ids = [message["id"] for message in reversed(listing.get("messages", []))]
        return NewMessages(message_ids=message_ids, cursor=str(profile["historyId"]))

    async def get_message(self, message_id: str) -> Email:
        message = await self._execute(
            self._users().messages().get(userId=self._user_id, id=message_id, format="raw"),
            "messages.get",
        )
        return self._parser(
            _decode_raw(message["raw"]),
            message_id=message_id,
            thread_id=message["threadId"],
            label_ids=list(message.get("labelIds", [])),
            internal_date=_EPOCH + timedelta(milliseconds=int(message["internalDate"])),
        )

    # ----------------------------------------------------------------------- labels

    async def modify_labels(self, message_id: str, add: list[str], remove: list[str]) -> None:
        if not add and not remove:
            return
        add_ids = [await self._label_id_creating(name) for name in add]
        remove_ids: list[str] = []
        for name in remove:
            # Never create a label just to remove it: an unknown label is on no message.
            label_id = await self._existing_label_id(name)
            if label_id is not None:
                remove_ids.append(label_id)
        if not add_ids and not remove_ids:
            return
        body = {"addLabelIds": _unique(add_ids), "removeLabelIds": _unique(remove_ids)}
        await self._execute(
            self._users().messages().modify(userId=self._user_id, id=message_id, body=body),
            "messages.modify",
        )

    async def _labels(self, *, reload: bool = False) -> dict[str, str]:
        """Label ids by case-folded name, from one cached labels.list."""
        if self._label_cache is None or reload:
            listing = await self._execute(
                self._users().labels().list(userId=self._user_id), "labels.list"
            )
            self._label_cache = {
                str(label["name"]).casefold(): str(label["id"])
                for label in listing.get("labels", [])
            }
        return self._label_cache

    async def _existing_label_id(self, name: str) -> str | None:
        if name in SYSTEM_LABELS:
            return name
        return (await self._labels()).get(name.casefold())

    async def _label_id_creating(self, name: str) -> str:
        """The id of label ``name``, creating it (parents first, for nested names) if needed."""
        existing = await self._existing_label_id(name)
        if existing is not None:
            return existing
        parent, _, _ = name.rpartition("/")
        if parent:
            await self._label_id_creating(parent)
        return await self._create_label(name)

    async def _create_label(self, name: str) -> str:
        body = {"name": name, "labelListVisibility": "labelShow", "messageListVisibility": "show"}
        try:
            created = await self._execute(
                self._users().labels().create(userId=self._user_id, body=body), "labels.create"
            )
        except _ClientError as exc:
            if exc.status != 409:
                raise
            # Created by someone else since the listing was cached: look again.
            label_id = (await self._labels(reload=True)).get(name.casefold())
            if label_id is None:
                raise PermanentError(
                    f"Gmail label {name!r} conflicts with an existing label"
                ) from exc
            return label_id
        label_id = str(created["id"])
        (await self._labels())[name.casefold()] = label_id
        return label_id
