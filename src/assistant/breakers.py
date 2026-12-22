"""The rules of the circuit breakers: their states and what changes them (docs/resilience.md).

Pure functions over the stored state of one breaker: no clock, no database, no SDK, so the
dashboard can read the states cheaply. The two stores that keep the state (``BreakerStore``) are
in ``assistant.store.breakers``, the breaker that guards the calls is in ``assistant.resilience``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol

from assistant.config import Settings

# A wait the server asks for (Retry-After) is honoured up to this long.
SERVER_WAIT_CAP_SECONDS = 3600.0
# A trial may hold its lease this long beyond the call timeout before it is presumed crashed.
TRIAL_LEASE_MARGIN_SECONDS = 75.0
# The guarded dependencies: the names of the breakers.
GMAIL, CALENDAR, LLM, LLM_FALLBACK = "gmail", "calendar", "llm", "llm_fallback"
# All of them, in the order the metrics and the dashboard show them.
CIRCUITS = (GMAIL, CALENDAR, LLM, LLM_FALLBACK)

FORCED_OPEN_REASON = "forced open by an operator"
# How the reason of a circuit opened by an endpoint error starts; what a person has to repair
# may follow.
ENDPOINT_UNAVAILABLE = "endpoint unavailable"


def require(condition: bool, message: str) -> None:
    """``ValueError`` with ``message`` unless the condition holds."""
    if not condition:
        raise ValueError(message)


def is_positive(value: float) -> bool:
    return math.isfinite(value) and value > 0


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class BreakerMode(StrEnum):
    """Who decides: the breaker (``auto``), or an operator by SQL (docs/resilience.md)."""

    AUTO = "auto"
    FORCED_OPEN = "forced_open"  # refuse every call
    FORCED_CLOSED = "forced_closed"  # admit every call, record nothing


class FailureKind(StrEnum):
    """How a failed call acts on the circuit."""

    TRANSIENT = "transient"  # counts toward the threshold
    ENDPOINT_ERROR = "endpoint_error"  # opens at once, for the long period
    SERVER_WAIT = "server_wait"  # the server named a wait: no calls before it, not counted


class TransitionReason(StrEnum):
    THRESHOLD = "threshold"
    ENDPOINT_ERROR = "endpoint_error"
    TRIAL_FAILED = "trial_failed"
    RETRY_AFTER = "retry_after"
    TRIAL_STARTED = "trial_started"
    TRIAL_SUCCEEDED = "trial_succeeded"


@dataclass(frozen=True, slots=True)
class BreakerPolicy:
    """The numbers one breaker works with (see docs/resilience.md for their meaning)."""

    failure_threshold: int
    failure_window_seconds: float
    reset_seconds: float
    reset_max_seconds: float
    endpoint_error_reset_seconds: float
    trial_timeout_seconds: float

    def __post_init__(self) -> None:
        require(self.failure_threshold >= 1, "CIRCUIT_FAILURE_THRESHOLD must be at least 1")
        require(
            is_positive(self.failure_window_seconds),
            "CIRCUIT_FAILURE_WINDOW_SECONDS must be positive",
        )
        require(is_positive(self.reset_seconds), "CIRCUIT_RESET_SECONDS must be positive")
        require(
            is_positive(self.reset_max_seconds) and self.reset_max_seconds >= self.reset_seconds,
            "CIRCUIT_RESET_MAX_SECONDS must be at least CIRCUIT_RESET_SECONDS",
        )
        require(
            is_positive(self.endpoint_error_reset_seconds),
            "CIRCUIT_ENDPOINT_ERROR_RESET_SECONDS must be positive",
        )
        require(
            is_positive(self.trial_timeout_seconds),
            "the trial lease (trial_timeout_seconds) must be positive",
        )

    @classmethod
    def from_settings(cls, settings: Settings, *, call_timeout_seconds: float) -> BreakerPolicy:
        """The configured policy for a dependency whose calls time out after the given time."""
        return cls(
            failure_threshold=settings.circuit_failure_threshold,
            failure_window_seconds=settings.circuit_failure_window_seconds,
            reset_seconds=settings.circuit_reset_seconds,
            reset_max_seconds=settings.circuit_reset_max_seconds,
            endpoint_error_reset_seconds=settings.circuit_endpoint_error_reset_seconds,
            trial_timeout_seconds=TRIAL_LEASE_MARGIN_SECONDS + call_timeout_seconds,
        )


@dataclass(frozen=True, slots=True)
class Transition:
    """A state change, reported once: by the call whose store operation made it."""

    old: CircuitState
    new: CircuitState
    reason: TransitionReason


@dataclass(frozen=True, slots=True)
class Admission:
    """The store's answer to a caller asking to make a call.

    ``trial_started_at`` is the lease a trial holds (None unless ``is_trial``); a cancelled
    trial gives back exactly that lease. ``retry_after_seconds`` is 0 when admitted, else the
    time until the next trial can start: the end of the open period while open, the end of
    the trial's lease while half-open (the trial usually finishes sooner), the first open
    period while forced open. ``reason`` says why the circuit is open, None when admitted.
    """

    admitted: bool
    is_trial: bool
    state: CircuitState
    retry_after_seconds: float
    trial_started_at: datetime | None = None
    transition: Transition | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class BreakerStatus:
    """One breaker's stored state: a row of ``circuit_breakers``."""

    state: CircuitState
    mode: BreakerMode
    consecutive_failures: int
    last_failure_at: datetime | None
    opened_at: datetime | None
    open_until: datetime | None  # no trial before this
    open_seconds: float | None  # the current open period; doubles on each failed trial
    trial_started_at: datetime | None
    updated_at: datetime
    open_reason: str | None = None  # why it opened, in our own words; None while closed


