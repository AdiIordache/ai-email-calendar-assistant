"""QA: adversarial tests for the Google Calendar adapter, against a stand-in API resource."""

from __future__ import annotations

import asyncio
import errno
import gc
import http.client
import json
import logging
import threading
import traceback
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Any
from zoneinfo import ZoneInfo

import httplib2  # type: ignore[import-untyped]
import pytest
from google.auth import exceptions as auth_exceptions
from googleapiclient.errors import HttpError

from assistant.domain.models import CalendarEvent
from assistant.google.calendar import CalendarAdapter
from assistant.ports import EndpointUnavailableError, PermanentError, TransientError

BERLIN = ZoneInfo("Europe/Berlin")
WINDOW = (datetime(2026, 3, 3, 0, 0, tzinfo=BERLIN), datetime(2026, 3, 10, 0, 0, tzinfo=BERLIN))
EVENT_ID = "qa0123456789"
SECRET_TITLE = "Acquisition of Example GmbH"
SECRET_GUEST = "ceo@example.com"


class Request:
    def __init__(self, outcome: Any, gate: threading.Event | None) -> None:
        self._outcome = outcome
        self._gate = gate

    def execute(self) -> Any:
        if self._gate is not None:
            assert self._gate.wait(timeout=10)
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome


class Service:
    """Records calls to events().list/insert/get and answers from queues."""

    def __init__(
        self,
        lists: list[Any] | None = None,
        inserts: list[Any] | None = None,
        gate: threading.Event | None = None,
        gets: list[Any] | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.lists = list(lists or [])
        self.inserts = list(inserts or [])
        self.gets = list(gets or [])
        self.gate = gate
        self.started = threading.Event()

    def events(self) -> Service:
        return self

    def list(self, **kwargs: Any) -> Request:
        self.calls.append(("list", dict(kwargs)))
        self.started.set()
        return Request(self.lists.pop(0), self.gate)

    def insert(self, **kwargs: Any) -> Request:
        self.calls.append(("insert", dict(kwargs)))
        self.started.set()
        return Request(self.inserts.pop(0), self.gate)

    def get(self, **kwargs: Any) -> Request:
        self.calls.append(("get", dict(kwargs)))
        self.started.set()
        return Request(self.gets.pop(0), self.gate)


CALENDAR_URI = "https://www.googleapis.com/calendar/v3/calendars/boss%40example.com/events"


def http_error(
    status: int, body: dict[str, Any] | bytes | None = None, headers: dict[str, str] | None = None
) -> HttpError:
    if isinstance(body, bytes):
        content = body
    else:
        content = json.dumps(body).encode() if body is not None else b""
    response = httplib2.Response({"status": status, **(headers or {})})
    return HttpError(response, content, uri=CALENDAR_URI)


def reasons(status: int, errors: list[str], details: list[str] | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {
        "code": status,
        "message": f"Invalid attendee {SECRET_GUEST} in {SECRET_TITLE}",
        "errors": [{"reason": r, "message": SECRET_TITLE} for r in errors],
    }
    if details is not None:
        error["details"] = [{"reason": r} for r in details]
    return {"error": error}


def event(**changes: Any) -> CalendarEvent:
    values: dict[str, Any] = {
        "event_id": EVENT_ID,
        "summary": SECRET_TITLE,
        "start": datetime(2026, 3, 3, 10, 0, tzinfo=BERLIN),
        "end": datetime(2026, 3, 3, 10, 30, tzinfo=BERLIN),
        "timezone": "Europe/Berlin",
        "attendees": [SECRET_GUEST],
    }
    return CalendarEvent(**(values | changes))


def item(event_id: str, start: dict[str, str], end: dict[str, str], **extra: Any) -> dict[str, Any]:
    return {
        "id": event_id,
        "status": "confirmed",
        "summary": SECRET_TITLE,
        "start": start,
        "end": end,
        **extra,
    }


# --------------------------------------------------------------------------- listing


async def test_qa_every_page_repeats_the_same_query_with_only_the_page_token_added() -> None:
    service = Service(
        lists=[
            {"items": [], "nextPageToken": "a"},
            {"items": [], "nextPageToken": "b"},
            {"items": []},
        ]
    )

    await CalendarAdapter(service, calendar_id="cal").list_events(*WINDOW)

    first = service.calls[0][1]
    assert first == {
        "calendarId": "cal",
        "timeMin": "2026-03-02T23:00:00Z",
        "timeMax": "2026-03-09T23:00:00Z",
        "singleEvents": True,
        "orderBy": "startTime",
    }
    assert [c[1] for c in service.calls[1:]] == [
        first | {"pageToken": "a"},
        first | {"pageToken": "b"},
    ]


async def test_qa_a_window_in_another_zone_is_sent_as_the_same_utc_instants() -> None:
    service = Service(lists=[{"items": []}])
    start = datetime(2026, 3, 2, 18, 0, tzinfo=ZoneInfo("America/New_York"))  # 23:00 UTC
    end = datetime(2026, 3, 10, 4, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))

    await CalendarAdapter(service).list_events(start, end)

    assert service.calls[0][1]["timeMin"] == "2026-03-02T23:00:00Z"
    assert service.calls[0][1]["timeMax"] == "2026-03-09T23:00:00Z"


async def test_qa_all_day_events_on_the_clock_change_days_last_23_and_25_hours() -> None:
    service = Service(
        lists=[
            {
                "timeZone": "Europe/Berlin",
                "items": [
                    item("aaaaa", {"date": "2026-03-29"}, {"date": "2026-03-30"}),
                    item("bbbbb", {"date": "2026-10-25"}, {"date": "2026-10-26"}),
                ],
            }
        ]
    )

    spring, autumn = await CalendarAdapter(service).list_events(*WINDOW)

    assert spring.start.astimezone(UTC) == datetime(2026, 3, 28, 23, 0, tzinfo=UTC)
    assert spring.end.astimezone(UTC) == datetime(2026, 3, 29, 22, 0, tzinfo=UTC)
    assert autumn.start.astimezone(UTC) == datetime(2026, 10, 24, 22, 0, tzinfo=UTC)
    assert autumn.end.astimezone(UTC) == datetime(2026, 10, 25, 23, 0, tzinfo=UTC)
    assert spring.all_day
    assert autumn.all_day


@pytest.mark.parametrize(
    ("response", "kept"),
    [
        ("declined", False),
        ("tentative", True),
        ("needsAction", True),
        ("accepted", True),
    ],
)
async def test_qa_only_the_owners_own_decline_frees_the_time(response: str, kept: bool) -> None:
    attendees = [
        {"email": "boss@example.com", "self": True, "responseStatus": response},
        {"email": SECRET_GUEST, "organizer": True, "responseStatus": "accepted"},
    ]
    service = Service(
        lists=[
            {
                "items": [
                    item(
                        "aaaaa",
                        {"dateTime": "2026-03-03T10:00:00+01:00"},
                        {"dateTime": "2026-03-03T11:00:00+01:00"},
                        attendees=attendees,
                    )
                ]
            }
        ]
    )

    events = await CalendarAdapter(service).list_events(*WINDOW)

    assert len(events) == (1 if kept else 0)


async def test_qa_cancelled_instances_of_a_recurring_event_are_skipped() -> None:
    occurrence = {"dateTime": "2026-03-04T09:00:00+01:00"}
    service = Service(
        lists=[
            {
                "items": [
                    item("rec_20260303", occurrence, occurrence, status="cancelled"),
                    item(
                        "rec_20260304",
                        occurrence,
                        {"dateTime": "2026-03-04T09:30:00+01:00"},
                        recurringEventId="rec",
                    ),
                ]
            }
        ]
    )

    events = await CalendarAdapter(service).list_events(*WINDOW)

    assert [e.start.astimezone(UTC) for e in events] == [datetime(2026, 3, 4, 8, 0, tzinfo=UTC)]


@pytest.mark.parametrize(
    "broken",
    [
        {"id": "x", "summary": SECRET_TITLE, "end": {"dateTime": "2026-03-03T11:00:00Z"}},
        {
            "id": "x",
            "summary": SECRET_TITLE,
            "attendees": [{"email": SECRET_GUEST}],
            "start": {"dateTime": "next week"},
            "end": {"dateTime": "2026-03-03T11:00:00Z"},
        },
        {
            "id": "x",
            "summary": SECRET_TITLE,
            "start": {"date": "2026-03-03"},
            "end": {"dateTime": "2026-03-03T11:00:00Z"},
        },
    ],
)
async def test_qa_warnings_about_malformed_events_carry_no_title_or_guest(
    broken: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    service = Service(lists=[{"items": [broken]}])

    with caplog.at_level(logging.DEBUG):
        assert await CalendarAdapter(service).list_events(*WINDOW) == []

    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "malformed" in logged
    assert "Example" not in logged
    assert SECRET_GUEST not in logged


# --------------------------------------------------------------------------- creating


@pytest.mark.parametrize("send_updates", ["all", "externalOnly", "none"])
async def test_qa_send_updates_is_always_sent_explicitly(send_updates: str) -> None:
    service = Service(inserts=[{}])

    await CalendarAdapter(service, send_updates=send_updates).create_event(event())

    assert service.calls[0][1]["sendUpdates"] == send_updates


async def test_qa_the_body_holds_only_what_the_caller_gave() -> None:
    service = Service(inserts=[{}])
    start = datetime(2026, 3, 3, 4, 0, tzinfo=timezone(timedelta(hours=-5), "EST"))

    await CalendarAdapter(service).create_event(
        event(start=start, end=start + timedelta(minutes=45), attendees=[])
    )

    body = service.calls[0][1]["body"]
    assert set(body) == {"id", "summary", "start", "end", "attendees"}
    assert body["attendees"] == []
    assert body["start"] == {"dateTime": "2026-03-03T04:00:00-05:00", "timeZone": "Europe/Berlin"}
    assert body["end"]["dateTime"] == "2026-03-03T04:45:00-05:00"


async def test_qa_a_duplicate_id_is_success_and_logs_no_title(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service = Service(
        inserts=[http_error(409, reasons(409, ["duplicate"]))],
        gets=[{"id": EVENT_ID, "status": "confirmed"}],
    )

    with caplog.at_level(logging.DEBUG):
        assert await CalendarAdapter(service).create_event(event()) == EVENT_ID

    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "Example" not in logged
    assert SECRET_GUEST not in logged


# --------------------------------------------------------------------------- errors


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (http_error(500), TransientError),
        (http_error(501), TransientError),
        (http_error(504), TransientError),
        (http_error(429, {"error": {"code": 429}}), TransientError),
        (http_error(403, reasons(403, ["forbidden"], ["RATE_LIMIT_EXCEEDED"])), TransientError),
        (http_error(403, reasons(403, ["dailyLimitExceeded"])), EndpointUnavailableError),
        (http_error(403, reasons(403, ["insufficientPermissions"])), PermanentError),
        (http_error(403, {"error": "rateLimitExceeded"}), PermanentError),
        (http_error(403, {"error": {"errors": "rateLimitExceeded"}}), PermanentError),
        (http_error(401), EndpointUnavailableError),
        (http_error(404, reasons(404, ["notFound"])), PermanentError),
        (http_error(400, reasons(400, ["invalid"])), PermanentError),
    ],
    ids=repr,
)
async def test_qa_error_mapping_and_messages_without_titles_or_guests(
    error: HttpError, expected: type[Exception]
) -> None:
    service = Service(inserts=[error])

    with pytest.raises(expected) as raised:
        await CalendarAdapter(service).create_event(event())

    assert type(raised.value) is expected
    assert "Example" not in str(raised.value)
    assert SECRET_GUEST not in str(raised.value)


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.ENETUNREACH, "Network is unreachable"),
        OSError(errno.EHOSTUNREACH, "No route to host"),
        OSError(errno.EADDRNOTAVAIL, "Can't assign requested address"),
        ConnectionResetError(errno.ECONNRESET, "reset by peer"),
        http.client.IncompleteRead(b"partial"),
        http.client.BadStatusLine("garbage"),
        http.client.RemoteDisconnected("Remote end closed connection without response"),
        http.client.ResponseNotReady("Request-sent"),
    ],
    ids=repr,
)
async def test_qa_other_network_failures_are_transient(error: Exception) -> None:
    service = Service(lists=[error], inserts=[error], gets=[error])
    adapter = CalendarAdapter(service)

    calls: list[Callable[[], Awaitable[object]]] = [
        lambda: adapter.list_events(*WINDOW),
        lambda: adapter.create_event(event()),
        lambda: adapter.event_exists(EVENT_ID),
    ]
    for call in calls:
        with pytest.raises(TransientError) as raised:
            await call()
        assert type(raised.value) is TransientError


