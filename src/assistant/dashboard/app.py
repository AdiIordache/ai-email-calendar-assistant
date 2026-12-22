"""The read-only dashboard: the audit trail and the approvals, rendered on the server.

``create_app`` builds the app over any ``DashboardStore`` (tests use ``MemoryStore``). The
module-level ``app`` is what uvicorn runs: its lifespan opens the PostgreSQL pool from
the settings and closes it on shutdown, so importing this module connects to nothing.

The dashboard changes nothing: only GET and HEAD are routed, approval happens by email.
It has no login: it is bound to localhost and reached through an SSH tunnel in the cloud.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from prometheus_client import CONTENT_TYPE_LATEST
from starlette.convertors import Convertor, register_url_convertor
from starlette.exceptions import HTTPException
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from assistant.breakers import BreakerStatus, BreakerStore, PostgresBreakerStore
from assistant.config import Settings, get_settings
from assistant.dashboard.connections import connections
from assistant.dashboard.metrics import MetricsCache, render_metrics
from assistant.dashboard.present import (
    action_name,
    display,
    email_href,
    local_time,
    status_text,
    temporal_href,
    tone,
)
from assistant.dashboard.query import (
    LABEL_FILTERS,
    MAX_PAGE,
    PAGE_SIZE,
    URGENT_FILTER,
    InvalidQuery,
    ListQuery,
    parse_list_query,
)
from assistant.dashboard.security import AllowedHosts, SecurityHeaders, security_headers
from assistant.dashboard.totals import NO_LABEL, WINDOW, is_urgent, summarize
from assistant.domain.models import ApprovalStatus, AuditEntry, Outcome
from assistant.ports import AuditReader, PermanentError, StateReader, TransientError
from assistant.store.postgres import PostgresStore, create_pool
from assistant.store.rules import require_key

logger = logging.getLogger(__name__)

_HERE = Path(__file__).parent
TEMPLATES = _HERE / "templates"
STATIC = _HERE / "static"

NEWEST_ON_OVERVIEW = 20
# The approvals page reads this many of the newest requests, and every pending one: those are few,
# since each ends by itself, and one that waits for an answer must not drop off the page.
APPROVALS_READ = 200
# Entries read per store call while filtering the email list (the store cannot filter).
_SCAN_CHUNK = 500
# How long a request waits for a database connection before the page says unavailable.
_POOL_TIMEOUT_SECONDS = 5.0
# How long a health check waits for the store: a database that accepts connections but does
# not answer must read as unhealthy before the container's 3-second probe gives up.
_HEALTH_TIMEOUT_SECONDS = 2.0
# How long the overview waits for the breaker states, which are only an extra.
_BREAKERS_TIMEOUT_SECONDS = 2.0
_READ = ["GET", "HEAD"]
# Reads that ran out of time and are still being cancelled.
_abandoned: set[asyncio.Task[object]] = set()

_ERROR_MESSAGES = {
    404: "There is nothing at this address.",
    405: "The dashboard is read-only: it only answers GET and HEAD requests.",
    500: "Something went wrong while building this page.",
    503: "The database is unavailable. Try again in a moment.",
}


class _AnyText(Convertor[str]):
    """A path parameter of any text. Starlette's own ``path`` stops at a line break, and a
    message id is untrusted text, so its link must still lead to its page."""

    regex = "(?s:.*)"

    def convert(self, value: str) -> str:
        return value

    def to_string(self, value: str) -> str:
        return value


register_url_convertor("any_text", _AnyText())

type Clock = Callable[[], datetime]
type Lifespan = Callable[[FastAPI], AbstractAsyncContextManager[None]]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class DashboardStore(StateReader, Protocol):
    """All that the dashboard may ask of the store: it reads and changes nothing."""

    async def get_cursor(self) -> str | None:
        """One small value; the health check asks for it to see whether the store answers."""
        ...


@dataclass(frozen=True)
class _Dashboard:
    """What the routes read from: set at startup, cleared at shutdown."""

    store: DashboardStore
    settings: Settings
    zone: ZoneInfo
    metrics: MetricsCache
    breakers: BreakerStore | None


def create_app(
    store: DashboardStore,
    settings: Settings,
    *,
    clock: Clock = _utc_now,
    breakers: BreakerStore | None = None,
) -> FastAPI:
    """The dashboard over ``store``, ready to serve; ``clock`` times the metrics cache.

    With ``breakers`` the overview shows the state of the connections to the outside.
    """
    app = _build_app(lifespan=None)
    _start(app, store, settings, clock, breakers)
    return app


@asynccontextmanager
async def _connect(app: FastAPI) -> AsyncIterator[None]:
    """Lifespan of the module-level app: the PostgreSQL pool lives as long as the app."""
    settings = get_settings()
    pool = await create_pool(settings.database_url, timeout=_POOL_TIMEOUT_SECONDS)
    try:
        _start(app, PostgresStore(pool), settings, _utc_now, PostgresBreakerStore(pool))
        yield
    finally:
        app.state.dashboard = None
        await pool.close()


def _start(
    app: FastAPI,
    store: DashboardStore,
    settings: Settings,
    clock: Clock,
    breakers: BreakerStore | None,
) -> None:
    async def compute_metrics() -> bytes:
        entries = await store.list_audit(limit=WINDOW)
        pending = await store.list_approvals(ApprovalStatus.PENDING)
        return render_metrics(summarize(entries), len(pending))

    app.state.dashboard = _Dashboard(
        store=store,
        settings=settings,
        zone=ZoneInfo(settings.manager_timezone),
        metrics=MetricsCache(compute_metrics, clock),
        breakers=breakers,
    )


def _dashboard(request: Request) -> _Dashboard:
    dashboard = request.app.state.dashboard
    if not isinstance(dashboard, _Dashboard):
        raise TransientError("the dashboard is not connected to its database")
    return dashboard


def _allowed_hosts(scope: Scope) -> frozenset[str] | None:
    dashboard: _Dashboard | None = scope["app"].state.dashboard
    return None if dashboard is None else dashboard.settings.dashboard_hosts()


def _build_app(*, lifespan: Lifespan | None) -> FastAPI:
    app = FastAPI(
        title="Email assistant dashboard",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.dashboard = None
    app.state.templates = _templates()
    # Added first, so SecurityHeaders wraps it and a refusal carries the headers too.
    app.add_middleware(AllowedHosts, allowed=_allowed_hosts)
    app.add_middleware(SecurityHeaders)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    app.add_api_route("/", _overview, methods=_READ)
    app.add_api_route("/emails", _emails, methods=_READ)
    app.add_api_route("/emails/{message_id:any_text}", _email, methods=_READ)
    app.add_api_route("/approvals", _approvals, methods=_READ)
    app.add_api_route("/healthz", _health, methods=_READ)
    app.add_api_route("/readyz", _health, methods=_READ)
    app.add_api_route("/metrics", _metrics, methods=_READ)

    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(InvalidQuery, _invalid_query)
    app.add_exception_handler(TransientError, _store_error)
    app.add_exception_handler(PermanentError, _store_error)
    app.add_exception_handler(Exception, _unexpected_error)
    return app


def _templates() -> Environment:
    env = Environment(
        loader=FileSystemLoader(TEMPLATES),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.globals.update(
        action_name=action_name,
        display=display,
        email_href=email_href,
        is_urgent=is_urgent,
        local_time=local_time,
        status_text=status_text,
        tone=tone,
    )
    return env


def _render(
    request: Request,
    template: str,
    context: Mapping[str, object],
    *,
    status_code: int = 200,
    headers: Mapping[str, str] | None = None,
) -> HTMLResponse:
    env: Environment = request.app.state.templates
    body = env.get_template(template).render(context)
    return HTMLResponse(body, status_code=status_code, headers=headers)


# ------------------------------------------------------------------------------- pages


async def _overview(request: Request) -> HTMLResponse:
    dashboard = _dashboard(request)
    entries = await dashboard.store.list_audit(limit=WINDOW)
    pending = await dashboard.store.list_approvals(ApprovalStatus.PENDING)
    return _render(
        request,
        "overview.html",
        {
            "title": "Overview",
            "nav": "overview",
            "zone": dashboard.zone,
            "window": WINDOW,
            "totals": summarize(entries),
            "pending": len(pending),
            "newest": entries[:NEWEST_ON_OVERVIEW],
            "browse": ListQuery(),
            "urgent_href": ListQuery(label=URGENT_FILTER).href(),
            "failed_href": ListQuery(outcome=Outcome.FAILED).href(),
            "no_label": NO_LABEL,
            "connections": None
            if dashboard.breakers is None
            else connections(await _breaker_states(dashboard.breakers)),
        },
    )


async def _breaker_states(breakers: BreakerStore) -> dict[str, BreakerStatus] | None:
    """The stored states, or None when they cannot be read: that never breaks the page."""
    try:
        return await _answer_in_time(breakers.snapshot(), _BREAKERS_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.warning("breaker states unavailable: %s: %s", type(exc).__name__, exc)
        return None


async def _emails(request: Request) -> HTMLResponse:
    query = parse_list_query(request.query_params)
    dashboard = _dashboard(request)
    entries, more = await _list_page(dashboard.store, query)
    return _render(
        request,
        "emails.html",
        {
            "title": "Emails",
            "nav": "emails",
            "zone": dashboard.zone,
            "query": query,
            "entries": entries,
            "outcomes": list(Outcome),
            "labels": LABEL_FILTERS,
            "newer": query.href(page=query.page - 1) if query.page > 1 else None,
            "older": query.href(page=query.page + 1) if more and query.page < MAX_PAGE else None,
        },
    )


def _storable_id(message_id: str) -> bool:
    """Whether an entry could exist under this id; the store refuses any other id outright."""
    try:
        require_key(message_id=message_id)
    except PermanentError:
        return False
    return True


async def _email(request: Request, message_id: str) -> HTMLResponse:
    dashboard = _dashboard(request)
    entry = await dashboard.store.get_audit(message_id) if _storable_id(message_id) else None
    if entry is None:
        raise HTTPException(404, detail="No email with this id has been processed.")
    approvals = await dashboard.store.list_message_approvals(entry.message_id)
    settings = dashboard.settings
    return _render(
        request,
        "email.html",
        {
            "title": display(entry.subject, 80) if entry.subject.strip() else "Email",
            "nav": "emails",
            "zone": dashboard.zone,
            "entry": entry,
            "approvals": approvals,
            "trace": temporal_href(
                settings.temporal_ui_url, settings.temporal_namespace, entry.workflow_id
            ),
        },
    )


async def _approvals(request: Request) -> HTMLResponse:
    dashboard = _dashboard(request)
    pending = await dashboard.store.list_approvals(ApprovalStatus.PENDING)
    newest = await dashboard.store.list_approvals(limit=APPROVALS_READ + 1)
    decided = [r for r in newest[:APPROVALS_READ] if r.status is not ApprovalStatus.PENDING]
    subjects = {e.message_id: e.subject for e in await dashboard.store.list_audit(limit=WINDOW)}
    return _render(
        request,
        "approvals.html",
        {
            "title": "Approvals",
            "nav": "approvals",
            "zone": dashboard.zone,
            "pending": pending,
            "decided": decided,
            "cut_at": APPROVALS_READ if len(newest) > APPROVALS_READ else None,
            "subjects": subjects,
        },
    )


async def _list_page(store: AuditReader, query: ListQuery) -> tuple[list[AuditEntry], bool]:
    """The entries on the query's page, and whether a further page exists."""
    start = (query.page - 1) * PAGE_SIZE
    if query.unfiltered:
        rows = await store.list_audit(limit=PAGE_SIZE + 1, offset=start)
        return rows[:PAGE_SIZE], len(rows) > PAGE_SIZE
    wanted = start + PAGE_SIZE + 1
    found: list[AuditEntry] = []
    offset = 0
    while len(found) < wanted:
        chunk = await store.list_audit(limit=_SCAN_CHUNK, offset=offset)
        found.extend(entry for entry in chunk if query.matches(entry))
        if len(chunk) < _SCAN_CHUNK:
            break
        offset += _SCAN_CHUNK
    return found[start : start + PAGE_SIZE], len(found) > start + PAGE_SIZE


