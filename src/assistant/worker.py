"""The worker process: ``python -m assistant.worker``.

It checks its configuration, makes sure the poll schedule exists, and runs the workflows and
activities until it is told to stop. Any number of workers may run side by side. ``--check``
tests the configuration and the connections instead, and changes nothing (docs/operations.md).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import socket
import sys
from collections import Counter as Tally
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from typing import Any

import psycopg
import uvicorn
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    generate_latest,
)
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route
from starlette.types import Scope
from temporalio import activity
from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleUpdate,
    ScheduleUpdateInput,
)
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.service import RPCError
from temporalio.worker import (
    ActivityInboundInterceptor,
    ExecuteActivityInput,
    Interceptor,
    Worker,
)

from assistant.breakers import (
    CALENDAR,
    CIRCUITS,
    LLM,
    LLM_FALLBACK,
    BreakerMode,
    BreakerStatus,
    BreakerStore,
    CircuitState,
)
from assistant.config import LLMProvider, Settings
from assistant.domain.models import ApprovalStatus, LLMRequest
from assistant.google.auth import build_calendar_service
from assistant.google.calendar import CalendarAdapter
from assistant.google.gmail import recipient_address
from assistant.llm.factory import build_llm_client
from assistant.logging_setup import JsonFormatter, configure_logging, secret_values, weak_secrets
from assistant.monitoring.hosts import AllowedHosts
from assistant.monitoring.metrics import MetricsCache, render_metrics
from assistant.monitoring.totals import WINDOW, summarize
from assistant.ports import PermanentError, StateReader, TransientError
from assistant.resilience import Breakers, GuardedLLM, OnChange, TransitionReason
from assistant.store.breakers import PostgresBreakerStore
from assistant.store.postgres import Pool, create_pool, database_error
from assistant.wiring import build_breakers
from assistant.workflows.activities import Activities
from assistant.workflows.contracts import POLL_SCHEDULE_ID, POLL_WORKFLOW
from assistant.workflows.deps import Deps, build_deps, log_transition
from assistant.workflows.email_workflow import EmailWorkflow
from assistant.workflows.poller import PollerActivities, PollInboxWorkflow, PollSummary

logger = logging.getLogger("assistant.worker")  # also when run as a module

# A backlog after an outage must not hit a provider that has just recovered all at once.
MAX_CONCURRENT_ACTIVITIES = 4
# A call to the development bridge waits up to half an hour for a person, holding its slot.
_BRIDGE_CONCURRENT_ACTIVITIES = 50
# How long a stopping worker lets its activities finish; what is cancelled then is retried by
# another worker. The container needs a longer stop period than this.
GRACEFUL_STOP = timedelta(seconds=25)
# A poll that hangs would block the schedule for ever, since runs never overlap.
_POLL_TIMEOUT = timedelta(hours=3)
_CATCHUP_WINDOW = timedelta(minutes=1)  # after an outage one poll is enough
_RPC_TIMEOUT = timedelta(seconds=10)
_MAX_POLL_INTERVAL_SECONDS = 24 * 3600
_MAX_APPROVAL_HOURS = 365 * 24
_MIGRATE_HINT = "run python -m assistant.store.migrate"
_WEAK_HINT = (
    "shorter than 8 characters or the template's own password, so log lines cannot hide it "
    "everywhere; use a longer one outside local use"
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _log(event: str, **fields: object) -> None:
    logger.info(json.dumps({"event": event, **fields}))


# --------------------------------------------------------------------------- settings


def load_settings() -> Settings:
    """The settings, or a ``PermanentError`` naming each wrong variable, never its value."""
    try:
        settings = Settings()
    except ValidationError as error:
        raise PermanentError("; ".join(_problems(error))) from None
    if not 1 <= settings.poll_interval_seconds <= _MAX_POLL_INTERVAL_SECONDS:
        raise PermanentError(
            f"POLL_INTERVAL_SECONDS must be between 1 and {_MAX_POLL_INTERVAL_SECONDS}"
        )
    # Without these checks every email would fail instead of the start.
    if not 0 <= settings.approval_reminder_hours <= _MAX_APPROVAL_HOURS:
        raise PermanentError(f"APPROVAL_REMINDER_HOURS must be from 0 to {_MAX_APPROVAL_HOURS}")
    if not 0 < settings.approval_expiry_hours <= _MAX_APPROVAL_HOURS:
        raise PermanentError(f"APPROVAL_EXPIRY_HOURS must be above 0, up to {_MAX_APPROVAL_HOURS}")
    for name in ("gmail_address", "manager_email"):
        address = getattr(settings, name)
        if address and not _is_one_address(address):
            raise PermanentError(f"{name.upper()} must be one plain email address")
    if not 0 <= settings.metrics_port <= 65535:
        raise PermanentError("METRICS_PORT must be between 0 (any free port) and 65535")
    for name in (
        "google_calendar_id",
        "temporal_address",
        "temporal_namespace",
        "temporal_task_queue",
    ):
        if not getattr(settings, name).strip():
            raise PermanentError(f"{name.upper()} must be set")
    return settings


def _is_one_address(address: str) -> bool:
    """Whether mail can be sent to it, by the rule of the Gmail adapter."""
    try:
        return recipient_address(address) == address
    except PermanentError:
        return False


def _problems(error: ValidationError) -> Iterator[str]:
    for problem in error.errors(include_url=False, include_input=False):
        cause = problem.get("ctx", {}).get("error")
        if isinstance(cause, ValidationError):  # its text would quote the values
            yield from _problems(cause)
            continue
        text = str(cause) if cause is not None else problem["msg"]
        name = str(problem["loc"][0]).upper() if problem["loc"] else ""
        yield text if name in text else f"{name}: {text}"


# --------------------------------------------------------------------------- connections


@dataclass(frozen=True)
class Connections:
    """The dependencies of the activities, and what only the worker itself needs."""

    deps: Deps
    pool: Pool  # its own small one: the metrics must not take the activities' connections
    breaker_store: BreakerStore
    breakers: Breakers


@asynccontextmanager
async def connections(
    settings: Settings,
    *,
    on_circuit_change: OnChange | None = None,
    on_failover: Callable[[str], None] | None = None,
) -> AsyncIterator[Connections]:
    """Everything built from the settings, closed again at the end of the block.

    ``PermanentError`` for a setting that cannot work, ``TransientError`` when the database
    cannot be reached; nothing else is connected to here.
    """
    async with AsyncExitStack() as stack:
        try:
            building = build_deps(
                settings, on_circuit_change=on_circuit_change, on_failover=on_failover
            )
            deps = await stack.enter_async_context(building)
        except ValueError as error:  # a setting that the resilience policies refuse
            raise PermanentError(str(error)) from None
        except TransientError as error:  # only the database is opened here
            raise TransientError(f"no connection to PostgreSQL at DATABASE_URL: {error}") from None
        pool = await create_pool(settings.database_url, max_size=2)
        stack.push_async_callback(pool.close)
        store = PostgresBreakerStore(pool)
        breakers = build_breakers(settings, store, on_change=log_transition)
        yield Connections(deps, pool, store, breakers)


async def pending_migrations(pool: Pool) -> list[str]:
    """The migrations this version brings and the database has not seen."""
    names = {file.name for file in (files("assistant.store") / "migrations").iterdir()}
    wanted = {name for name in names if name.endswith(".sql")}
    try:
        async with pool.connection() as conn:
            cursor = await conn.execute("SELECT name FROM schema_migrations")
            applied = {row[0] for row in await cursor.fetchall()}
    except psycopg.errors.UndefinedTable:
        applied = set()
    except psycopg.Error as error:
        raise database_error(error, "read the applied migrations") from None
    return sorted(wanted - applied)


async def connect_temporal(settings: Settings) -> Client:
    """A client for the configured server; with an API key (Temporal Cloud) over TLS."""
    api_key = settings.temporal_api_key.strip() or None
    try:
        return await Client.connect(
            settings.temporal_address.strip(),
            namespace=settings.temporal_namespace.strip(),
            api_key=api_key,
            tls=api_key is not None,
            data_converter=pydantic_data_converter,
        )
    except RuntimeError as error:  # what the SDK raises when the first connection fails
        raise TransientError(f"no connection to Temporal at TEMPORAL_ADDRESS: {error}") from None


# --------------------------------------------------------------------------- schedule


def poll_schedule(settings: Settings) -> Schedule:
    """One poll per interval, never two at a time: a poll that is due meanwhile is skipped."""
    return Schedule(
        action=ScheduleActionStartWorkflow(
            POLL_WORKFLOW,
            id=POLL_SCHEDULE_ID,
            task_queue=settings.temporal_task_queue,
            execution_timeout=_POLL_TIMEOUT,
        ),
        spec=ScheduleSpec(
            intervals=[
                ScheduleIntervalSpec(every=timedelta(seconds=settings.poll_interval_seconds))
            ]
        ),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP, catchup_window=_CATCHUP_WINDOW),
    )


async def ensure_schedule(client: Client, settings: Settings) -> None:
    """Create the poll schedule, or bring an existing one up to date. Safe when several
    workers start at once; a schedule an operator paused stays paused."""
    wanted = poll_schedule(settings)

    def update(current: ScheduleUpdateInput) -> ScheduleUpdate | None:
        stored = current.description.schedule
        if _what_matters(stored) == _what_matters(wanted):
            return None
        return ScheduleUpdate(schedule=replace(wanted, state=stored.state))

    try:
        try:
            await client.create_schedule(POLL_SCHEDULE_ID, wanted, trigger_immediately=True)
        except ScheduleAlreadyRunningError:
            await client.get_schedule_handle(POLL_SCHEDULE_ID).update(update)
    except RPCError as error:
        raise TransientError(f"the poll schedule cannot be set: {error.status.name}") from None


def _what_matters(schedule: Schedule) -> tuple[object, ...]:
    """What the settings and this version decide; the server fills in other fields."""
    action = schedule.action
    assert isinstance(action, ScheduleActionStartWorkflow)
    return (
        action.workflow,
        action.task_queue,
        action.execution_timeout,
        [interval.every for interval in schedule.spec.intervals],
        schedule.policy.overlap,
        schedule.policy.catchup_window,
    )


# --------------------------------------------------------------------------- metrics


class Counters:
    """What this process counts itself. They exist before the dependencies, which report
    failovers and circuit changes to them, at any log level."""

    def __init__(self) -> None:
        self._registry = registry = CollectorRegistry(auto_describe=True)
        self.polls = Counter(
            "assistant_polls", "Finished polls of the inbox.", ["outcome"], registry=registry
        )
        self.activity_failures = Counter(
            "assistant_activity_failures",
            "Failed attempts of activities; most are retried.",
            ["activity"],
            registry=registry,
        )
        self.failovers = Counter(
            "assistant_model_failovers",
            "Model calls handed to the fallback model.",
            registry=registry,
        )
        self.circuit_changes = Counter(
            "assistant_circuit_changes",
            "Changes of a circuit breaker caused by this process, by the new state.",
            ["dependency", "state", "reason"],
            registry=registry,
        )

    def polled(self, summary: PollSummary) -> None:
        self.polls.labels(outcome=summary.outcome.value).inc()

    def failed_over(self, _reason: str) -> None:
        self.failovers.inc()

    def circuit_changed(
        self, name: str, _old: CircuitState, new: CircuitState, reason: TransitionReason
    ) -> None:
        self.circuit_changes.labels(dependency=name, state=new.value, reason=reason.value).inc()

    def exposition(self) -> bytes:
        return generate_latest(self._registry)


class Metrics:
    """The gauges are read from the database and so the same in every worker; the counters
    are of this process."""

    def __init__(
        self,
        store: StateReader,
        breakers: BreakerStore,
        counters: Counters | None = None,
        *,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._store, self._breakers, self._clock = store, breakers, clock
        self._counters = counters or Counters()
        self._stored = MetricsCache(self._read_stored, clock)
        self._registry = CollectorRegistry(auto_describe=True)
        self._database_up = Gauge(
            "assistant_database_up",
            "1 when the last read for these metrics worked; else the other gauges are absent.",
            registry=self._registry,
        )

    async def exposition(self) -> bytes:
        try:
            stored = await self._stored.get()
        except (TransientError, PermanentError):
            stored = b""
        self._database_up.set(1 if stored else 0)
        return stored + generate_latest(self._registry) + self._counters.exposition()

    async def _read_stored(self) -> bytes:
        entries = await self._store.list_audit(limit=WINDOW)
        pending = await self._store.list_approvals(ApprovalStatus.PENDING)
        recent = await self._store.list_approvals(limit=WINDOW)
        circuits = await self._breakers.snapshot()
        totals = summarize(entries)

        registry = CollectorRegistry(auto_describe=True)
        actions = Gauge(
            "assistant_actions",
            f"Actions of the last {WINDOW} emails, by type and status.",
            ["type", "status"],
            registry=registry,
        )
        for (kind, status), count in Tally(
            (action.type.value, action.status.value) for e in entries for action in e.actions
        ).items():
            actions.labels(type=kind, status=status).set(count)
        calls = Gauge(
            "assistant_model_calls",
            f"Model calls for the last {WINDOW} emails, by provider and model.",
            ["provider", "model"],
            registry=registry,
        )
        for row in totals.usage:
            calls.labels(provider=row.provider, model=row.model).set(row.calls)
        approvals = Gauge(
            "assistant_approvals",
            f"The last {WINDOW} approval requests, by status.",
            ["status"],
            registry=registry,
        )
        by_status = Tally(request.status for request in recent)
        for approval_status in ApprovalStatus:
            approvals.labels(status=approval_status.value).set(by_status[approval_status])
        now = self._clock()
        ages = [(now - request.created_at).total_seconds() for request in pending]
        Gauge(
            "assistant_oldest_pending_approval_age_seconds",
            "How long the oldest approval request has been waiting; 0 when none is.",
            registry=registry,
        ).set(max(ages, default=0))
        states = Gauge(
            "assistant_circuit_state",
            "1 for the current state of each circuit breaker.",
            ["dependency", "state"],
            registry=registry,
        )
        for name in CIRCUITS:
            current = _effective_state(circuits.get(name))
            for state in CircuitState:
                states.labels(dependency=name, state=state.value).set(state is current)
        return render_metrics(totals, len(pending)) + generate_latest(registry)


def _effective_state(status: BreakerStatus | None) -> CircuitState:
    """What a call would meet: an operator's setting wins over the stored state."""
    if status is None:  # never used
        return CircuitState.CLOSED
    match status.mode:
        case BreakerMode.FORCED_OPEN:
            return CircuitState.OPEN
        case BreakerMode.FORCED_CLOSED:
            return CircuitState.CLOSED
        case _:
            return status.state