# --------------------------------------------------------------------------- cancellation


async def test_qa_a_call_cancelled_while_queued_never_reaches_the_service() -> None:
    gate = threading.Event()
    service = Service(lists=[{"items": []}, {"items": []}], gate=gate)
    adapter = CalendarAdapter(service)

    first = asyncio.create_task(adapter.list_events(*WINDOW))
    assert await asyncio.to_thread(service.started.wait, 10)
    queued = asyncio.create_task(adapter.list_events(*WINDOW))
    await asyncio.sleep(0)
    queued.cancel()
    gate.set()

    assert await first == []
    with pytest.raises(asyncio.CancelledError):
        await queued
    assert len(service.calls) == 1


async def test_qa_a_call_cancelled_twice_still_holds_the_service_until_its_thread_ends() -> None:
    gate = threading.Event()
    failure = http_error(503)
    service = Service(lists=[failure, {"items": []}], gate=gate)
    adapter = CalendarAdapter(service)
    unretrieved: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _, ctx: unretrieved.append(ctx))

    first = asyncio.create_task(adapter.list_events(*WINDOW))
    assert await asyncio.to_thread(service.started.wait, 10)
    first.cancel()
    await asyncio.sleep(0)
    first.cancel()
    second = asyncio.create_task(adapter.list_events(*WINDOW))
    for _ in range(5):
        await asyncio.sleep(0)
    assert not first.done()
    assert len(service.calls) == 1

    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await second == []
    gc.collect()
    await asyncio.sleep(0)
    assert unretrieved == []