# ------------------------------------------------------------------------------- machine routes


async def _health(request: Request) -> JSONResponse:
    try:
        await _answer_in_time(_dashboard(request).store.get_cursor(), _HEALTH_TIMEOUT_SECONDS)
    except Exception as exc:  # any failure, expected or not, means not healthy
        logger.warning("health check failed: %s: %s", type(exc).__name__, exc)
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return JSONResponse({"status": "ok"})


async def _answer_in_time[T](call: Coroutine[Any, Any, T], limit: float) -> T:
    """Await ``call`` for at most ``limit`` seconds. Not ``asyncio.timeout``: that waits for
    the cancelled query to end, which on a stalled server takes psycopg ten seconds more."""
    task = asyncio.create_task(call)
    done, _ = await asyncio.wait({task}, timeout=limit)
    if done:
        return task.result()
    _abandoned.add(task)  # the event loop keeps only a weak reference
    task.add_done_callback(_forget)
    task.cancel()
    raise TransientError(f"the store did not answer within {limit} seconds")


def _forget(task: asyncio.Task[object]) -> None:
    _abandoned.discard(task)
    if not task.cancelled():
        task.exception()  # read it, or asyncio logs it as never retrieved


async def _metrics(request: Request) -> Response:
    body = await _dashboard(request).metrics.get()
    return Response(body, media_type=CONTENT_TYPE_LATEST)


