"""Gmail adapter: GmailPort over the Gmail REST API (the googleapiclient discovery client).

Every request runs in a worker thread, one at a time (httplib2 is not thread-safe), and
API failures are mapped to TransientError, EndpointUnavailableError or PermanentError so
the caller can decide whether to retry. Label arguments are final label names; no prefix
is added here.
"""

from __future__ import annotations

import asyncio
import base64
import email
import email.policy
import http.client
import json
import logging
import re
import unicodedata
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from typing import Any, Final

from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.errors import HttpError
from httplib2.error import ServerNotFoundError  # type: ignore[import-untyped]

from assistant.domain.models import Email, NewMessages, OutgoingEmail, SentMessage
from assistant.google.transport import RequestNotRepeated
from assistant.ports import (
    EndpointUnavailableError,
    GmailPort,
    NotFoundError,
    PermanentError,
    TransientError,
)

# Gmail system labels: their names are their ids. Every other name is a user label.
SYSTEM_LABELS: Final = frozenset(
    {"INBOX", "SPAM", "STARRED", "UNREAD", "IMPORTANT", "TRASH", "SENT"}
)

_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
logger = logging.getLogger(__name__)

_MAX_PAGE_SIZE: Final = 500  # Gmail's limit for maxResults, also the full-sync cap
# What a full sync lists when the history cursor has expired: recent inbox mail, plus the
# manager's approval replies when the manager is the inbox itself (they carry only SENT).
FULL_SYNC_QUERY: Final = 'newer_than:2d (in:inbox OR (in:sent subject:"Assistant approval"))'
# Error reasons (error.errors[].reason or error.details[].reason) as the public Gmail API
# error guide names them; not verified against live Gmail. A rate limit passes within
# seconds or minutes; an exhausted daily quota fails every request until it resets.
_RATE_LIMIT_REASONS: Final = frozenset(
    {"rateLimitExceeded", "userRateLimitExceeded", "RATE_LIMIT_EXCEEDED"}
)
_QUOTA_REASONS: Final = frozenset({"dailyLimitExceeded", "quotaExceeded"})
_MAX_RETRY_AFTER_SECONDS: Final = 86400
_DELAY_SECONDS: Final = re.compile(r"[0-9]+")  # RFC 9110 delay-seconds
_OAUTH_ERROR_CODE: Final = re.compile(r"[a-z_]{1,40}")
_SIGN_IN_AGAIN: Final = (
    "The Google sign-in must be repeated: run `make auth` and update GOOGLE_REFRESH_TOKEN."
)
# OSError covers TimeoutError, ConnectionError and ssl.SSLError, and also the errors
# googleapiclient re-raises unchanged (ENETUNREACH, EHOSTUNREACH); http.client errors
# (IncompleteRead, BadStatusLine) also reach the caller when httplib2 gives up.
_NETWORK_ERRORS: Final = (
    OSError,
    http.client.HTTPException,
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


# --------------------------------------------------------------------------- outgoing mail

# Headers the adapter sets itself, that Gmail sets, that could add or redirect recipients
# or replies, or ask the recipient's client to send something back. Any Content-* header
# and any Resent-* header is refused as well.
_RESERVED_HEADERS: Final = frozenset(
    {
        "to",
        "cc",
        "bcc",
        "from",
        "sender",
        "reply-to",
        "subject",
        "date",
        "message-id",
        "in-reply-to",
        "references",
        "auto-submitted",
        "mime-version",
        "x-assistant-key",
        "disposition-notification-to",
        "return-receipt-to",
    }
)
_RESERVED_PREFIXES: Final = ("resent-", "content-")
_FIELD_NAME: Final = re.compile(r"[!-9;-~]+")  # RFC 5322 ftext: printable ASCII except ":"
# RFC 5322 dot-atom-text on both sides of the "@", without the atext characters a Gmail
# search gives a meaning to (' { } |). The stdlib truncates an id with other specials on
# output ("<a(b)@x>" goes out as "<a"), and find_sent could then never find the mail.
_ID_ATOM: Final = r"[A-Za-z0-9!#$%&*+/=?^_`~-]+"
_MESSAGE_ID: Final = re.compile(rf"<{_ID_ATOM}(?:\.{_ID_ATOM})*@{_ID_ATOM}(?:\.{_ID_ATOM})*>")


def _is_control(char: str) -> bool:
    """A control character (C0, DEL, C1) other than TAB, or a Unicode line or paragraph
    separator: line breaks for some parsers (str.splitlines among them), escapes for
    terminals, never part of an honest header."""
    return char != "\t" and unicodedata.category(char) in ("Cc", "Zl", "Zp")


def _check_header_value(name: str, value: str) -> None:
    """No line break, NUL or other control character in the value, also after RFC 2047
    encoded words are decoded: the stdlib decodes them when the header is set, and some
    Python versions write a decoded line break out unescaped, which adds a header such as
    Bcc."""
    try:
        decoded = str(email.policy.SMTP.header_factory(name, value))
    except Exception as exc:  # the stdlib parser raises IndexError on some malformed input
        raise PermanentError(f"refusing to send: the {name} header cannot be parsed") from exc
    if any(_is_control(char) for text in (value, decoded) for char in text):
        raise PermanentError(
            f"refusing to send: the {name} header contains a line break or control character"
        )


def recipient_address(to: str) -> str:
    """The one address ``to`` names, lower-cased; PermanentError unless it is exactly one."""
    return str(_recipient(to).addr_spec).lower()


def _recipient(to: str) -> Address:
    _check_header_value("To", to)
    try:
        header = email.policy.SMTP.header_factory("To", to)
    except Exception as exc:  # the stdlib parser raises IndexError on some malformed input
        raise PermanentError("refusing to send: the recipient is not a valid address") from exc
    addresses = header.addresses
    if header.defects or len(addresses) != 1 or any(group.display_name for group in header.groups):
        raise PermanentError("refusing to send: the recipient must be exactly one address")
    address: Address = addresses[0]
    if not (address.username and address.domain and address.addr_spec.isascii()):
        raise PermanentError("refusing to send: the recipient must be a plain ASCII address")
    if address.domain.startswith("[") or "." not in address.domain.strip("."):
        # A domain literal ([192.0.2.1]) or a dotless host (localhost) is never a mailbox
        # this assistant should write to.
        raise PermanentError("refusing to send: the recipient's domain must be a domain name")
    return address


def _check_message_id(message_id: str) -> None:
    # find_sent searches for this id later, so it must be one plain bracketed id.
    if not _MESSAGE_ID.fullmatch(message_id):
        raise PermanentError("refusing to send: Message-ID must look like <id@domain>")


def _check_extra_header(name: str, value: str) -> None:
    if not _FIELD_NAME.fullmatch(name):
        raise PermanentError(f"refusing to send: {name!r} is not a valid header name")
    lowered = name.lower()
    if lowered in _RESERVED_HEADERS or lowered.startswith(_RESERVED_PREFIXES):
        raise PermanentError(f"refusing to send: the {name} header cannot be set as an extra")
    _check_header_value(name, value)


def compose_message(mail: OutgoingEmail) -> bytes:
    """The RFC 5322 bytes Gmail sends for ``mail``: a UTF-8 plain-text message.

    From and Date are left to Gmail. Raises PermanentError, before anything is built, for
    a header that could inject lines or add recipients, and for text that cannot be encoded.
    """
    recipient = _recipient(mail.to)
    _check_header_value("Subject", mail.subject)
    _check_header_value("Message-ID", mail.message_id)
    _check_message_id(mail.message_id)
    if mail.in_reply_to:
        _check_header_value("In-Reply-To", mail.in_reply_to)
    for reference in mail.references:
        _check_header_value("References", reference)
    for name, value in mail.extra_headers.items():
        _check_extra_header(name, value)

    try:
        message = EmailMessage(policy=email.policy.SMTP)
        # The parsed address, not the given text: the stdlib writes the text out with
        # encoded words decoded, which can turn a display name into a second address.
        message["To"] = Address(recipient.display_name, recipient.username, recipient.domain)
        message["Subject"] = mail.subject
        message["Message-ID"] = mail.message_id
        if mail.in_reply_to:
            message["In-Reply-To"] = mail.in_reply_to
        if mail.references:
            message["References"] = " ".join(mail.references)
        if mail.auto_submitted:
            message["Auto-Submitted"] = "auto-replied"
        for name, value in mail.extra_headers.items():
            message[name] = value
        message.set_content(mail.body_text, charset="utf-8")
        raw = message.as_bytes()
    except ValueError as exc:  # e.g. a lone surrogate that UTF-8 cannot encode
        raise PermanentError(f"refusing to send: the message cannot be encoded: {exc}") from exc
    _verify_composed(raw, list(message.keys()), recipient, mail.message_id)
    return raw


def _verify_composed(raw: bytes, names: list[str], recipient: Address, message_id: str) -> None:
    """Read the bytes back as a receiving server would: exactly the headers that were set,
    the one recipient and the given Message-ID. A last check on the stdlib serializer."""
    sent = email.message_from_bytes(raw, policy=email.policy.SMTP)
    to = sent["To"]
    if (
        sorted(name.lower() for name in sent) != sorted(name.lower() for name in names)
        or to is None
        or [address.addr_spec.lower() for address in to.addresses] != [recipient.addr_spec.lower()]
        or str(sent["Message-ID"]).strip() != message_id
    ):
        raise PermanentError("refusing to send: the composed message differs from the request")


def bare_message_id(rfc822_message_id: str) -> str:
    """The Message-ID without angle brackets, as Gmail's ``rfc822msgid:`` search takes it.

    PermanentError for an id ``send`` would refuse (whitespace, quotes, brackets, braces,
    control characters...): such an id was never sent, and would change the search.
    """
    bare = rfc822_message_id.removeprefix("<").removesuffix(">")
    if not _MESSAGE_ID.fullmatch(f"<{bare}>"):
        raise PermanentError(f"cannot search for Message-ID {rfc822_message_id!r}")
    return bare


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


def retry_after_seconds(value: str | None, now: datetime) -> float | None:
    """A ``Retry-After`` header as seconds from ``now``, capped at a day; None when absent or
    unreadable. The header is either delay-seconds or an HTTP date (RFC 9110)."""
    if value is None:
        return None
    value = value.strip()
    if _DELAY_SECONDS.fullmatch(value):
        return float(min(int(value), _MAX_RETRY_AFTER_SECONDS))
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:  # "-0000": UTC without a claim about the local zone
        when = when.replace(tzinfo=UTC)
    seconds = (when - now).total_seconds()
    return min(max(seconds, 0.0), float(_MAX_RETRY_AFTER_SECONDS))


def _retry_after_header(exc: Any) -> str | None:
    response = getattr(exc, "resp", None)
    if not isinstance(response, Mapping):
        return None
    value = response.get("retry-after")  # httplib2 lower-cases header names
    return value if isinstance(value, str) else None


def _map_http_error(exc: Any, operation: str) -> PermanentError | TransientError:
    status = int(exc.status_code)
    message = f"Gmail {operation} failed with HTTP {status}: {exc.reason}"
    if status == 401:
        # google-auth's AuthorizedHttp refreshes the token on a 401 and repeats the request
        # (twice); a 401 that still reaches here means Google no longer accepts the sign-in.
        return EndpointUnavailableError(
            f"Gmail {operation}: Google rejected the access token even after refreshing it "
            f"(HTTP 401). {_SIGN_IN_AGAIN}"
        )
    reasons = _error_reasons(exc.content)
    retry_after = retry_after_seconds(_retry_after_header(exc), datetime.now(UTC))
    if status in (403, 429) and reasons & _QUOTA_REASONS:
        return EndpointUnavailableError(
            f"{message} (daily quota exhausted)", retry_after_seconds=retry_after
        )
    rate_limited = status == 403 and bool(reasons & _RATE_LIMIT_REASONS)
    if status in (408, 429) or status >= 500 or rate_limited:
        return TransientError(message, retry_after_seconds=retry_after)
    return _ClientError(message, status)


def _oauth_error_code(exc: RefreshError) -> str:
    """The OAuth error code of a refused refresh (``invalid_grant``...), and nothing else of
    the response: no description, no token."""
    data = exc.args[1] if len(exc.args) > 1 else None
    code = data.get("error") if isinstance(data, dict) else None
    if not isinstance(code, str) and exc.args and isinstance(exc.args[0], str):
        code = exc.args[0].partition(":")[0].strip()
    if isinstance(code, str) and _OAUTH_ERROR_CODE.fullmatch(code):
        return code
    return "unknown"


def _map_error(exc: Exception, operation: str) -> PermanentError | TransientError | None:
    """The port error for a failed API call, or None when ``exc`` is not an API failure."""
    if isinstance(exc, HttpError):
        return _map_http_error(exc, operation)
    if isinstance(exc, RefreshError):
        if exc.retryable:
            return TransientError(f"Gmail {operation}: refreshing the access token failed: {exc}")
        # invalid_grant: the refresh token was revoked or has expired; invalid_client: the
        # OAuth client is gone. Every request fails until a person signs in again.
        return EndpointUnavailableError(
            f"Gmail {operation}: Google refused the stored sign-in "
            f"(OAuth error {_oauth_error_code(exc)}). {_SIGN_IN_AGAIN}"
        )
    if isinstance(exc, _NETWORK_ERRORS):
        return TransientError(f"Gmail {operation}: network error: {exc!r}")
    if isinstance(exc, RequestNotRepeated):
        return TransientError(f"Gmail {operation}: outcome unknown: {exc}")
    return None


def _gone(message_id: str) -> NotFoundError:
    return NotFoundError(f"Gmail message {message_id} does not exist (any more)")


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
        full_sync_query: str = FULL_SYNC_QUERY,
        full_sync_max: int = _MAX_PAGE_SIZE,
    ) -> None:
        if not 1 <= full_sync_max <= _MAX_PAGE_SIZE:
            raise ValueError(f"full_sync_max must be 1 to {_MAX_PAGE_SIZE}, got {full_sync_max}")
        self._service = service
        self._parser = parser
        self._user_id = user_id
        self._full_sync_query = full_sync_query
        self._full_sync_max = full_sync_max
        # One request at a time, in call order: held from before a request starts until its
        # worker thread has finished, also when the caller was cancelled meanwhile.
        self._lock = asyncio.Lock()
        self._label_cache: dict[str, str] | None = None  # case-folded name -> label id

    # ----------------------------------------------------------------------- plumbing

    def _users(self) -> Any:
        return self._service.users()

    async def _execute(self, request: Any, operation: str) -> dict[str, Any]:
        """Run one prepared request in a worker thread and map its failure to a port error.

        A caller cancelled (an activity timeout) while its request runs gets CancelledError
        at once, but the lock is released only when the thread is done. So requests never
        overlap on the connection and run in call order, and a call cancelled while still
        waiting for the lock never sends its request: a retry's find_sent cannot be
        overtaken by an earlier send that was already given up on.
        """
        await self._lock.acquire()
        thread = asyncio.ensure_future(asyncio.to_thread(request.execute))
        thread.add_done_callback(self._release)
        try:
            response: dict[str, Any] = await asyncio.shield(thread)
        except Exception as exc:
            mapped = _map_error(exc, operation)
            if mapped is None:
                raise
            raise mapped from exc
        return response

    def _release(self, thread: asyncio.Future[Any]) -> None:
        self._lock.release()
        if not thread.cancelled():
            thread.exception()  # a cancelled caller's failure is not reported as unhandled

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
        cursor: int | None = None
        params: dict[str, Any] = {
            "userId": self._user_id,
            "startHistoryId": str(start),
            "historyTypes": ["messageAdded"],
        }
        while True:
            page = await self._execute(self._users().history().list(**params), "history.list")
            if cursor is None:
                # The first page's id: later pages report the mailbox's id at their own
                # time, and if the page tokens only list what existed at the first page,
                # a later id would skip the records in between for good. This one at worst
                # lists them again (the store de-duplicates). Never below ``start``.
                cursor = max(start, int(page.get("historyId", start)))
            for record in page.get("history", []):  # chronological, oldest first
                for added in record.get("messagesAdded", []):
                    message = added["message"]
                    if "DRAFT" not in message.get("labelIds", []):
                        message_ids.append(message["id"])
            page_token = page.get("nextPageToken")
            if not page_token:
                return NewMessages(message_ids=_unique(message_ids), cursor=str(cursor))
            params["pageToken"] = page_token

    async def _full_sync(self) -> NewMessages:
        # Read the cursor first: a message arriving during the listing is then seen twice
        # (the store de-duplicates) rather than missed.
        profile = await self._profile()
        cap = self._full_sync_max
        message_ids: list[str] = []
        params: dict[str, Any] = {
            "userId": self._user_id,
            "q": self._full_sync_query,
            "maxResults": cap,
        }
        while True:
            listing = await self._execute(self._users().messages().list(**params), "messages.list")
            message_ids.extend(message["id"] for message in listing.get("messages", []))
            page_token = listing.get("nextPageToken")
            if len(message_ids) >= cap and (page_token or len(message_ids) > cap):
                # messages.list is newest first, so what is cut off is the oldest mail.
                logger.warning(
                    "Gmail full sync stopped at its cap of %d messages; older messages "
                    "matching %r were not listed",
                    cap,
                    self._full_sync_query,
                )
                message_ids = message_ids[:cap]
                break
            if not page_token:
                break
            params |= {"pageToken": page_token, "maxResults": cap - len(message_ids)}
        # messages.list order is undocumented but newest first in practice; reverse it so
        # the result is oldest first like the history listing.
        return NewMessages(
            message_ids=_unique(list(reversed(message_ids))), cursor=str(profile["historyId"])
        )

    async def get_message(self, message_id: str) -> Email:
        try:
            message = await self._execute(
                self._users().messages().get(userId=self._user_id, id=message_id, format="raw"),
                "messages.get",
            )
        except _ClientError as exc:
            if exc.status == 404:
                raise _gone(message_id) from exc
            raise
        return self._parser(
            _decode_raw(message["raw"]),
            message_id=message_id,
            thread_id=message["threadId"],
            label_ids=list(message.get("labelIds", [])),
            internal_date=_EPOCH + timedelta(milliseconds=int(message["internalDate"])),
        )

    # ----------------------------------------------------------------------- sending

    async def send(self, mail: OutgoingEmail) -> SentMessage:
        body = {"raw": base64.urlsafe_b64encode(compose_message(mail)).decode("ascii")}
        if mail.thread_id:
            body["threadId"] = mail.thread_id
        sent = await self._execute(
            self._users().messages().send(userId=self._user_id, body=body), "messages.send"
        )
        return SentMessage(message_id=str(sent["id"]), thread_id=str(sent["threadId"]))

    async def find_sent(self, rfc822_message_id: str) -> SentMessage | None:
        # Spam and trash included: a sent mail that was trashed must not be sent again.
        listing = await self._execute(
            self._users()
            .messages()
            .list(
                userId=self._user_id,
                q=f"rfc822msgid:{bare_message_id(rfc822_message_id)}",
                maxResults=1,
                includeSpamTrash=True,
            ),
            "messages.list",
        )
        matches = listing.get("messages", [])
        if not matches:
            return None
        return SentMessage(message_id=str(matches[0]["id"]), thread_id=str(matches[0]["threadId"]))

    # ----------------------------------------------------------------------- labels

    async def modify_labels(self, message_id: str, add: list[str], remove: list[str]) -> None:
        if not add and not remove:
            return
        uses_user_labels = any(name not in SYSTEM_LABELS for name in (*add, *remove))
        attempts = 2 if uses_user_labels else 1
        for attempt in range(1, attempts + 1):
            body = await self._label_change(add, remove)
            if body is None:
                return
            try:
                await self._execute(
                    self._users().messages().modify(userId=self._user_id, id=message_id, body=body),
                    "messages.modify",
                )
                return
            except _ClientError as exc:
                if exc.status in (400, 404) and attempt < attempts:
                    # A cached label id may be stale: the label was deleted or renamed in
                    # Gmail while the worker ran. Look the names up again, once.
                    self._label_cache = None
                    continue
                if exc.status == 404:
                    raise _gone(message_id) from exc
                raise

    async def _label_change(self, add: list[str], remove: list[str]) -> dict[str, list[str]] | None:
        """The messages.modify body for these label names, or None when nothing changes."""
        add_ids = [await self._label_id_creating(name) for name in add]
        remove_ids: list[str] = []
        for name in remove:
            # Never create a label just to remove it: an unknown label is on no message.
            label_id = await self._existing_label_id(name)
            if label_id is not None:
                remove_ids.append(label_id)
        if not add_ids and not remove_ids:
            return None
        return {"addLabelIds": _unique(add_ids), "removeLabelIds": _unique(remove_ids)}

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