# ------------------------------------------------------------------- error mapping (failover)
#
# Rate limiting (429; 403 rateLimitExceeded or userRateLimitExceeded) is worth retrying. An
# exhausted quota (403 quotaExceeded or dailyLimitExceeded) or a sign-in Google refuses makes
# the endpoint unavailable until a person acts. Reason strings follow Google's public
# Calendar error guide; they were not checked against the live API.

SOON = "Wed, 21 Oct 2015 07:28:00 GMT"  # long past: a wait of 0


def http_date(delta: timedelta) -> str:
    return format_datetime(datetime.now(UTC) + delta, usegmt=True)


@pytest.mark.parametrize(
    ("error", "expected", "retry_after"),
    [
        (http_error(429), TransientError, None),
        (http_error(429, headers={"retry-after": "30"}), TransientError, 30.0),
        (http_error(429, headers={"retry-after": " 0 "}), TransientError, 0.0),
        (http_error(429, headers={"retry-after": "86401"}), TransientError, 86400.0),
        (http_error(429, headers={"retry-after": "9" * 20}), TransientError, 86400.0),
        (http_error(429, headers={"retry-after": SOON}), TransientError, 0.0),
        (http_error(429, headers={"retry-after": "soon"}), TransientError, None),
        (http_error(429, headers={"retry-after": "-5"}), TransientError, None),
        (http_error(429, headers={"retry-after": "1.5"}), TransientError, 1.5),
        (
            http_error(403, reasons(403, ["rateLimitExceeded"]), {"retry-after": "7"}),
            TransientError,
            7.0,
        ),
        (http_error(403, reasons(403, ["userRateLimitExceeded"])), TransientError, None),
        (http_error(403, reasons(403, [], ["RATE_LIMIT_EXCEEDED"])), TransientError, None),
        (http_error(503, headers={"retry-after": "120"}), TransientError, 120.0),
        (http_error(500, headers={"retry-after": "120"}), TransientError, None),
        (http_error(502), TransientError, None),
        (http_error(408), TransientError, None),
        (
            http_error(403, reasons(403, ["quotaExceeded"]), {"retry-after": "60"}),
            EndpointUnavailableError,
            None,
        ),
        (http_error(403, reasons(403, ["dailyLimitExceeded"])), EndpointUnavailableError, None),
        (
            http_error(403, reasons(403, ["rateLimitExceeded", "quotaExceeded"])),
            EndpointUnavailableError,
            None,
        ),
        (http_error(401, reasons(401, ["authError"])), EndpointUnavailableError, None),
        (http_error(403, reasons(403, ["forbidden"])), PermanentError, None),
        (http_error(403, reasons(403, ["insufficientPermissions"])), PermanentError, None),
        (http_error(403, reasons(403, ["requiredAccessLevel"])), PermanentError, None),
        (http_error(403, b"<html>Forbidden</html>"), PermanentError, None),
        (http_error(403), PermanentError, None),
        (http_error(400, reasons(400, ["invalid"])), PermanentError, None),
        (http_error(404, reasons(404, ["notFound"])), PermanentError, None),
        (http_error(410, reasons(410, ["deleted"])), PermanentError, None),
    ],
    ids=repr,
)
async def test_qa_the_error_mapping_table(
    error: HttpError, expected: type[Exception], retry_after: float | None
) -> None:
    service = Service(lists=[error])

    with pytest.raises(expected) as raised:
        await CalendarAdapter(service).list_events(*WINDOW)

    assert type(raised.value) is expected
    if isinstance(raised.value, TransientError):
        assert raised.value.retry_after_seconds == retry_after
    assert f"HTTP {error.resp.status}" in str(raised.value)
    assert "Example" not in str(raised.value)
    assert SECRET_GUEST not in str(raised.value)


