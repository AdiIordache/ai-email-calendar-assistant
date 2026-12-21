"""What the activities need from the outside world, passed in as one object."""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from assistant.config import Settings
from assistant.ports import CalendarPort, GmailPort, LLMClient, Store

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
