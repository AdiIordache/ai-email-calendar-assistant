"""The rows of the overview's "Connections" table: one per circuit breaker."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from assistant.breakers import (
    CALENDAR,
    GMAIL,
    LLM,
    LLM_FALLBACK,
    BreakerMode,
    BreakerStatus,
    CircuitState,
)

_KNOWN = (GMAIL, CALENDAR, LLM, LLM_FALLBACK)
_TONES = {CircuitState.CLOSED: "ok", CircuitState.OPEN: "bad", CircuitState.HALF_OPEN: "wait"}


@dataclass(frozen=True)
class Connection:
    """One row of the table, in words the template shows as they are."""

    name: str
    state: str
    tone: str
    since: datetime | None = None
    reason: str | None = None
    retry_at: datetime | None = None
    trial: bool = False  # the next call, or one in flight, decides


def connections(stored: Mapping[str, BreakerStatus] | None) -> list[Connection]:
    """The known breakers, then any other stored one; ``None``: the states are unknown."""
    if stored is None:
        return [Connection(name, "unknown", "muted") for name in _KNOWN]
    names = [*_KNOWN, *sorted(set(stored) - set(_KNOWN))]
    return [_connection(name, stored.get(name)) for name in names]


def _connection(name: str, status: BreakerStatus | None) -> Connection:
    if status is None:  # never used
        return Connection(name, "closed", _TONES[CircuitState.CLOSED])
    if status.mode is not BreakerMode.AUTO:
        mode = status.mode.value.replace("_", " ")
        return Connection(name, mode, "attention", reason="set by an operator")
    return Connection(
        name,
        status.state.value.replace("_", " "),
        _TONES[status.state],
        since=status.opened_at,
        reason=status.open_reason,
        retry_at=status.open_until if status.state is CircuitState.OPEN else None,
        trial=status.state is CircuitState.HALF_OPEN,
    )