async def test_qa_an_http_date_in_retry_after_becomes_the_seconds_until_then() -> None:
    service = Service(
        lists=[http_error(429, headers={"retry-after": http_date(timedelta(hours=1))})]
    )

    with pytest.raises(TransientError) as raised:
        await CalendarAdapter(service).list_events(*WINDOW)

    assert raised.value.retry_after_seconds is not None
    assert 3500 <= raised.value.retry_after_seconds <= 3600


async def test_qa_an_http_date_more_than_a_day_away_is_capped() -> None:
    service = Service(
        lists=[http_error(503, headers={"retry-after": http_date(timedelta(days=9))})]
    )

    with pytest.raises(TransientError) as raised:
        await CalendarAdapter(service).list_events(*WINDOW)

    assert raised.value.retry_after_seconds == 86400.0


SECRET_TOKEN = "1//0secret-refresh-token"


@pytest.mark.parametrize(
    "error",
    [
        auth_exceptions.RefreshError(
            "invalid_grant: Token has been expired or revoked.",
            {"error": "invalid_grant", "error_description": "Token has been expired or revoked."},
        ),
        auth_exceptions.RefreshError(f"invalid_grant: bad token {SECRET_TOKEN}"),
        http_error(401, reasons(401, ["authError"])),
    ],
    ids=repr,
)
async def test_qa_a_refused_sign_in_says_to_repeat_it_and_nothing_secret(error: Exception) -> None:
    service = Service(lists=[error])

    with pytest.raises(EndpointUnavailableError) as raised:
        await CalendarAdapter(service).list_events(*WINDOW)

    message = str(raised.value)
    assert "make auth" in message
    assert "sign-in" in message
    assert SECRET_TOKEN not in message
    assert "secret" not in message


