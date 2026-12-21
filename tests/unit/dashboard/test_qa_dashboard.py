"""QA: a stalled database, sender-chosen dates, invisible subjects, and what may be shown."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from bs4 import BeautifulSoup
from fastapi.routing import APIRoute
from prometheus_client.parser import text_string_to_metric_families

import assistant.dashboard.app as dashboard_app
from assistant.dashboard.app import create_app
from assistant.dashboard.present import clean
from assistant.dashboard.totals import summarize
from assistant.domain.models import CalendarEvent
from assistant.store.memory import MemoryStore
from tests.unit.dashboard.builders import NOW, approval, audit_entry, settings
from tests.unit.dashboard.client import html, make_client, seed
from tests.unit.dashboard.pages import find, text

# --------------------------------------------------------------------------- health


class _StalledStore(MemoryStore):
    """A database that accepted the connection and then never answers. As with psycopg on a
    stalled server, giving up on the query takes long as well."""

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()

    async def get_cursor(self) -> str | None:
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            await self.release.wait()
            raise
        return None


@pytest.mark.parametrize("path", ["/healthz", "/readyz"])
async def test_health_is_503_when_the_store_never_answers(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dashboard_app, "_HEALTH_TIMEOUT_SECONDS", 0.01)
    store = _StalledStore()
    transport = httpx.ASGITransport(app=create_app(store, settings()))

    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        try:
            async with asyncio.timeout(5):
                response = await client.get(path)
        finally:
            store.release.set()

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}


def test_health_answers_before_the_container_probe_gives_up() -> None:
    # docker-compose.yml probes with a 3-second timeout.
    assert dashboard_app._HEALTH_TIMEOUT_SECONDS < 3


# --------------------------------------------------------------------------- sender-chosen dates


def test_a_future_date_header_does_not_move_the_last_email_time() -> None:
    # received_at is the Date header, so the sender picks it: a mail dated 2099 would hide
    # that no email has arrived since. Nothing is received after it was processed.
    entries = [
        audit_entry("honest", received_at=NOW - timedelta(minutes=5), updated_at=NOW),
        audit_entry(
            "liar",
            received_at=datetime(2099, 1, 1, tzinfo=UTC),
            updated_at=NOW - timedelta(minutes=1),
        ),
    ]
    store = MemoryStore()
    seed(store, entries)

    assert summarize(entries).last_received == NOW - timedelta(minutes=1)
    families = text_string_to_metric_families(make_client(store).get("/metrics").text)
    (sample,) = next(
        f.samples for f in families if f.name == "assistant_last_email_timestamp_seconds"
    )
    assert sample.value == (NOW - timedelta(minutes=1)).timestamp()


# --------------------------------------------------------------------------- invisible text


def _pages_with_subject(subject: str) -> list[BeautifulSoup]:
    store = MemoryStore()
    seed(store, [audit_entry("msg-1", subject=subject)], [approval("r1", message_id="msg-1")])
    client = make_client(store)
    return [html(client.get(path)) for path in ("/emails", "/approvals", "/emails/msg-1")]


@pytest.mark.parametrize("blank", [" ", "\t \n", "\u00a0\u2003"])
def test_a_blank_subject_says_so_and_leaves_no_empty_link(blank: str) -> None:
    listing, approvals, detail = _pages_with_subject(blank)

    assert text(find(listing, "td.subject")) == "(no subject)"
    assert text(find(approvals, "td.subject a")) == "(no subject)"
    assert text(find(detail, "h1")) == "(no subject)"
    assert text(find(detail, "title")) == "Email · Email assistant"


@pytest.mark.parametrize(
    "hidden",
    ["\u200b", "\u2028", "\u2029", "\u2060", "\u2063", "\ufeff", "\U000e0041", "\U000e007f"],
)
def test_characters_that_hide_text_are_shown_as_markers(hidden: str) -> None:
    marker = f"[U+{ord(hidden):04X}]"

    assert clean(f"pay{hidden}now") == f"pay{marker}now"
    for page in _pages_with_subject(f"pay{hidden}now"):
        assert marker in text(find(page, "main"))


def test_joiners_that_scripts_and_emoji_need_are_kept() -> None:
    family_and_persian = (
        "\U0001f468\u200d\U0001f469 \u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"
    )
    assert clean(family_and_persian) == family_and_persian


# --------------------------------------------------------------------------- what may be shown


def test_no_page_shows_the_draft_the_event_or_the_ids_that_authorise_an_approval() -> None:
    private = {
        "token": "PRIVATE-token",
        "approval_thread_id": "PRIVATE-thread",
        "draft_subject": "PRIVATE-draft-subject",
        "draft_body": "PRIVATE-draft-body",
        "event": CalendarEvent(
            event_id="abc123",
            summary="PRIVATE-event",
            start=NOW,
            end=NOW + timedelta(hours=1),
            timezone="Europe/Berlin",
            attendees=["PRIVATE-attendee@example.com"],
        ),
    }
    store = MemoryStore()
    seed(store, [audit_entry("msg-1")], [approval("r1", message_id="msg-1", **private)])
    secrets = {
        name: "PRIVATE-setting"
        for name in ("google_client_secret", "google_refresh_token", "anthropic_api_key")
    }
    client = make_client(store, **secrets)

    for path in ("/", "/emails", "/emails/msg-1", "/approvals", "/metrics", "/healthz"):
        response = client.get(path)
        assert response.status_code == 200
        assert "PRIVATE" not in response.text, path
        assert "PRIVATE" not in str(response.headers), path


def test_metrics_carry_no_personal_data() -> None:
    store = MemoryStore()
    seed(
        store,
        [
            audit_entry(
                "PRIVATE-id",
                from_address="PRIVATE@example.com",
                subject="PRIVATE",
                summary="PRIVATE",
                error="PRIVATE",
                labels=["TASK", "PRIVATE"],
            )
        ],
    )

    assert "PRIVATE" not in make_client(store).get("/metrics").text


def test_no_route_accepts_a_method_that_could_change_something() -> None:
    routes = [route for route in dashboard_app.app.routes if isinstance(route, APIRoute)]

    assert len(routes) == 7
    assert all(route.methods == {"GET", "HEAD"} for route in routes)


@pytest.mark.parametrize("path", ["/approvals/", "/metrics/", "/healthz/"])
def test_a_write_to_a_path_with_a_trailing_slash_ends_in_405(path: str) -> None:
    assert make_client().post(path).status_code == 405
