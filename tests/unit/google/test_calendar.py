"""Tests for the Google Calendar adapter against a hand-written fake of the API resource."""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import threading
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httplib2  # type: ignore[import-untyped]
import pytest
from google.auth import exceptions as auth_exceptions
from googleapiclient.errors import HttpError

from assistant.domain.models import BusyEvent, CalendarEvent
from assistant.google.calendar import CalendarAdapter, validate_event_id
from assistant.ports import EndpointUnavailableError, PermanentError, TransientError

BERLIN = ZoneInfo("Europe/Berlin")
WINDOW = (datetime(2026, 3, 3, 9, 0, tzinfo=BERLIN), datetime(2026, 3, 4, 9, 0, tzinfo=BERLIN))
EVENT_ID = "0123456789abcdefghijklmnopqrstuv"

Outcome = dict[str, Any] | BaseException


class FakeRequest:
    def __init__(self, service: FakeCalendarService, outcome: Outcome) -> None:
        self._service = service
        self._outcome = outcome

    def execute(self) -> dict[str, Any]:
        with self._service.running():
            if isinstance(self._outcome, BaseException):
                raise self._outcome
            return self._outcome


class FakeEvents:
    def __init__(self, service: FakeCalendarService) -> None:
        self._service = service

    def list(self, **kwargs: Any) -> FakeRequest:
        return self._service.request("list", kwargs)

    def insert(self, **kwargs: Any) -> FakeRequest:
        return self._service.request("insert", kwargs)

    def get(self, **kwargs: Any) -> FakeRequest:
        return self._service.request("get", kwargs)