async def test_qa_another_refused_refresh_also_makes_the_endpoint_unavailable() -> None:
    error = auth_exceptions.RefreshError(
        "invalid_client: Unauthorized", {"error": "invalid_client", "token": SECRET_TOKEN}
    )
    service = Service(lists=[error])

    with pytest.raises(EndpointUnavailableError) as raised:
        await CalendarAdapter(service).list_events(*WINDOW)

    assert "invalid_client" in str(raised.value)
    assert SECRET_TOKEN not in str(raised.value)


async def test_qa_a_refresh_that_may_work_later_is_transient() -> None:
    error = auth_exceptions.RefreshError("temporarily unavailable", retryable=True)
    service = Service(lists=[error])

    with pytest.raises(TransientError) as raised:
        await CalendarAdapter(service).list_events(*WINDOW)

    assert type(raised.value) is TransientError


@pytest.mark.parametrize(
    "error",
    [
        http_error(404, reasons(404, ["notFound"])),
        http_error(503),
        http_error(429, headers={"retry-after": "3"}),
        http_error(403, reasons(403, ["quotaExceeded"])),
        auth_exceptions.RefreshError("invalid_grant: revoked"),
        OSError(errno.ENETUNREACH, "Network is unreachable"),
    ],
    ids=repr,
)
async def test_qa_a_mapped_error_carries_no_cause_and_no_context(error: Exception) -> None:
    service = Service(lists=[error])

    with pytest.raises((PermanentError, TransientError)) as raised:
        await CalendarAdapter(service).list_events(*WINDOW)

    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    printed = "".join(traceback.format_exception(raised.value))
    assert "googleapis" not in printed
    assert "boss" not in printed