class _CountFailures(Interceptor):
    """Counts the failed attempts of every activity."""

    def __init__(self, counters: Counters) -> None:
        self._counters = counters

    def intercept_activity(self, next: ActivityInboundInterceptor) -> ActivityInboundInterceptor:
        failures = self._counters.activity_failures

        class Counting(ActivityInboundInterceptor):
            async def execute_activity(self, input: ExecuteActivityInput) -> Any:
                try:
                    return await self.next.execute_activity(input)
                except Exception:
                    failures.labels(activity=activity.info().activity_type).inc()
                    raise

        return Counting(next)


def metrics_app(metrics: Metrics, settings: Settings) -> Starlette:
    """``/metrics`` and ``/healthz``. There is no login: like the dashboard it answers only to
    expected host names, and to its own address, by which a scraper finds scaled workers."""
    names = settings.dashboard_hosts() | {"worker"}

    def allowed(scope: Scope) -> frozenset[str]:
        server = scope.get("server")
        return names | {server[0]} if server else names

    async def exposition(_: Request) -> Response:
        return Response(await metrics.exposition(), media_type=CONTENT_TYPE_LATEST)

    async def health(_: Request) -> Response:
        return PlainTextResponse("ok")

    return Starlette(
        routes=[Route("/metrics", exposition), Route("/healthz", health)],
        middleware=[Middleware(AllowedHosts, allowed=allowed)],
    )


