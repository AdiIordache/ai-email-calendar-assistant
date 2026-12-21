"""QA: adversarial tests for the Google Calendar adapter, against a stand-in API resource."""

from __future__ import annotations

import asyncio
import errno
import gc
import http.client
import json
import logging
import threading
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httplib2  # type: ignore[import-untyped]
import pytest
from googleapiclient.errors import HttpError

from assistant.domain.models import CalendarEvent
from assistant.google.calendar import CalendarAdapter
from assistant.ports import PermanentError, TransientError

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
    """Records calls to events().list/insert and answers from queues."""

    def __init__(
        self,
        lists: list[Any] | None = None,
        inserts: list[Any] | None = None,
        gate: threading.Event | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.lists = list(lists or [])
        self.inserts = list(inserts or [])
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


def http_error(status: int, body: dict[str, Any] | None = None) -> HttpError:
    content = json.dumps(body).encode() if body is not None else b""
    return HttpError(httplib2.Response({"status": status}), content)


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
    service = Service(inserts=[http_error(409, reasons(409, ["duplicate"]))])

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
        (http_error(403, reasons(403, ["dailyLimitExceeded"])), PermanentError),
        (http_error(403, reasons(403, ["insufficientPermissions"])), PermanentError),
        (http_error(403, {"error": "rateLimitExceeded"}), PermanentError),
        (http_error(403, {"error": {"errors": "rateLimitExceeded"}}), PermanentError),
        (http_error(401), PermanentError),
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

    assert "Example" not in str(raised.value)
    assert SECRET_GUEST not in str(raised.value)


@pytest.mark.xfail(strict=True, reason="network errors outside the brief's list escape unmapped")
@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.ENETUNREACH, "Network is unreachable"),
        OSError(errno.EHOSTUNREACH, "No route to host"),
        http.client.IncompleteRead(b"partial"),
        http.client.BadStatusLine("garbage"),
    ],
    ids=repr,
)
async def test_qa_other_network_failures_are_transient(error: Exception) -> None:
    service = Service(lists=[error])

    with pytest.raises(TransientError):
        await CalendarAdapter(service).list_events(*WINDOW)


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