# --------------------------------------------------------------------------- event_exists


@pytest.mark.parametrize(
    ("answer", "exists"),
    [
        ({"id": EVENT_ID, "status": "confirmed"}, True),
        ({"id": EVENT_ID, "status": "tentative"}, True),
        ({"id": EVENT_ID}, True),
        ({"id": EVENT_ID, "status": "cancelled"}, False),
        (http_error(404, reasons(404, ["notFound"])), False),
        (http_error(410, reasons(410, ["deleted"])), False),
    ],
    ids=repr,
)
async def test_qa_event_exists_reads_the_event_by_id(answer: Any, exists: bool) -> None:
    service = Service(gets=[answer])

    assert await CalendarAdapter(service, calendar_id="cal").event_exists(EVENT_ID) is exists
    (call,) = service.calls
    assert call[0] == "get"
    assert call[1]["calendarId"] == "cal"
    assert call[1]["eventId"] == EVENT_ID


async def test_qa_event_exists_maps_other_errors() -> None:
    service = Service(gets=[http_error(503)])

    with pytest.raises(TransientError):
        await CalendarAdapter(service).event_exists(EVENT_ID)


async def test_qa_event_exists_refuses_an_id_it_could_never_have_created() -> None:
    service = Service()

    with pytest.raises(PermanentError):
        await CalendarAdapter(service).event_exists("Not-An-Id")

    assert service.calls == []


# ------------------------------------------------------------------ a 409 on insert


async def test_qa_a_409_for_an_event_that_exists_is_success() -> None:
    service = Service(
        inserts=[http_error(409, reasons(409, ["duplicate"]))],
        gets=[{"id": EVENT_ID, "status": "confirmed"}],
    )

    assert await CalendarAdapter(service).create_event(event()) == EVENT_ID
    assert [c[0] for c in service.calls] == ["insert", "get"]


@pytest.mark.parametrize(
    "answer",
    [{"id": EVENT_ID, "status": "cancelled"}, http_error(404, reasons(404, ["notFound"]))],
    ids=repr,
)
async def test_qa_a_409_for_a_deleted_event_is_permanent_and_not_retried(answer: Any) -> None:
    service = Service(inserts=[http_error(409, reasons(409, ["duplicate"]))], gets=[answer])

    with pytest.raises(PermanentError) as raised:
        await CalendarAdapter(service).create_event(event())

    assert type(raised.value) is PermanentError
    assert "was deleted and will not be re-created" in str(raised.value)
    assert EVENT_ID in str(raised.value)
    assert "Example" not in str(raised.value)
    assert raised.value.__context__ is None
    assert [c[0] for c in service.calls] == ["insert", "get"]


async def test_qa_a_409_whose_check_fails_is_mapped_like_any_failure() -> None:
    service = Service(
        inserts=[http_error(409, reasons(409, ["duplicate"]))], gets=[http_error(503)]
    )

    with pytest.raises(TransientError):
        await CalendarAdapter(service).create_event(event())


# --------------------------------------------------------------------------- paging limits


