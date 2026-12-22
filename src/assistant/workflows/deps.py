"""What the activities need from the outside world, passed in as one object."""

from __future__ import annotations

import json
import logging
import random
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial

from temporalio import activity

from assistant.config import Settings
from assistant.google.auth import build_calendar_service, build_gmail_service
from assistant.google.calendar import CalendarAdapter
from assistant.google.gmail import GmailAdapter
from assistant.llm.factory import build_llm_client
from assistant.mail.parse import parse_rfc822
from assistant.ports import CalendarPort, GmailPort, LLMClient, PermanentError, Store
from assistant.resilience.circuit import OnChange
from assistant.resilience.guarded import GuardedCalendar, GuardedGmail
from assistant.resilience.retries import activity_retry_policy
from assistant.resilience.rules import CALENDAR, GMAIL, CircuitState, TransitionReason
from assistant.store.breakers import MemoryBreakerStore, PostgresBreakerStore
from assistant.store.postgres import PostgresStore, create_pool
from assistant.wiring import build_breakers, build_resilient_llm

logger = logging.getLogger(__name__)

RETRY_JITTER_SECONDS = 10.0


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _retry_jitter() -> float:
    """Spreads the retries of many runs that wait for the same circuit."""
    return random.uniform(0.0, RETRY_JITTER_SECONDS)  # noqa: S311 (not a secret)


@dataclass(frozen=True)
class Deps:
    """The ports (guarded by circuit breakers in production, fakes in tests), the settings
    and the two sources of non-determinism an activity may use."""

    gmail: GmailPort
    calendar: CalendarPort
    llm: LLMClient
    store: Store
    settings: Settings
    clock: Callable[[], datetime] = _utc_now
    jitter: Callable[[], float] = _retry_jitter


@asynccontextmanager
async def build_deps(
    settings: Settings,
    *,
    on_circuit_change: OnChange | None = None,
    on_failover: Callable[[str], None] | None = None,
) -> AsyncIterator[Deps]:
    """The production dependencies: Gmail and Calendar behind their circuit breakers, the
    model with failover, and the PostgreSQL store, whose pool closes with the context.

    A configuration error is raised here, naming the variable, before the database is
    opened, so the worker stops at start-up and not at the first email.

    ``on_circuit_change(breaker, old, new, reason)`` and ``on_failover(reason)`` hear every
    change of a circuit and every failover, next to the log line and whatever the log level.
    They are called inside a step: they should only count. An error in one breaks no call.
    """
    _check(settings)

    def circuit_changed(
        name: str, old: CircuitState, new: CircuitState, reason: TransitionReason
    ) -> None:
        log_transition(name, old, new, reason)
        if on_circuit_change is not None:
            on_circuit_change(name, old, new, reason)

    def failed_over(reason: str) -> None:
        _log_failover(reason)
        if on_failover is not None:
            on_failover(reason)

    gmail = GmailAdapter(build_gmail_service(settings), parser=parse_rfc822)
    calendar = CalendarAdapter(
        build_calendar_service(settings), calendar_id=settings.google_calendar_id
    )
    # The development bridge heartbeats while it waits for a hand-written answer.
    build_model = partial(build_llm_client, on_wait=activity.heartbeat)
    build_resilient_llm(settings, MemoryBreakerStore(), build=build_model)  # only a check
    pool = await create_pool(settings.database_url)
    try:
        breaker_store = PostgresBreakerStore(pool)
        breakers = build_breakers(settings, breaker_store, on_change=circuit_changed)
        yield Deps(
            gmail=GuardedGmail(gmail, breakers[GMAIL]),
            calendar=GuardedCalendar(calendar, breakers[CALENDAR]),
            llm=build_resilient_llm(
                settings,
                breaker_store,
                build=build_model,
                on_change=circuit_changed,
                on_failover=failed_over,
            ),
            store=PostgresStore(pool),
            settings=settings,
        )
    finally:
        await pool.close()


def log_transition(
    name: str, old: CircuitState, new: CircuitState, reason: TransitionReason
) -> None:
    """One line per change of a circuit, wherever it was caused.

    An error when only a person can close the circuit again (a rejected key, an exhausted
    quota); a warning otherwise.
    """
    line = {
        "event": "circuit_changed",
        "old": old,
        "new": new,
        "reason": reason,
        "dependency": name,
    }
    level = logging.ERROR if reason is TransitionReason.ENDPOINT_ERROR else logging.WARNING
    logger.log(level, json.dumps(line))


def _log_failover(reason: str) -> None:
    """One line per call that went to the fallback model."""
    logger.warning(json.dumps({"event": "model_failover", "reason": reason}))


def _check(settings: Settings) -> None:
    """The settings no adapter checks when it is built."""
    if "@" not in settings.gmail_address:
        raise PermanentError("GMAIL_ADDRESS must be the address of the monitored inbox")
    activity_retry_policy(settings)  # raises for unusable RETRY_* values
    if not settings.approval_expiry_hours > 0:
        raise PermanentError("APPROVAL_EXPIRY_HOURS must be positive")
