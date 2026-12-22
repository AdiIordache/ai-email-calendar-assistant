"""``--check``: tests the configuration and every connection, and changes nothing."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta

from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
from temporalio.service import RPCError

from assistant.config import LLMProvider, Settings
from assistant.domain.models import LLMRequest
from assistant.google.auth import build_calendar_service
from assistant.google.calendar import CalendarAdapter
from assistant.llm.factory import build_llm_client
from assistant.logging_setup import JsonFormatter, secret_values, weak_secrets
from assistant.ports import PermanentError, TransientError
from assistant.resilience.circuit import Breakers
from assistant.resilience.guarded import GuardedLLM
from assistant.resilience.rules import CALENDAR, LLM, LLM_FALLBACK
from assistant.store.postgres import Pool
from assistant.worker.connections import (
    MIGRATE_HINT,
    connect_temporal,
    connections,
    pending_migrations,
)
from assistant.worker.search_attributes import tagging_problem
from assistant.worker.settings import WEAK_VALUE_HINT
from assistant.workflows.deps import Deps

_RPC_TIMEOUT = timedelta(seconds=10)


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
            self.line("warning", "secrets", f"{', '.join(weak)}: {WEAK_VALUE_HINT}")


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
        raise PermanentError(f"not applied: {', '.join(missing)}; {MIGRATE_HINT}")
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
    problem = await tagging_problem(client)
    if problem is not None:
        raise _Warning(
            f"namespace {client.namespace}; runs get no search attributes to filter by: {problem}"
        )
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