async def test_qa_a_page_token_that_comes_back_again_stops_the_listing() -> None:
    pages = [
        {"items": [], "nextPageToken": "a"},
        {"items": [], "nextPageToken": "b"},
        {"items": [], "nextPageToken": "a"},
        {"items": []},
    ]
    service = Service(lists=pages)

    with pytest.raises(TransientError) as raised:
        await CalendarAdapter(service).list_events(*WINDOW)

    assert "page token" in str(raised.value)
    assert len(service.calls) == 3


async def test_qa_listing_stops_after_100_pages() -> None:
    pages = [{"items": [], "nextPageToken": f"t{i}"} for i in range(101)]
    service = Service(lists=pages)

    with pytest.raises(PermanentError) as raised:
        await CalendarAdapter(service).list_events(*WINDOW)

    assert "100 pages" in str(raised.value)
    assert len(service.calls) == 100


async def test_qa_100_pages_are_still_read() -> None:
    pages: list[Any] = [{"items": [], "nextPageToken": f"t{i}"} for i in range(99)]
    pages.append({"items": []})
    service = Service(lists=pages)

    assert await CalendarAdapter(service).list_events(*WINDOW) == []
    assert len(service.calls) == 100


# ------------------------------------------------------------------- malformed attendees


@pytest.mark.parametrize(
    "attendees",
    [
        "manager@example.com",
        {"email": SECRET_GUEST, "self": True, "responseStatus": "declined"},
        [None, 3, "x"],
        [{"self": "yes", "responseStatus": "declined"}],
        None,
    ],
    ids=repr,
)
async def test_qa_an_event_with_malformed_attendees_is_still_busy(attendees: Any) -> None:
    broken = item(
        "aaaaa",
        {"dateTime": "2026-03-03T10:00:00+01:00"},
        {"dateTime": "2026-03-03T11:00:00+01:00"},
        attendees=attendees,
    )
    service = Service(lists=[{"items": [broken]}])

    events = await CalendarAdapter(service).list_events(*WINDOW)

    assert [e.start.astimezone(UTC) for e in events] == [datetime(2026, 3, 3, 9, 0, tzinfo=UTC)]


async def test_qa_an_event_with_an_unreadable_title_is_still_busy() -> None:
    times = ({"dateTime": "2026-03-03T10:00:00+01:00"}, {"dateTime": "2026-03-03T11:00:00+01:00"})
    service = Service(lists=[{"items": [item("aaaaa", *times) | {"summary": {"text": "x"}}]}])

    (found,) = await CalendarAdapter(service).list_events(*WINDOW)

    assert found.summary is None


async def test_qa_a_skipped_event_is_logged_by_id_and_exception_type_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    broken = item(
        "bbbbb", {"dateTime": f"next week with {SECRET_GUEST}"}, {"dateTime": "2026-03-03T11:00Z"}
    )
    service = Service(lists=[{"items": [broken]}])

    with caplog.at_level(logging.DEBUG):
        assert await CalendarAdapter(service).list_events(*WINDOW) == []

    (record,) = caplog.records
    assert "bbbbb" in record.getMessage()
    assert "ValueError" in record.getMessage()
    assert "next week" not in record.getMessage()
    assert SECRET_GUEST not in record.getMessage()
    assert record.exc_info is None


# ----------------------------------------------------------------- the calendar's own zone


async def test_qa_the_calendar_zone_is_read_with_a_one_event_listing() -> None:
    service = Service(lists=[{"timeZone": "America/Los_Angeles"}])

    assert await CalendarAdapter(service, calendar_id="cal").calendar_timezone() == (
        "America/Los_Angeles"
    )
    (call,) = service.calls
    assert call == ("list", {"calendarId": "cal", "maxResults": 1, "fields": "timeZone"})


@pytest.mark.parametrize("answer", [{}, {"timeZone": ""}, {"timeZone": 3}])
async def test_qa_a_missing_calendar_zone_is_none(answer: dict[str, Any]) -> None:
    service = Service(lists=[answer])

    assert await CalendarAdapter(service).calendar_timezone() is None


async def test_qa_reading_the_calendar_zone_maps_errors() -> None:
    service = Service(lists=[http_error(401)])

    with pytest.raises(EndpointUnavailableError):
        await CalendarAdapter(service).calendar_timezone()