class _Server(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        """The worker handles the signals: its activities finish before this server stops."""
        yield


@asynccontextmanager
async def http_server(app: Starlette, port: int) -> AsyncIterator[int]:
    """Serve ``app`` on every interface; the port it got."""
    try:
        listener = socket.create_server(("", port))
    except OSError as error:
        raise PermanentError(f"METRICS_PORT {port} cannot be used: {error.strerror}") from None
    config = uvicorn.Config(
        app, log_config=None, access_log=False, lifespan="off", timeout_graceful_shutdown=2
    )
    server = _Server(config)
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        yield listener.getsockname()[1]
    finally:
        server.should_exit = True
        await serving
        listener.close()


# --------------------------------------------------------------------------- running


def concurrent_activities(settings: Settings) -> int:
    bridge = settings.llm_provider is LLMProvider.BRIDGE
    return _BRIDGE_CONCURRENT_ACTIVITIES if bridge else MAX_CONCURRENT_ACTIVITIES


async def run(settings: Settings, stop: asyncio.Event) -> None:
    """Everything the process does, until ``stop`` is set."""
    counters = Counters()
    opened = connections(
        settings, on_circuit_change=counters.circuit_changed, on_failover=counters.failed_over
    )
    async with opened as c:
        missing = await pending_migrations(c.pool)
        if missing:
            raise PermanentError(f"the database misses {', '.join(missing)}: {_MIGRATE_HINT}")
        if weak := weak_secrets(settings):
            text = json.dumps({"event": "weak_secrets", "variables": weak, "problem": _WEAK_HINT})
            logger.warning(text)
        await retry_repaired_endpoints(c.breaker_store)
        client = await connect_temporal(settings)
        await ensure_schedule(client, settings)
        await serve(c.deps, c.breaker_store, client, stop, counters)


async def retry_repaired_endpoints(store: BreakerStore) -> None:
    """A rejected key or sign-in blocks its service for minutes, also after it was repaired. A
    restart is how an operator says "repaired", so the next call may try at once."""
    now = _utc_now()
    for name in await store.snapshot():
        if await store.end_endpoint_error_wait(name, now=now):
            _log("circuit_due_after_restart", dependency=name)


async def serve(
    deps: Deps,
    breaker_store: BreakerStore,
    client: Client,
    stop: asyncio.Event,
    counters: Counters | None = None,
) -> None:
    """Run the workflows and activities, and the metrics endpoint, until ``stop`` is set. Then
    take no new work and let the running activities finish within ``GRACEFUL_STOP``."""
    settings = deps.settings
    counters = counters or Counters()
    metrics = Metrics(deps.store, breaker_store, counters, clock=deps.clock)
    worker = Worker(
        client,
        task_queue=settings.temporal_task_queue,
        workflows=[EmailWorkflow, PollInboxWorkflow],
        activities=[
            *Activities(deps).all(),
            *PollerActivities(deps, on_poll=counters.polled).all(),
        ],
        interceptors=[_CountFailures(counters)],
        max_concurrent_activities=concurrent_activities(settings),
        graceful_shutdown_timeout=GRACEFUL_STOP,
    )
    server = http_server(metrics_app(metrics, settings), settings.metrics_port)
    async with server as port, worker:
        _log(
            "worker_started",
            task_queue=settings.temporal_task_queue,
            poll_interval_seconds=settings.poll_interval_seconds,
            model_provider=settings.llm_provider.value,
            metrics_port=port,
        )
        await stop.wait()
        _log("worker_stopping")
    _log("worker_stopped")


@contextmanager
def stop_on_signal(stop: asyncio.Event) -> Iterator[None]:
    """Set ``stop`` on SIGTERM and SIGINT, instead of ending the process at once."""
    loop, signals = asyncio.get_running_loop(), (signal.SIGTERM, signal.SIGINT)
    for number in signals:
        loop.add_signal_handler(number, stop.set)
    try:
        yield
    finally:
        for number in signals:
            loop.remove_signal_handler(number)


# --------------------------------------------------------------------------- --check


class _Warning(Exception):
    """The check passed, but a person should look at this."""


class _CheckReport:
    """Writes the lines of ``--check``, without secrets, and keeps whether all have passed."""

    def __init__(self, settings: Settings, write: Callable[[str], None]) -> None:
        self._redact = JsonFormatter(secret_values(settings)).redact
        self._write = write
        self.passed = True

    def line(self, status: str, name: str, detail: str) -> None:
        self.passed = self.passed and status in ("ok", "warning")
        self._write(self._redact(f"{status:<8} {name}: {detail}"))

    async def run(self, name: str, work: Awaitable[str]) -> None:
        """One line for ``work``: its result, or why it failed."""
        try:
            self.line("ok", name, await work)
        except _Warning as warning:
            self.line("warning", name, str(warning))
        except (PermanentError, TransientError) as error:
            self.line("FAILED", name, str(error))
        except Exception as error:  # its text may hold anything
            self.line("FAILED", name, f"unexpected {type(error).__name__}")

    def configuration(self, settings: Settings) -> None:
        self.line("ok", "configuration", f"model provider {settings.llm_provider.value}")
        if weak := weak_secrets(settings):
            self.line("warning", "secrets", f"{', '.join(weak)}: {_WEAK_HINT}")


async def check(settings: Settings, *, llm: bool, report: Callable[[str], None]) -> bool:
    """Test the configuration and every connection, one reported line each; whether all of
    them work. Reads only. The model costs money, so it is asked only with ``llm``."""
    lines = _CheckReport(settings, report)
    try:
        async with connections(settings) as c:
            lines.configuration(settings)
            await lines.run("database", _check_database(c.pool))
            await lines.run("temporal", check_temporal(settings))
            await lines.run("gmail", _check_gmail(c.deps))
            await lines.run("calendar", _check_calendar(settings, c.breakers))
            if llm:
                await _check_models(settings, c.breakers, lines)
    except PermanentError as error:
        lines.line("FAILED", "configuration", str(error))
    except TransientError as error:
        lines.configuration(settings)
        lines.line("FAILED", "database", str(error))
        await lines.run("temporal", check_temporal(settings))
        for name in ("gmail", "calendar", *(["model"] if llm else [])):
            lines.line("skipped", name, "needs the database")
    return lines.passed


async def _check_database(pool: Pool) -> str:
    missing = await pending_migrations(pool)
    if missing:
        raise PermanentError(f"not applied: {', '.join(missing)}; {_MIGRATE_HINT}")
    return "all migrations applied"


async def check_temporal(settings: Settings) -> str:
    """Connect and read the namespace; the detail for the line of ``--check``."""
    client = await connect_temporal(settings)
    request = DescribeNamespaceRequest(namespace=client.namespace)
    try:
        await client.workflow_service.describe_namespace(request, timeout=_RPC_TIMEOUT)
    except RPCError as error:
        raise PermanentError(
            f"TEMPORAL_NAMESPACE {client.namespace} cannot be read: {error.status.name}"
        ) from None
    return f"namespace {client.namespace}"


async def _check_gmail(deps: Deps) -> str:
    if await deps.gmail.get_profile_address() != deps.settings.gmail_address:
        raise PermanentError("the refresh token belongs to another account than GMAIL_ADDRESS")
    return "the profile is GMAIL_ADDRESS"


async def _check_calendar(settings: Settings, breakers: Breakers) -> str:
    zone = await read_calendar_zone(settings, breakers)
    if zone is not None and zone != settings.manager_timezone:
        raise _Warning(
            f"readable, but its time zone is {zone} and MANAGER_TIMEZONE is "
            f"{settings.manager_timezone}; meetings are proposed in the latter"
        )
    return f"readable, time zone {zone or 'not given'}"


async def read_calendar_zone(settings: Settings, breakers: Breakers) -> str | None:
    """The time zone set in the calendar, or None when Google names none."""
    calendar = CalendarAdapter(
        build_calendar_service(settings), calendar_id=settings.google_calendar_id
    )
    return await breakers[CALENDAR].call(calendar.calendar_timezone)


async def _check_models(settings: Settings, breakers: Breakers, lines: _CheckReport) -> None:
    """Each endpoint by itself, so that a broken fallback is found before it is needed."""
    if settings.llm_provider is LLMProvider.BRIDGE:
        await lines.run("model", _refuse_bridge())
        return
    await lines.run("model", _ask(settings, breakers, LLM))
    fallback = settings.fallback_llm()
    if fallback is not None:
        await lines.run("fallback model", _ask(fallback, breakers, LLM_FALLBACK))


async def _refuse_bridge() -> str:
    raise PermanentError("--llm cannot ask the development bridge: its answers are typed by hand")


async def _ask(settings: Settings, breakers: Breakers, name: str) -> str:
    request = LLMRequest(
        purpose="check",
        system="Answer with the requested JSON.",
        user="Set ok to true.",
        schema_name="check",
        json_schema={
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
            "additionalProperties": False,
        },
        prompt_version="check",
    )
    usage = (await GuardedLLM(build_llm_client(settings), breakers[name]).complete(request)).usage
    return f"{usage.provider} {usage.model} answered in {usage.latency_ms} ms"


# --------------------------------------------------------------------------- command line


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m assistant.worker", description="The worker.")
    parser.add_argument("--check", action="store_true", help="test the set-up and exit")
    parser.add_argument(
        "--llm", action="store_true", help="with --check: also ask the model (costs a little)"
    )
    args = parser.parse_args(argv)
    if args.llm and not args.check:
        parser.error("--llm only works with --check")
    try:
        settings = load_settings()
        configure_logging(settings, stream=sys.stderr if args.check else sys.stdout)
    except PermanentError as error:
        text = f"{'FAILED':<8} configuration: {error}"
        print(text, file=sys.stdout if args.check else sys.stderr)
        return 1
    if args.check:
        return 0 if asyncio.run(check(settings, llm=args.llm, report=print)) else 1
    return asyncio.run(_run_until_stopped(settings))


async def _run_until_stopped(settings: Settings) -> int:
    stop = asyncio.Event()
    with stop_on_signal(stop):
        try:
            await run(settings, stop)
        except (PermanentError, TransientError) as error:
            logger.critical(json.dumps({"event": "worker_failed", "error": str(error)}))
            return 1
        except Exception:
            logger.critical(json.dumps({"event": "worker_failed"}), exc_info=True)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