# ------------------------------------------------------------------------------- errors


def _error_page(
    request: Request,
    status_code: int,
    message: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> HTMLResponse:
    """A plain error page; it never repeats anything from the request."""
    heading = HTTPStatus(status_code).phrase.capitalize()
    return _render(
        request,
        "error.html",
        {
            "title": heading,
            "nav": None,
            "heading": heading,
            "message": message or _ERROR_MESSAGES.get(status_code, heading),
        },
        status_code=status_code,
        headers=headers,
    )


async def _http_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, HTTPException)
    status = exc.status_code
    # Starlette's own exceptions carry the bare status phrase; ours carry a sentence.
    message = None if exc.detail == HTTPStatus(status).phrase else exc.detail
    return _error_page(request, status, message, exc.headers)


async def _invalid_query(request: Request, exc: Exception) -> Response:
    return _error_page(request, 400, str(exc))


async def _store_error(request: Request, exc: Exception) -> Response:
    logger.warning(
        "store unavailable for %s %r: %s: %s",
        request.method,
        request.url.path,
        type(exc).__name__,
        exc,
    )
    return _error_page(request, 503)


async def _unexpected_error(request: Request, exc: Exception) -> Response:
    # Starlette answers this one outside the middleware stack (and logs the traceback),
    # so the page sets its own security headers.
    return _error_page(request, 500, headers=security_headers(request.url.path))


app = _build_app(lifespan=_connect)