class BreakerStore(Protocol):
    """Where the breakers keep their state. Each operation is atomic across processes.

    A breaker without a stored state is closed; any operation creates its row. Times are
    the callers' (``now``), never the database's, and must be timezone-aware. A result
    carries the lease its call was admitted with (``trial_started_at``, None for an ordinary
    call), so one from a lease that was taken over is ignored. The record operations return
    the transition they made, if any.
    """

    async def admit(self, name: str, *, now: datetime, policy: BreakerPolicy) -> Admission:
        """Admit or refuse one call; may move open to half-open and hand out the trial lease."""
        ...

    async def record_success(
        self, name: str, *, now: datetime, trial_started_at: datetime | None
    ) -> Transition | None:
        """A call succeeded (or the service answered at all)."""
        ...

    async def record_failure(
        self,
        name: str,
        *,
        now: datetime,
        policy: BreakerPolicy,
        trial_started_at: datetime | None,
        kind: FailureKind = FailureKind.TRANSIENT,
        wait_seconds: float = 0.0,
        reason: str | None = None,
    ) -> Transition | None:
        """A call failed; ``wait_seconds`` is a server-stated wait, ``reason`` what an endpoint
        error means in our own words (stored and shown, so never provider text)."""
        ...

    async def release_trial(self, name: str, *, now: datetime, trial_started_at: datetime) -> None:
        """A trial ended without a verdict: give its lease back if it still holds it."""
        ...

    async def end_endpoint_error_wait(self, name: str, *, now: datetime) -> bool:
        """An operator may have repaired the key or the sign-in: a circuit open for an endpoint
        error is due for its trial at once. Any other circuit is left alone (False)."""
        ...

    async def snapshot(self) -> dict[str, BreakerStatus]:
        """Every stored breaker by name, for the dashboard and the metrics."""
        ...


# The transitions, shared by both stores so they cannot behave differently. Each takes the
# current row and returns the new one (the same object when nothing changes). A result only
# counts in the state its call was admitted in: an ordinary call's while closed, a trial's
# while it holds the lease. A late result from an earlier state or lease changes nothing, and
# nothing is recorded while an operator forces a mode.
#
# The times are other workers' clocks. One that runs far ahead must not block the rest: an
# opening from the future counts from the first caller that meets it, and a lease from the
# future by its own length or more is void.


def new_row(now: datetime) -> BreakerStatus:
    """A breaker nobody has used yet: closed."""
    return BreakerStatus(
        state=CircuitState.CLOSED,
        mode=BreakerMode.AUTO,
        consecutive_failures=0,
        last_failure_at=None,
        opened_at=None,
        open_until=None,
        open_seconds=None,
        trial_started_at=None,
        updated_at=now,
    )


