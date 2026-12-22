"""QA: a re-sent events.insert against a local HTTP server ends in one event and success.

httplib2 re-sends a request, POST included, when the connection drops before the response
status line arrives (``_conn_request``: a ``BadStatusLine`` on the first try reconnects and
sends again). The first insert then has created the event and the second gets a 409. The
event id is deterministic, so the adapter checks the event and reports success.

The server listens on 127.0.0.1 only; the real googleapiclient resource is built from the
bundled discovery document. Nothing reaches Google.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httplib2  # type: ignore[import-untyped]
import pytest
from googleapiclient.discovery import build

from assistant.domain.models import CalendarEvent
from assistant.google.calendar import CalendarAdapter
from assistant.ports import PermanentError, TransientError

BERLIN = ZoneInfo("Europe/Berlin")
EVENT_ID = "qa0local0server0insert"
EVENTS_PATH = "/calendar/v3/calendars/primary/events"


@dataclass
class LocalCalendar:
    """What the local server holds, and how many responses it still swallows."""

    events: dict[str, dict[str, Any]] = field(default_factory=dict)
    posts: int = 0
    gets: int = 0
    responses_to_drop: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: CalendarServer

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        calendar = self.server.calendar
        with calendar.lock:
            calendar.posts += 1
            if urlsplit(self.path).path != EVENTS_PATH:
                self._reply(404, {"error": {"code": 404, "message": "Not Found"}})
                return
            duplicate = body["id"] in calendar.events
            if not duplicate:
                calendar.events[body["id"]] = body | {"status": "confirmed"}
            drop = calendar.responses_to_drop > 0
            calendar.responses_to_drop -= 1 if drop else 0
        if drop:
            # The request took effect, then the connection closes before any status line.
            self.close_connection = True
        elif duplicate:
            self._reply(409, duplicate_error())
        else:
            self._reply(200, calendar.events[body["id"]])

    def do_GET(self) -> None:
        calendar = self.server.calendar
        path = urlsplit(self.path).path
        with calendar.lock:
            calendar.gets += 1
            stored = calendar.events.get(path.removeprefix(EVENTS_PATH + "/"))
        if not path.startswith(EVENTS_PATH + "/") or stored is None:
            self._reply(404, {"error": {"code": 404, "message": "Not Found"}})
            return
        self._reply(200, {"id": stored["id"], "status": stored["status"]})

    def _reply(self, status: int, payload: dict[str, Any]) -> None:
        content = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=UTF-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, format: str, *args: Any) -> None:
        """Quiet: the test asserts on the stored calendar, not on the server log."""


class CalendarServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.calendar = LocalCalendar()


def duplicate_error() -> dict[str, Any]:
    return {
        "error": {
            "code": 409,
            "message": "The requested identifier already exists.",
            "errors": [{"domain": "global", "reason": "duplicate", "message": "duplicate"}],
        }
    }


@pytest.fixture
def server() -> Iterator[CalendarServer]:
    running = CalendarServer()
    thread = threading.Thread(target=running.serve_forever, daemon=True)
    thread.start()
    try:
        yield running
    finally:
        running.shutdown()
        running.server_close()
        thread.join(timeout=5)


def adapter_for(server: CalendarServer) -> CalendarAdapter:
    host, port = server.server_address[:2]
    service = build(
        "calendar",
        "v3",
        http=httplib2.Http(timeout=5, proxy_info=None),
        static_discovery=True,
        cache_discovery=False,
        client_options={"api_endpoint": f"http://{host}:{port}/calendar/v3/"},
    )
    return CalendarAdapter(service)


def meeting() -> CalendarEvent:
    return CalendarEvent(
        event_id=EVENT_ID,
        summary="Sync",
        start=datetime(2026, 3, 3, 10, 0, tzinfo=BERLIN),
        end=datetime(2026, 3, 3, 10, 30, tzinfo=BERLIN),
        timezone="Europe/Berlin",
        attendees=[],
    )


async def test_qa_the_server_answers_a_plain_insert(server: CalendarServer) -> None:
    assert await adapter_for(server).create_event(meeting()) == EVENT_ID

    assert (server.calendar.posts, server.calendar.gets) == (1, 0)
    assert list(server.calendar.events) == [EVENT_ID]


async def test_qa_an_insert_resent_by_httplib2_ends_in_one_event_and_success(
    server: CalendarServer,
) -> None:
    server.calendar.responses_to_drop = 1

    assert await adapter_for(server).create_event(meeting()) == EVENT_ID

    assert server.calendar.posts == 2  # httplib2 sent the POST again by itself
    assert server.calendar.gets == 1  # the 409 was checked: the event is there
    assert list(server.calendar.events) == [EVENT_ID]


async def test_qa_a_retry_after_two_lost_responses_also_ends_in_one_event(
    server: CalendarServer,
) -> None:
    server.calendar.responses_to_drop = 2
    adapter = adapter_for(server)

    with pytest.raises(TransientError):  # both sends lost their response: worth retrying
        await adapter.create_event(meeting())
    assert await adapter.create_event(meeting()) == EVENT_ID  # the caller's retry

    assert server.calendar.posts == 3
    assert list(server.calendar.events) == [EVENT_ID]


async def test_qa_an_event_deleted_after_creation_is_not_created_again(
    server: CalendarServer,
) -> None:
    adapter = adapter_for(server)
    assert await adapter.create_event(meeting()) == EVENT_ID
    server.calendar.events[EVENT_ID]["status"] = "cancelled"  # the manager deleted it

    with pytest.raises(PermanentError, match="was deleted and will not be re-created"):
        await adapter.create_event(meeting())

    assert await adapter.event_exists(EVENT_ID) is False
    assert server.calendar.events[EVENT_ID]["status"] == "cancelled"
