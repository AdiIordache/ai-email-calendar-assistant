"""The app's edges: security headers, methods, errors, health and metrics."""

from __future__ import annotations

from zoneinfo import ZoneInfoNotFoundError

import pytest
from prometheus_client import CONTENT_TYPE_LATEST
from prometheus_client.parser import text_string_to_metric_families

from assistant.dashboard.app import create_app
from assistant.ports import PermanentError, TransientError
from assistant.store.memory import MemoryStore
from tests.unit.dashboard.client import CountingStore, FailingStore, html, make_client, seed
from tests.unit.monitoring.builders import FixedClock, approval, audit_entry, settings

CSP = (
    "default-src 'none'; style-src 'self'; img-src 'self'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "content-security-policy": CSP,
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
}

# A database error as the store raises it; the dashboard must not show its text.
SECRET_ERROR = 'connection to "db.internal" port 5432 failed for user "assistant" s3cr3t'

ROUTES = [
    ("GET", "/", 200),
    ("HEAD", "/", 200),
    ("GET", "/emails", 200),
    ("GET", "/emails?page=2", 200),
    ("GET", "/emails/msg-1", 200),
    ("GET", "/emails/unknown", 404),
    ("GET", "/emails?page=0", 400),
    ("GET", "/emails?outcome=nope", 400),
    ("GET", "/approvals", 200),
    ("GET", "/healthz", 200),
    ("GET", "/readyz", 200),
    ("GET", "/metrics", 200),
    ("GET", "/static/dashboard.css", 200),
    ("HEAD", "/static/dashboard.css", 200),
    ("GET", "/static/missing.css", 404),
    ("GET", "/no-such-page", 404),
    ("POST", "/", 405),
    ("DELETE", "/emails/msg-1", 405),
    ("PUT", "/static/dashboard.css", 405),
]


@pytest.fixture
def seeded() -> MemoryStore:
    store = MemoryStore()
    seed(store, [audit_entry("msg-1")], [approval("req-1")])
    return store


@pytest.mark.parametrize(("method", "path", "status"), ROUTES)
def test_every_response_carries_the_security_headers(
    seeded: MemoryStore, method: str, path: str, status: int
) -> None:
    response = make_client(seeded).request(method, path)

    assert response.status_code == status
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value


@pytest.mark.parametrize(("method", "path", "status"), ROUTES)
def test_everything_but_static_files_is_never_cached(
    seeded: MemoryStore, method: str, path: str, status: int
) -> None:
    response = make_client(seeded).request(method, path)

    if path.startswith("/static/"):
        assert "no-store" not in response.headers.get("cache-control", "")
    else:
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("error", [TransientError(SECRET_ERROR), PermanentError(SECRET_ERROR)])
@pytest.mark.parametrize("path", ["/", "/emails", "/emails/msg-1", "/approvals", "/metrics"])
def test_a_store_error_gives_a_plain_database_unavailable_page(path: str, error: Exception) -> None:
    response = make_client(FailingStore(error)).get(path)

    assert response.status_code == 503
    page = html(response)
    assert "database is unavailable" in page.get_text()
    assert "s3cr3t" not in response.text
    assert "db.internal" not in response.text
    assert "Traceback" not in response.text
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value
    assert response.headers["cache-control"] == "no-store"


def test_an_unexpected_error_gives_a_plain_500_page_with_the_headers() -> None:
    client = make_client(FailingStore(RuntimeError(SECRET_ERROR)), raise_server_exceptions=False)

    response = client.get("/emails")

    assert response.status_code == 500
    assert "s3cr3t" not in response.text
    assert "Traceback" not in response.text
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
@pytest.mark.parametrize(
    "path", ["/", "/emails", "/emails/msg-1", "/approvals", "/healthz", "/readyz", "/metrics"]
)
def test_only_get_and_head_are_routed(seeded: MemoryStore, method: str, path: str) -> None:
    response = make_client(seeded).request(method, path)

    assert response.status_code == 405
    allowed = {part.strip() for part in response.headers["allow"].split(",")}
    assert allowed == {"GET", "HEAD"}
    assert "Method not allowed" in html(response).get_text()


def test_head_answers_like_get(seeded: MemoryStore) -> None:
    client = make_client(seeded)

    head = client.head("/emails/msg-1")
    get = client.get("/emails/msg-1")

    assert head.status_code == 200
    assert head.headers["content-type"] == get.headers["content-type"]


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
def test_the_api_documentation_routes_do_not_exist(path: str) -> None:
    assert make_client().get(path).status_code == 404


def test_an_unknown_path_gets_an_html_404_page() -> None:
    response = make_client().get("/no-such-page")

    page = html(response)
    assert response.status_code == 404
    assert page.find("nav") is not None
    assert "Not found" in page.get_text()


def test_static_css_is_served_as_css() -> None:
    response = make_client().get("/static/dashboard.css")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/css")
    assert "prefers-color-scheme" in response.text


# --------------------------------------------------------------------------- health


@pytest.mark.parametrize("path", ["/healthz", "/readyz"])
def test_health_is_ok_when_the_store_answers(path: str) -> None:
    response = make_client().get(path)

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize(
    "error",
    [TransientError(SECRET_ERROR), PermanentError(SECRET_ERROR), RuntimeError(SECRET_ERROR)],
)
@pytest.mark.parametrize("path", ["/healthz", "/readyz"])
def test_health_is_503_when_the_store_fails(path: str, error: Exception) -> None:
    response = make_client(FailingStore(error)).get(path)

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
    assert "s3cr3t" not in response.text


# --------------------------------------------------------------------------- metrics


def test_metrics_are_prometheus_text_from_the_store() -> None:
    store = MemoryStore()
    seed(store, [audit_entry("a"), audit_entry("b")], [approval("r1"), approval("r2")])

    response = make_client(store).get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"] == CONTENT_TYPE_LATEST
    families = {f.name: f for f in text_string_to_metric_families(response.text)}
    samples = families["assistant_emails"].samples
    emails = {(s.labels["label"], s.labels["outcome"]): s.value for s in samples}
    assert emails[("MEETING_REQUEST", "awaiting_approval")] == 2
    assert families["assistant_pending_approvals"].samples[0].value == 2


def test_metrics_are_recomputed_only_after_ten_seconds() -> None:
    store, clock = CountingStore(), FixedClock()
    client = make_client(store, clock=clock)
    pending = "assistant_pending_approvals 0.0"

    assert pending in client.get("/metrics").text
    reads = store.audit_reads
    seed(store, approvals=[approval("r1")])
    clock.advance(9.999)
    assert pending in client.get("/metrics").text
    assert store.audit_reads == reads

    clock.advance(0.001)

    assert "assistant_pending_approvals 1.0" in client.get("/metrics").text
    assert store.audit_reads == reads + 1


def test_two_apps_keep_separate_metrics() -> None:
    busy = MemoryStore()
    seed(busy, approvals=[approval("r1")])

    first = make_client(busy).get("/metrics").text
    second = make_client(MemoryStore()).get("/metrics").text

    assert "assistant_pending_approvals 1.0" in first
    assert "assistant_pending_approvals 0.0" in second


def test_an_unknown_manager_time_zone_fails_before_the_first_request() -> None:
    # Newer settings refuse the zone themselves (a ValueError); otherwise building the app does.
    with pytest.raises((ZoneInfoNotFoundError, ValueError)):
        create_app(MemoryStore(), settings(manager_timezone="Mars/Olympus_Mons"))