def admit(
    current: BreakerStatus, now: datetime, policy: BreakerPolicy
) -> tuple[BreakerStatus, Admission]:
    """A caller asks to make a call; it may be let through as the trial."""
    if current.mode is BreakerMode.FORCED_OPEN:
        return current, _refused(CircuitState.OPEN, policy.reset_seconds, FORCED_OPEN_REASON)
    if current.mode is BreakerMode.FORCED_CLOSED or current.state is CircuitState.CLOSED:
        return current, Admission(True, False, CircuitState.CLOSED, 0.0)
    if current.state is CircuitState.OPEN:
        current = _anchored(current, now)
        if current.open_until is not None and now < current.open_until:
            left = (current.open_until - now).total_seconds()
            return current, _refused(current.state, left, current.open_reason)
    elif current.trial_started_at is not None:
        held = (now - current.trial_started_at).total_seconds()
        lease = policy.trial_timeout_seconds
        if abs(held) < lease:
            return current, _refused(current.state, min(lease - held, lease), current.open_reason)
    trial = replace(current, state=CircuitState.HALF_OPEN, trial_started_at=now, updated_at=now)
    started = None
    if current.state is CircuitState.OPEN:
        started = Transition(
            CircuitState.OPEN, CircuitState.HALF_OPEN, TransitionReason.TRIAL_STARTED
        )
    return trial, Admission(
        True, True, CircuitState.HALF_OPEN, 0.0, trial_started_at=now, transition=started
    )


def _refused(state: CircuitState, retry_after_seconds: float, reason: str | None) -> Admission:
    return Admission(False, False, state, retry_after_seconds, reason=reason)


def _anchored(current: BreakerStatus, now: datetime) -> BreakerStatus:
    """An open row whose opening lies in the future, moved to ``now`` with the same period."""
    if current.opened_at is None or current.open_until is None or current.opened_at <= now:
        return current
    period = current.open_until - current.opened_at
    return replace(current, opened_at=now, open_until=now + period, updated_at=now)


def _counts(current: BreakerStatus, trial_started_at: datetime | None) -> bool:
    """Whether a result still counts: see the rule above."""
    if current.mode is not BreakerMode.AUTO:
        return False
    if trial_started_at is None:
        return current.state is CircuitState.CLOSED
    return current.state is CircuitState.HALF_OPEN and current.trial_started_at == trial_started_at


def succeeded(
    current: BreakerStatus, now: datetime, trial_started_at: datetime | None
) -> tuple[BreakerStatus, Transition | None]:
    """A call got an answer; that of a trial closes the circuit."""
    if not _counts(current, trial_started_at):
        return current, None
    if trial_started_at is not None:
        closed = replace(
            current,
            state=CircuitState.CLOSED,
            consecutive_failures=0,
            opened_at=None,
            open_until=None,
            open_seconds=None,
            trial_started_at=None,
            updated_at=now,
            open_reason=None,
        )
        return closed, Transition(
            CircuitState.HALF_OPEN, CircuitState.CLOSED, TransitionReason.TRIAL_SUCCEEDED
        )
    if current.consecutive_failures:
        return replace(current, consecutive_failures=0, updated_at=now), None
    return current, None