class FakeCalendarService:
    """Stands in for the googleapiclient Calendar v3 resource.

    Records every request, answers with canned outcomes in order, and tracks how many
    requests execute at the same time. With ``gate`` set, each request waits for it.
    """

    def __init__(
        self,
        *,
        lists: list[Outcome] | None = None,
        inserts: list[Outcome] | None = None,
        gate: threading.Event | None = None,
        gets: list[Outcome] | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._outcomes: dict[str, list[Outcome]] = {
            "list": list(lists or []),
            "insert": list(inserts or []),
            "get": list(gets or []),
        }
        self.gate = gate
        self.entered = threading.Event()
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def events(self) -> FakeEvents:
        return FakeEvents(self)

    def request(self, method: str, kwargs: dict[str, Any]) -> FakeRequest:
        self.calls.append((method, kwargs))
        return FakeRequest(self, self._outcomes[method].pop(0))

    def running(self) -> _Running:
        return _Running(self)


class _Running:
    def __init__(self, service: FakeCalendarService) -> None:
        self._service = service

    def __enter__(self) -> None:
        service = self._service
        with service._lock:
            service.active += 1
            service.max_active = max(service.max_active, service.active)
        service.entered.set()
        if service.gate is not None:
            assert service.gate.wait(timeout=10)

    def __exit__(self, *exc: object) -> None:
        with self._service._lock:
            self._service.active -= 1


def page(*items: dict[str, Any], next_token: str | None = None, zone: str | None = None) -> Outcome:
    response: dict[str, Any] = {"kind": "calendar#events", "items": list(items)}
    if next_token:
        response["nextPageToken"] = next_token
    if zone:
        response["timeZone"] = zone
    return response


def timed(event_id: str, start: str, end: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": event_id,
        "status": "confirmed",
        "summary": f"event {event_id}",
        "start": {"dateTime": start},
        "end": {"dateTime": end},
        **extra,
    }


def http_error(
    status: int, body: dict[str, Any] | bytes = b"", uri: str | None = None
) -> HttpError:
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return HttpError(httplib2.Response({"status": status}), content, uri=uri)


def error_body(status: int, reason: str, *, in_details: bool = False) -> dict[str, Any]:
    if in_details:
        return {
            "error": {
                "code": status,
                "message": "Quota exceeded",
                "status": "RESOURCE_EXHAUSTED",
                "details": [
                    {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason}
                ],
            }
        }
    return {
        "error": {
            "code": status,
            "message": "Some message",
            "errors": [{"domain": "usageLimits", "reason": reason, "message": "Some message"}],
        }
    }


def calendar_event(**changes: Any) -> CalendarEvent:
    values: dict[str, Any] = {
        "event_id": EVENT_ID,
        "summary": "Project sync",
        "start": datetime(2026, 3, 3, 10, 0, tzinfo=BERLIN),
        "end": datetime(2026, 3, 3, 10, 30, tzinfo=BERLIN),
        "timezone": "Europe/Berlin",
        "attendees": ["sender@example.com", "manager@example.com"],
    }
    return CalendarEvent(**(values | changes))


async def list_window(adapter: CalendarAdapter) -> list[BusyEvent]:
    return await adapter.list_events(*WINDOW)


# --------------------------------------------------------------------------- list_events


async def test_list_events_asks_for_single_events_in_start_order_within_the_window() -> None:
    service = FakeCalendarService(lists=[page()])

    assert await list_window(CalendarAdapter(service)) == []

    assert service.calls == [
        (
            "list",
            {
                "calendarId": "primary",
                "timeMin": "2026-03-03T08:00:00Z",
                "timeMax": "2026-03-04T08:00:00Z",
                "singleEvents": True,
                "orderBy": "startTime",
            },
        )
    ]


async def test_list_events_uses_the_configured_calendar() -> None:
    service = FakeCalendarService(lists=[page()])

    await list_window(CalendarAdapter(service, calendar_id="team@group.calendar.google.com"))

    assert service.calls[0][1]["calendarId"] == "team@group.calendar.google.com"


async def test_list_events_reads_every_page() -> None:
    service = FakeCalendarService(
        lists=[
            page(
                timed("aaaaa", "2026-03-03T10:00:00+01:00", "2026-03-03T11:00:00+01:00"),
                next_token="p2",
            ),
            page(next_token="p3"),
            page(timed("bbbbb", "2026-03-03T12:00:00+01:00", "2026-03-03T13:00:00+01:00")),
        ]
    )

    events = await list_window(CalendarAdapter(service))

    assert [e.summary for e in events] == ["event aaaaa", "event bbbbb"]
    assert [kwargs.get("pageToken") for _, kwargs in service.calls] == [None, "p2", "p3"]
    assert all(kwargs["timeMin"] == "2026-03-03T08:00:00Z" for _, kwargs in service.calls)


async def test_timed_events_become_aware_busy_events() -> None:
    service = FakeCalendarService(
        lists=[
            page(
                timed("aaaaa", "2026-03-03T10:00:00+01:00", "2026-03-03T10:45:00+01:00"),
                timed("bbbbb", "2026-03-03T14:00:00Z", "2026-03-03T15:00:00Z"),
            )
        ]
    )

    events = await list_window(CalendarAdapter(service))

    assert events == [
        BusyEvent(
            start=datetime(2026, 3, 3, 9, 0, tzinfo=UTC),
            end=datetime(2026, 3, 3, 9, 45, tzinfo=UTC),
            summary="event aaaaa",
        ),
        BusyEvent(
            start=datetime(2026, 3, 3, 14, 0, tzinfo=UTC),
            end=datetime(2026, 3, 3, 15, 0, tzinfo=UTC),
            summary="event bbbbb",
        ),
    ]
    assert events[0].start.utcoffset() == timedelta(hours=1)
    assert not events[0].all_day
    assert not events[0].transparent


async def test_events_marked_free_are_transparent() -> None:
    service = FakeCalendarService(
        lists=[
            page(
                timed(
                    "aaaaa",
                    "2026-03-03T10:00:00Z",
                    "2026-03-03T11:00:00Z",
                    transparency="transparent",
                ),
                timed(
                    "bbbbb", "2026-03-03T12:00:00Z", "2026-03-03T13:00:00Z", transparency="opaque"
                ),
            )
        ]
    )

    events = await list_window(CalendarAdapter(service))

    assert [e.transparent for e in events] == [True, False]


async def test_cancelled_events_are_skipped() -> None:
    service = FakeCalendarService(
        lists=[
            page(
                timed("aaaaa", "2026-03-03T10:00:00Z", "2026-03-03T11:00:00Z", status="cancelled"),
                timed("bbbbb", "2026-03-03T12:00:00Z", "2026-03-03T13:00:00Z", status="tentative"),
            )
        ]
    )

    events = await list_window(CalendarAdapter(service))

    assert [e.summary for e in events] == ["event bbbbb"]


async def test_events_the_calendar_owner_declined_are_skipped() -> None:
    owner_declined = [
        {"email": "boss@example.com", "self": True, "responseStatus": "declined"},
        {"email": "other@example.com", "responseStatus": "accepted"},
    ]
    someone_else_declined = [
        {"email": "boss@example.com", "self": True, "responseStatus": "accepted"},
        {"email": "other@example.com", "responseStatus": "declined"},
    ]
    service = FakeCalendarService(
        lists=[
            page(
                timed(
                    "aaaaa",
                    "2026-03-03T10:00:00Z",
                    "2026-03-03T11:00:00Z",
                    attendees=owner_declined,
                ),
                timed(
                    "bbbbb",
                    "2026-03-03T12:00:00Z",
                    "2026-03-03T13:00:00Z",
                    attendees=someone_else_declined,
                ),
                timed("ccccc", "2026-03-03T14:00:00Z", "2026-03-03T15:00:00Z"),
            )
        ]
    )

    events = await list_window(CalendarAdapter(service))

    assert [e.summary for e in events] == ["event bbbbb", "event ccccc"]


async def test_all_day_events_span_local_midnights_in_the_calendar_zone() -> None:
    holiday = {
        "id": "ddddd",
        "summary": "Holiday",
        "start": {"date": "2026-03-03"},
        "end": {"date": "2026-03-05"},
    }
    service = FakeCalendarService(lists=[page(holiday, zone="Europe/Berlin")])

    events = await list_window(CalendarAdapter(service))

    assert events == [
        BusyEvent(
            start=datetime(2026, 3, 3, tzinfo=BERLIN),
            end=datetime(2026, 3, 5, tzinfo=BERLIN),
            summary="Holiday",
            all_day=True,
        )
    ]
    assert events[0].start.tzinfo is BERLIN


@pytest.mark.parametrize("zone", [None, "Not/A_Zone"])
async def test_all_day_events_fall_back_to_utc_without_a_usable_calendar_zone(
    zone: str | None,
) -> None:
    holiday = {"id": "ddddd", "start": {"date": "2026-03-03"}, "end": {"date": "2026-03-04"}}
    service = FakeCalendarService(lists=[page(holiday, zone=zone)])

    events = await list_window(CalendarAdapter(service))

    assert [(e.start, e.end, e.all_day) for e in events] == [
        (datetime(2026, 3, 3, tzinfo=UTC), datetime(2026, 3, 4, tzinfo=UTC), True)
    ]
    assert events[0].summary is None


@pytest.mark.parametrize(
    "broken",
    [
        {"id": "eeeee", "end": {"dateTime": "2026-03-03T11:00:00Z"}},
        {
            "id": "eeeee",
            "start": {"dateTime": "tomorrow"},
            "end": {"dateTime": "2026-03-03T11:00:00Z"},
        },
        {
            "id": "eeeee",
            "start": {"dateTime": "2026-03-03T10:00:00"},
            "end": {"dateTime": "2026-03-03T11:00:00"},
        },
        {
            "id": "eeeee",
            "start": {"date": "2026-03-03"},
            "end": {"dateTime": "2026-03-03T11:00:00Z"},
        },
        {
            "id": "eeeee",
            "start": {"dateTime": "2026-03-03T11:00:00Z"},
            "end": {"dateTime": "2026-03-03T10:00:00Z"},
        },
        {"id": "eeeee", "start": "2026-03-03", "end": "2026-03-04"},
        {"id": "eeeee", "start": {"date": "2026-02-30"}, "end": {"date": "2026-03-01"}},
    ],
)
async def test_a_malformed_event_is_skipped_with_a_warning(
    broken: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    good = timed("aaaaa", "2026-03-03T12:00:00Z", "2026-03-03T13:00:00Z")
    service = FakeCalendarService(lists=[page(broken, good)])

    with caplog.at_level(logging.WARNING, logger="assistant.google.calendar"):
        events = await list_window(CalendarAdapter(service))

    assert [e.summary for e in events] == ["event aaaaa"]
    assert len(caplog.records) == 1
    assert "eeeee" in caplog.records[0].getMessage()


async def test_a_naive_window_is_rejected_without_calling_the_api() -> None:
    service = FakeCalendarService()

    with pytest.raises(PermanentError):
        await CalendarAdapter(service).list_events(datetime(2026, 3, 3), WINDOW[1])

    assert service.calls == []


# --------------------------------------------------------------------------- create_event


async def test_create_event_inserts_with_the_given_id_and_notifies_attendees() -> None:
    service = FakeCalendarService(inserts=[{"id": EVENT_ID, "status": "confirmed"}])

    event_id = await CalendarAdapter(service).create_event(calendar_event())

    assert event_id == EVENT_ID
    assert service.calls == [
        (
            "insert",
            {
                "calendarId": "primary",
                "sendUpdates": "all",
                "body": {
                    "id": EVENT_ID,
                    "summary": "Project sync",
                    "start": {"dateTime": "2026-03-03T10:00:00+01:00", "timeZone": "Europe/Berlin"},
                    "end": {"dateTime": "2026-03-03T10:30:00+01:00", "timeZone": "Europe/Berlin"},
                    "attendees": [
                        {"email": "sender@example.com"},
                        {"email": "manager@example.com"},
                    ],
                },
            },
        )
    ]


async def test_create_event_sends_description_and_location_when_given() -> None:
    service = FakeCalendarService(inserts=[{"id": EVENT_ID}])
    event = calendar_event(description="Agenda: roadmap", location="Room 4")

    await CalendarAdapter(service, calendar_id="cal-1", send_updates="none").create_event(event)

    _, kwargs = service.calls[0]
    assert kwargs["calendarId"] == "cal-1"
    assert kwargs["sendUpdates"] == "none"
    assert kwargs["body"]["description"] == "Agenda: roadmap"
    assert kwargs["body"]["location"] == "Room 4"


async def test_an_existing_event_with_the_same_id_counts_as_created() -> None:
    duplicate = http_error(409, error_body(409, "duplicate"))
    service = FakeCalendarService(
        inserts=[duplicate], gets=[{"id": EVENT_ID, "status": "confirmed"}]
    )

    assert await CalendarAdapter(service).create_event(calendar_event()) == EVENT_ID


async def test_an_invalid_event_id_is_rejected_without_calling_the_api() -> None:
    service = FakeCalendarService()

    with pytest.raises(PermanentError):
        await CalendarAdapter(service).create_event(calendar_event(event_id="Not-Valid"))

    assert service.calls == []


async def test_a_naive_event_time_is_rejected_without_calling_the_api() -> None:
    service = FakeCalendarService()

    with pytest.raises(PermanentError):
        await CalendarAdapter(service).create_event(calendar_event(start=datetime(2026, 3, 3, 10)))

    assert service.calls == []


def test_an_unknown_send_updates_value_is_refused() -> None:
    with pytest.raises(ValueError, match="send_updates"):
        CalendarAdapter(FakeCalendarService(), send_updates="everyone")


@pytest.mark.parametrize(
    "event_id",
    ["abcde", "0123456789abcdefghijklmnopqrstuv", "a" * 1024, "00000"],
)
def test_valid_event_ids_pass(event_id: str) -> None:
    validate_event_id(event_id)


@pytest.mark.parametrize(
    "event_id",
    ["", "abcd", "a" * 1025, "ABCDE", "abcdw", "abc-de", "abc de", "abcde\n", "abcdé"],
)
def test_invalid_event_ids_raise_a_permanent_error(event_id: str) -> None:
    with pytest.raises(PermanentError):
        validate_event_id(event_id)


# --------------------------------------------------------------------------- errors


@pytest.mark.parametrize(
    "error",
    [
        http_error(408),
        http_error(429, error_body(429, "rateLimitExceeded")),
        http_error(500, error_body(500, "backendError")),
        http_error(502, b"<html>Bad Gateway</html>"),
        http_error(503),
        http_error(403, error_body(403, "rateLimitExceeded")),
        http_error(403, error_body(403, "userRateLimitExceeded")),
        http_error(403, error_body(403, "RATE_LIMIT_EXCEEDED", in_details=True)),
        TimeoutError("timed out"),
        ConnectionResetError("reset by peer"),
        ssl.SSLError("bad record mac"),
        httplib2.error.ServerNotFoundError("Unable to find the server"),
        auth_exceptions.TransportError("connection aborted"),
        auth_exceptions.RefreshError("temporarily unavailable", retryable=True),
    ],
    ids=repr,
)
async def test_errors_worth_retrying_become_transient(error: BaseException) -> None:
    service = FakeCalendarService(lists=[error], inserts=[error])
    adapter = CalendarAdapter(service)

    with pytest.raises(TransientError) as listed:
        await list_window(adapter)
    with pytest.raises(TransientError):
        await adapter.create_event(calendar_event())

    # The Google error is not chained: it holds the request URL, which names the calendar.
    assert type(listed.value) is TransientError
    assert listed.value.__cause__ is None
    assert listed.value.__context__ is None


@pytest.mark.parametrize(
    "error",
    [
        http_error(400, error_body(400, "invalid")),
        http_error(403, error_body(403, "forbidden")),
        http_error(403, b"not json"),
        http_error(404, error_body(404, "notFound")),
        http_error(410, error_body(410, "deleted")),
    ],
    ids=repr,
)
async def test_errors_retrying_cannot_fix_become_permanent(error: BaseException) -> None:
    service = FakeCalendarService(lists=[error], inserts=[error])
    adapter = CalendarAdapter(service)

    with pytest.raises(PermanentError) as listed:
        await list_window(adapter)
    with pytest.raises(PermanentError):
        await adapter.create_event(calendar_event())

    assert listed.value.__cause__ is None
    assert listed.value.__context__ is None


@pytest.mark.parametrize(
    "error",
    [
        http_error(401, error_body(401, "authError")),
        http_error(403, error_body(403, "quotaExceeded")),
        http_error(403, error_body(403, "dailyLimitExceeded")),
        auth_exceptions.RefreshError("invalid_grant: Token has been expired or revoked."),
    ],
    ids=repr,
)
async def test_errors_a_person_must_fix_make_the_endpoint_unavailable(
    error: BaseException,
) -> None:
    service = FakeCalendarService(lists=[error], inserts=[error])
    adapter = CalendarAdapter(service)

    with pytest.raises(EndpointUnavailableError):
        await list_window(adapter)
    with pytest.raises(EndpointUnavailableError):
        await adapter.create_event(calendar_event())


async def test_a_conflict_while_listing_is_permanent() -> None:
    service = FakeCalendarService(lists=[http_error(409, error_body(409, "duplicate"))])

    with pytest.raises(PermanentError):
        await list_window(CalendarAdapter(service))


async def test_an_error_on_a_later_page_is_mapped_too() -> None:
    service = FakeCalendarService(lists=[page(next_token="p2"), http_error(503)])

    with pytest.raises(TransientError):
        await list_window(CalendarAdapter(service))


async def test_error_messages_leave_out_the_calendar_id_and_the_request_url() -> None:
    uri = "https://www.googleapis.com/calendar/v3/calendars/boss%40example.com/events?timeMin=x"
    service = FakeCalendarService(lists=[http_error(404, error_body(404, "notFound"), uri=uri)])

    with pytest.raises(PermanentError) as raised:
        await list_window(CalendarAdapter(service, calendar_id="boss@example.com"))

    assert "404" in str(raised.value)
    assert "boss" not in str(raised.value)
    assert "googleapis" not in str(raised.value)


async def test_unexpected_errors_are_not_disguised() -> None:
    service = FakeCalendarService(lists=[RuntimeError("bug")])

    with pytest.raises(RuntimeError, match="bug"):
        await list_window(CalendarAdapter(service))


# --------------------------------------------------------------------------- concurrency


async def test_operations_never_use_the_service_at_the_same_time() -> None:
    gate = threading.Event()
    event = timed("aaaaa", "2026-03-03T10:00:00Z", "2026-03-03T11:00:00Z")
    service = FakeCalendarService(lists=[page(event), page(event)], inserts=[{}], gate=gate)
    adapter = CalendarAdapter(service)

    tasks = [
        asyncio.create_task(list_window(adapter)),
        asyncio.create_task(adapter.create_event(calendar_event())),
        asyncio.create_task(list_window(adapter)),
    ]
    assert await asyncio.to_thread(service.entered.wait, 10)
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(service.calls) == 1  # the others wait for the first to finish
    gate.set()
    await asyncio.gather(*tasks)

    assert service.max_active == 1
    assert [method for method, _ in service.calls] == ["list", "insert", "list"]


async def test_a_cancelled_call_holds_the_service_until_its_thread_finishes() -> None:
    gate = threading.Event()
    service = FakeCalendarService(lists=[page(), page()], gate=gate)
    adapter = CalendarAdapter(service)

    first = asyncio.create_task(list_window(adapter))
    assert await asyncio.to_thread(service.entered.wait, 10)
    first.cancel()
    second = asyncio.create_task(list_window(adapter))
    for _ in range(5):
        await asyncio.sleep(0)

    assert not first.done()  # still waiting for its thread
    assert len(service.calls) == 1
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await second == []
    assert service.max_active == 1