def failed(
    current: BreakerStatus,
    now: datetime,
    policy: BreakerPolicy,
    trial_started_at: datetime | None,
    kind: FailureKind,
    wait_seconds: float,
    reason: str | None,
) -> tuple[BreakerStatus, Transition | None]:
    """A call failed (``BreakerStore.record_failure`` explains the arguments)."""
    if not _counts(current, trial_started_at):
        return current, None
    was_trial = trial_started_at is not None
    wait = clamp_wait(wait_seconds)
    doubled = _failed_trial_period(current, policy)
    if kind is FailureKind.SERVER_WAIT and wait > 0:  # not counted
        opened = _opened(
            current,
            now,
            # A failed trial backs off even when the service always asks for a short wait.
            seconds=max(wait, doubled) if was_trial else wait,
            period=doubled if was_trial else None,
            reason=f"asked to wait {wait:g} s",
            failures=current.consecutive_failures,
            last_failure_at=current.last_failure_at,
        )
        return opened, Transition(current.state, CircuitState.OPEN, TransitionReason.RETRY_AFTER)
    window = timedelta(seconds=policy.failure_window_seconds)
    in_streak = current.last_failure_at is not None and now - current.last_failure_at <= window
    failures = current.consecutive_failures + 1 if was_trial or in_streak else 1
    if kind is FailureKind.ENDPOINT_ERROR:
        period = _endpoint_error_period(current, policy)
        opened = _opened(
            current,
            now,
            seconds=max(period, wait),
            period=period,
            reason=reason or ENDPOINT_UNAVAILABLE,
            failures=failures,
            last_failure_at=now,
        )
        return opened, Transition(current.state, CircuitState.OPEN, TransitionReason.ENDPOINT_ERROR)
    in_a_row = "1 failure" if failures == 1 else f"{failures} failures in a row"
    if was_trial:
        opened = _opened(
            current,
            now,
            seconds=doubled,
            period=doubled,
            reason=in_a_row,
            failures=failures,
            last_failure_at=now,
        )
        return opened, Transition(
            CircuitState.HALF_OPEN, CircuitState.OPEN, TransitionReason.TRIAL_FAILED
        )
    if failures >= policy.failure_threshold:
        period = policy.reset_seconds
        opened = _opened(
            current,
            now,
            seconds=period,
            period=period,
            reason=in_a_row,
            failures=failures,
            last_failure_at=now,
        )
        return opened, Transition(
            CircuitState.CLOSED, CircuitState.OPEN, TransitionReason.THRESHOLD
        )
    return replace(
        current, consecutive_failures=failures, last_failure_at=now, updated_at=now
    ), None


def _failed_trial_period(current: BreakerStatus, policy: BreakerPolicy) -> float:
    """What a failed trial costs: twice the last open period, up to the maximum.

    There is no last period after a wait that the server named: then it is the first one.
    """
    if current.open_seconds is None:
        return policy.reset_seconds
    return min(2 * current.open_seconds, policy.reset_max_seconds)


def _endpoint_error_period(current: BreakerStatus, policy: BreakerPolicy) -> float:
    """The long period of an endpoint error; twice the last one, up to the maximum, after a trial.

    The long period may be configured above the maximum, which then does not shorten it.
    """
    base = policy.endpoint_error_reset_seconds
    if current.open_seconds is None:
        return base
    return min(max(2 * current.open_seconds, base), max(base, policy.reset_max_seconds))


def _opened(
    current: BreakerStatus,
    now: datetime,
    *,
    seconds: float,
    period: float | None,
    reason: str,
    failures: int,
    last_failure_at: datetime | None,
) -> BreakerStatus:
    return replace(
        current,
        state=CircuitState.OPEN,
        consecutive_failures=failures,
        last_failure_at=last_failure_at,
        opened_at=now,
        open_until=now + timedelta(seconds=seconds),
        open_seconds=period,
        trial_started_at=None,
        updated_at=now,
        open_reason=reason,
    )


def released(current: BreakerStatus, now: datetime, trial_started_at: datetime) -> BreakerStatus:
    """A trial ended without a verdict: the next caller becomes the trial."""
    if current.state is CircuitState.HALF_OPEN and current.trial_started_at == trial_started_at:
        return replace(current, trial_started_at=None, updated_at=now)
    return current


def endpoint_wait_ended(current: BreakerStatus, now: datetime) -> tuple[BreakerStatus, bool]:
    """The trial of a circuit open for an endpoint error is due now; whether that changed it."""
    if (
        current.mode is not BreakerMode.AUTO
        or current.state is not CircuitState.OPEN
        or not (current.open_reason or "").startswith(ENDPOINT_UNAVAILABLE)
        or current.open_until is None
        or current.open_until <= now
    ):
        return current, False
    return replace(current, open_until=now, updated_at=now), True


def clamp_wait(seconds: float | None) -> float:
    """A server-stated wait, at most ``SERVER_WAIT_CAP_SECONDS``; 0 when there is none."""
    if seconds is None or not seconds > 0:  # also NaN
        return 0.0
    return min(seconds, SERVER_WAIT_CAP_SECONDS)
