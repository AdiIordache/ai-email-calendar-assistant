"""Resilience for the calls to Gmail, Google Calendar and the model API (docs/resilience.md).

Three layers: Temporal retries each failed activity with exponential backoff
(``activity_retry_policy``); a circuit breaker per dependency, its state in PostgreSQL so
every worker shares it, stops a down service from being hammered; a failover model client
answers when the primary model cannot.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from temporalio.common import RetryPolicy

from assistant.breakers import (
    CALENDAR,
    ENDPOINT_UNAVAILABLE,
    GMAIL,
    LLM,
    LLM_FALLBACK,
    SERVER_WAIT_CAP_SECONDS,
    TRIAL_LEASE_MARGIN_SECONDS,
    Admission,
    BreakerMode,
    BreakerPolicy,
    BreakerStatus,
    BreakerStore,
    CircuitState,
    FailureKind,
    Transition,
    TransitionReason,
    clamp_wait,
    is_positive,
    require,
)
from assistant.config import Settings
from assistant.domain.models import (
    BusyEvent,
    CalendarEvent,
    Email,
    LLMRequest,
    LLMResponse,
    NewMessages,
    OutgoingEmail,
    SentMessage,
)
from assistant.llm.factory import build_llm_client
from assistant.ports import (
    GOOGLE_CALL_TIMEOUT_SECONDS,
    CalendarPort,
    ContentRefusedError,
    EndpointUnavailableError,
    GmailPort,
    LLMClient,
    PermanentError,
    RecentMessages,
    TransientError,
)

__all__ = [
    "CALENDAR",
    "GMAIL",
    "LLM",
    "LLM_FALLBACK",
    "SERVER_WAIT_CAP_SECONDS",
    "TRIAL_LEASE_MARGIN_SECONDS",
    "Admission",
    "BreakerMode",
    "BreakerPolicy",
    "BreakerStatus",
    "BreakerStore",
    "Breakers",
    "CircuitBreaker",
    "CircuitOpenError",
    "CircuitState",
    "FailoverLLM",
    "FailoverReason",
    "FailureKind",
    "GuardedCalendar",
    "GuardedGmail",
    "GuardedLLM",
    "OnChange",
    "Transition",
    "TransitionReason",
    "activity_retry_budget",
    "activity_retry_policy",
    "build_breakers",
    "build_resilient_llm",
    "endpoint_problem",
    "retry_schedule",
]

logger = logging.getLogger(__name__)


def __getattr__(name: str) -> Any:
    """The old address of what moved. ``workflows.deps`` still imports it from here; delete this
    function when nothing does."""
    if name in ("MemoryBreakerStore", "PostgresBreakerStore"):
        from assistant.store import breakers

        return getattr(breakers, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# A breaker whose own store fails logs at most one warning per this many seconds.
_STORE_WARNING_INTERVAL_SECONDS = 60.0

# What a guarded call can end with that means the dependency did not answer usefully. The
# adapters map SDK errors to TransientError; TimeoutError and ConnectionError are what can
# still escape from socket reads and asyncio timeouts, and mean the same.
_DEPENDENCY_FAILURES: tuple[type[Exception], ...] = (TransientError, TimeoutError, ConnectionError)

# ---------------------------------------------------------------------------- retry policy


def activity_retry_policy(settings: Settings) -> RetryPolicy:
    """Exponential backoff from the settings; a ``PermanentError`` is never retried.

    ``RETRY_MAX_ATTEMPTS`` is only a safety cap: the real limit is the time budget
    (``activity_retry_budget``), which the workflow sets as the schedule-to-close timeout.
    """
    _validate_retry_settings(settings)
    return RetryPolicy(
        initial_interval=timedelta(seconds=settings.retry_initial_seconds),
        backoff_coefficient=settings.retry_backoff_coefficient,
        maximum_interval=timedelta(seconds=settings.retry_max_interval_seconds),
        maximum_attempts=settings.retry_max_attempts,
        non_retryable_error_types=["PermanentError"],
    )


def activity_retry_budget(settings: Settings) -> timedelta:
    """How long one step may keep retrying before it gives up (schedule-to-close)."""
    _validate_retry_settings(settings)
    return timedelta(seconds=settings.retry_budget_seconds)


def retry_schedule(settings: Settings) -> list[float]:
    """The waits in seconds between attempts, until the budget or the attempt cap is reached.

    Attempts are counted as taking no time, so this is the most retries the policy allows.
    """
    _validate_retry_settings(settings)
    waits: list[float] = []
    wait, used = settings.retry_initial_seconds, 0.0
    for _ in range(settings.retry_max_attempts - 1):
        if used + wait > settings.retry_budget_seconds:
            break
        waits.append(wait)
        used += wait
        wait = min(wait * settings.retry_backoff_coefficient, settings.retry_max_interval_seconds)
    return waits


def _validate_retry_settings(settings: Settings) -> None:
    initial = settings.retry_initial_seconds
    require(is_positive(initial), "RETRY_INITIAL_SECONDS must be positive")
    coefficient = settings.retry_backoff_coefficient
    require(
        math.isfinite(coefficient) and coefficient >= 1,
        "RETRY_BACKOFF_COEFFICIENT must be at least 1",
    )
    maximum = settings.retry_max_interval_seconds
    require(
        math.isfinite(maximum) and maximum >= initial,
        "RETRY_MAX_INTERVAL_SECONDS must be at least RETRY_INITIAL_SECONDS",
    )
    require(settings.retry_max_attempts >= 1, "RETRY_MAX_ATTEMPTS must be at least 1")
    require(is_positive(settings.retry_budget_seconds), "RETRY_BUDGET_SECONDS must be positive")


# ---------------------------------------------------------------------------- circuit breaker


class CircuitOpenError(TransientError):
    """The breaker refused the call. ``retry_after_seconds``: time until the next trial.
    ``reason``: why the circuit opened, in our own words, never provider text."""

    retry_after_seconds: float

    def __init__(self, name: str, retry_after_seconds: float, *, reason: str | None = None) -> None:
        why = f" ({reason})" if reason else ""
        super().__init__(
            f"circuit breaker {name!r} refused the call{why}; "
            f"next trial in {retry_after_seconds:.1f} s",
            retry_after_seconds=retry_after_seconds,
        )
        self.name = name
        self.reason = reason


type OnChange = Callable[[str, CircuitState, CircuitState, TransitionReason], None]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class CircuitBreaker:
    """Guards the calls to one dependency, its state in a ``BreakerStore``.

    ``call`` asks the store to admit the call, refuses with ``CircuitOpenError`` when the
    circuit is open, otherwise runs it and reports the outcome (docs/resilience.md says
    what counts as what). ``on_change(name, old, new, reason)`` hears each transition this
    breaker's calls made, so across all workers every transition is reported once; it is
    for a log line or an alert and cannot break a call. When the store itself fails, the
    breaker steps aside: the call is made unguarded and nothing is recorded.
    """

    def __init__(
        self,
        name: str,
        store: BreakerStore,
        policy: BreakerPolicy,
        *,
        clock: Callable[[], datetime] = _utc_now,
        on_change: OnChange | None = None,
    ) -> None:
        require(bool(name), "a circuit breaker needs a name")
        self._name = name
        self._store = store
        self._policy = policy
        self._clock = clock
        self._on_change = on_change
        self._last_store_warning: datetime | None = None
        self._bookkeeping: set[asyncio.Task[Any]] = set()

    @property
    def name(self) -> str:
        return self._name

    @property
    def policy(self) -> BreakerPolicy:
        return self._policy

    async def call[T](self, fn: Callable[[], Awaitable[T]]) -> T:
        """The result or the error of ``fn``, or ``CircuitOpenError`` without calling it."""
        admission = await self._ask_admission()
        if admission is None:  # fail open: the breaker must not be the cause of an outage
            return await fn()
        self._report(admission.transition)
        if not admission.admitted:
            raise CircuitOpenError(
                self._name, admission.retry_after_seconds, reason=admission.reason
            )
        lease = admission.trial_started_at
        try:
            result = await fn()
        except _DEPENDENCY_FAILURES as exc:
            await self._finish(self._record_failure(exc, lease))
            raise
        except PermanentError:  # the dependency answered: the request was the problem
            await self._finish(self._record_success(lease))
            raise
        except (asyncio.CancelledError, Exception):  # says nothing about the service
            if lease is not None:
                await self._finish(self._release(lease))
            raise
        await self._finish(self._record_success(lease))
        return result

    async def _ask_admission(self) -> Admission | None:
        """The store's answer to this call, or None when the store failed."""
        now = self._now()
        admitting = self._start(self._store.admit(self._name, now=now, policy=self._policy))
        try:
            return await asyncio.shield(admitting)
        except asyncio.CancelledError:
            self._start(self._decline(admitting))
            raise
        except (TransientError, PermanentError) as exc:
            self._store_failed(now, exc)
            return None

    def _now(self) -> datetime:
        now = self._clock()
        if now.utcoffset() is None:
            raise ValueError("the circuit breaker's clock must return timezone-aware datetimes")
        return now

    async def _record_success(self, lease: datetime | None) -> None:
        now = self._now()
        try:
            transition = await self._store.record_success(
                self._name, now=now, trial_started_at=lease
            )
        except (TransientError, PermanentError) as exc:
            self._store_failed(now, exc)
            return
        self._report(transition)

    async def _record_failure(self, error: Exception, lease: datetime | None) -> None:
        now = self._now()
        kind, wait = _failure_kind(error)
        try:
            transition = await self._store.record_failure(
                self._name,
                now=now,
                policy=self._policy,
                trial_started_at=lease,
                kind=kind,
                wait_seconds=wait,
                reason=endpoint_problem(error)
                if isinstance(error, EndpointUnavailableError)
                else None,
            )
        except (TransientError, PermanentError) as exc:
            self._store_failed(now, exc)
            return
        self._report(transition)

    def _start[R](self, work: Coroutine[Any, Any, R]) -> asyncio.Task[R]:
        """Run a store operation as a task of its own, so that it can outlive the caller."""
        task = asyncio.create_task(work)
        self._bookkeeping.add(task)  # the event loop keeps only a weak reference
        task.add_done_callback(self._bookkeeping.discard)
        return task

    async def _finish(self, work: Coroutine[Any, Any, None]) -> None:
        """Await a store operation that completes even if the caller is cancelled meanwhile:
        otherwise a trial's lease would be left behind."""
        await asyncio.shield(self._start(work))

    async def _decline(self, admitting: asyncio.Task[Admission]) -> None:
        """The caller was cancelled while asking: give back the lease it may have been given."""
        try:
            admission = await admitting
        except (TransientError, PermanentError) as exc:
            self._store_failed(self._now(), exc)
            return
        self._report(admission.transition)
        if admission.trial_started_at is not None:
            await self._release(admission.trial_started_at)

    async def _release(self, lease: datetime) -> None:
        now = self._now()
        try:
            await self._store.release_trial(self._name, now=now, trial_started_at=lease)
        except (TransientError, PermanentError) as exc:
            self._store_failed(now, exc)

    def _store_failed(self, now: datetime, error: Exception) -> None:
        """One warning per breaker per minute: an outage of the store would flood the log."""
        last = self._last_store_warning
        if last is not None and now - last < timedelta(seconds=_STORE_WARNING_INTERVAL_SECONDS):
            return
        self._last_store_warning = now
        logger.warning(
            "circuit breaker %r: its state store failed, calls pass unguarded: %s",
            self._name,
            error,
        )

    def _report(self, transition: Transition | None) -> None:
        if transition is None or self._on_change is None:
            return
        try:
            self._on_change(self._name, transition.old, transition.new, transition.reason)
        except Exception:
            logger.warning("circuit breaker %r: on_change failed", self._name, exc_info=True)


def _failure_kind(error: Exception) -> tuple[FailureKind, float]:
    """How a failed call acts on the circuit, and the wait the server asked for (or 0)."""
    wait = clamp_wait(error.retry_after_seconds if isinstance(error, TransientError) else None)
    if isinstance(error, EndpointUnavailableError):
        return FailureKind.ENDPOINT_ERROR, wait
    if wait > 0:
        return FailureKind.SERVER_WAIT, wait
    return FailureKind.TRANSIENT, 0.0


# Words in our own adapters' endpoint errors, and what they mean for the person who has to
# act. Only the meaning is ever stored or shown, never the text of the error.
_ENDPOINT_PROBLEMS = (
    ("quota", "quota exhausted"),
    ("billing", "billing"),
    ("key rejected", "authentication"),
    ("oauth error", "authentication"),
    ("refresh token", "authentication"),
    ("http 401", "authentication"),
    ("deployment not found", "model or deployment not found"),
    ("access denied", "access denied"),
)


def endpoint_problem(error: EndpointUnavailableError) -> str:
    """Why an endpoint is unavailable, in a few words of our own."""
    text = str(error).lower()
    problem = next((meaning for words, meaning in _ENDPOINT_PROBLEMS if words in text), None)
    return ENDPOINT_UNAVAILABLE if problem is None else f"{ENDPOINT_UNAVAILABLE}: {problem}"


# ---------------------------------------------------------------------------- guarded ports
# Each wrapper must define every method of its protocol: one it lacks would be inherited
# from the protocol and quietly return None. A test compares them.


class GuardedGmail(GmailPort):
    """A ``GmailPort`` whose every call goes through one breaker."""

    def __init__(self, inner: GmailPort, breaker: CircuitBreaker) -> None:
        self._inner = inner
        self._breaker = breaker

    async def get_profile_address(self) -> str:
        return await self._breaker.call(self._inner.get_profile_address)

    async def list_new_messages(self, cursor: str | None) -> NewMessages:
        return await self._breaker.call(lambda: self._inner.list_new_messages(cursor))

    async def list_messages_since(self, since: datetime) -> RecentMessages:
        return await self._breaker.call(lambda: self._inner.list_messages_since(since))

    async def get_message(self, message_id: str) -> Email:
        return await self._breaker.call(lambda: self._inner.get_message(message_id))

    async def modify_labels(self, message_id: str, add: list[str], remove: list[str]) -> None:
        await self._breaker.call(lambda: self._inner.modify_labels(message_id, add, remove))

    async def send(self, mail: OutgoingEmail) -> SentMessage:
        return await self._breaker.call(lambda: self._inner.send(mail))

    async def find_sent(self, key: str, *, thread_id: str | None = None) -> SentMessage | None:
        return await self._breaker.call(lambda: self._inner.find_sent(key, thread_id=thread_id))


class GuardedCalendar(CalendarPort):
    """A ``CalendarPort`` whose every call goes through one breaker."""

    def __init__(self, inner: CalendarPort, breaker: CircuitBreaker) -> None:
        self._inner = inner
        self._breaker = breaker

    async def list_events(self, start: datetime, end: datetime) -> list[BusyEvent]:
        return await self._breaker.call(lambda: self._inner.list_events(start, end))

    async def create_event(self, event: CalendarEvent) -> str:
        return await self._breaker.call(lambda: self._inner.create_event(event))

    async def event_exists(self, event_id: str) -> bool:
        return await self._breaker.call(lambda: self._inner.event_exists(event_id))


class GuardedLLM(LLMClient):
    """An ``LLMClient`` whose every call goes through one breaker."""

    def __init__(self, inner: LLMClient, breaker: CircuitBreaker) -> None:
        self._inner = inner
        self._breaker = breaker

    async def complete(self, request: LLMRequest) -> LLMResponse:
        return await self._breaker.call(lambda: self._inner.complete(request))


# ---------------------------------------------------------------------------- model failover


_FAILOVER_ERRORS: tuple[type[Exception], ...] = (ContentRefusedError, *_DEPENDENCY_FAILURES)


class FailoverReason(StrEnum):
    """Why the primary model could not serve a request."""

    TRANSIENT = "transient"
    CIRCUIT_OPEN = "circuit_open"
    ENDPOINT_ERROR = "endpoint_error"
    RATE_LIMITED = "rate_limited"
    CONTENT_REFUSED = "content_refused"


class FailoverLLM(LLMClient):
    """Asks ``primary``, and ``fallback`` when the primary cannot serve the request.

    That is any dependency failure (an open circuit included) and refused content; another
    ``PermanentError`` means the request itself is wrong, so nobody else is asked. When
    both fail, the primary's error is raised with the fallback's as its cause: the primary
    may recover, so neither a request only the fallback rejects nor the fallback's open
    circuit may end or delay the retries. With both circuits open neither was asked, and the
    wait is the shorter one: either may be tried again then. After refused content only the
    fallback can help, so then it is the other way round. ``on_failover`` receives a
    ``FailoverReason`` for each request passed on, and cannot break the call.
    """

    def __init__(
        self,
        primary: LLMClient,
        fallback: LLMClient,
        *,
        on_failover: Callable[[str], None] | None = None,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._on_failover = on_failover

    async def complete(self, request: LLMRequest) -> LLMResponse:
        first: Exception
        try:
            return await self._primary.complete(request)
        except _FAILOVER_ERRORS as exc:
            first = exc
        self._report(_failover_reason(first))
        try:
            return await self._fallback.complete(request)
        except Exception as second:
            expected = isinstance(second, (PermanentError, *_DEPENDENCY_FAILURES))
            if expected and not isinstance(first, ContentRefusedError):
                if isinstance(first, CircuitOpenError) and isinstance(second, CircuitOpenError):
                    wait = min(first.retry_after_seconds, second.retry_after_seconds)
                    first = CircuitOpenError(first.name, wait, reason=first.reason)
                raise first from second
            raise second from first

    def _report(self, reason: FailoverReason) -> None:
        if self._on_failover is None:
            return
        try:
            self._on_failover(reason)
        except Exception:
            logger.warning("model failover: on_failover failed", exc_info=True)


def _failover_reason(error: Exception) -> FailoverReason:
    if isinstance(error, ContentRefusedError):
        return FailoverReason.CONTENT_REFUSED
    if isinstance(error, CircuitOpenError):
        return FailoverReason.CIRCUIT_OPEN
    match _failure_kind(error)[0]:
        case FailureKind.ENDPOINT_ERROR:
            return FailoverReason.ENDPOINT_ERROR
        case FailureKind.SERVER_WAIT:
            return FailoverReason.RATE_LIMITED
        case FailureKind.TRANSIENT:
            return FailoverReason.TRANSIENT


# ---------------------------------------------------------------------------- construction


class Breakers(Mapping[str, CircuitBreaker]):
    """The application's breakers by name, for wiring the ports and exposing their state."""

    def __init__(self, breakers: Iterable[CircuitBreaker], store: BreakerStore) -> None:
        self._breakers = {breaker.name: breaker for breaker in breakers}
        self._store = store

    def __getitem__(self, name: str) -> CircuitBreaker:
        return self._breakers[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._breakers)

    def __len__(self) -> int:
        return len(self._breakers)

    async def states(self) -> dict[str, CircuitState]:
        """Each breaker's stored state; one that was never used is closed."""
        stored = await self._store.snapshot()
        return {
            name: stored[name].state if name in stored else CircuitState.CLOSED for name in self
        }


def build_breakers(
    settings: Settings,
    store: BreakerStore,
    *,
    on_change: OnChange | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> Breakers:
    """The breakers ``gmail``, ``calendar``, ``llm`` and ``llm_fallback``.

    Their state is in the store, so these model breakers and the ones inside
    ``build_resilient_llm`` act as one; each transition is reported by whichever made it.
    """
    google = BreakerPolicy.from_settings(settings, call_timeout_seconds=GOOGLE_CALL_TIMEOUT_SECONDS)
    model = _model_policy(settings)
    policies = {GMAIL: google, CALENDAR: google, LLM: model, LLM_FALLBACK: model}
    return Breakers(
        [
            CircuitBreaker(name, store, policy, clock=clock, on_change=on_change)
            for name, policy in policies.items()
        ],
        store,
    )


def build_resilient_llm(
    settings: Settings,
    store: BreakerStore,
    *,
    build: Callable[[Settings], LLMClient] = build_llm_client,
    on_change: OnChange | None = None,
    on_failover: Callable[[str], None] | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> LLMClient:
    """The configured model behind its breaker, with failover when a fallback is configured.

    A configuration error in either model is raised here, naming the variable, so it shows
    at start-up and not at the first outage.
    """
    policy = _model_policy(settings)
    primary = GuardedLLM(
        build(settings), CircuitBreaker(LLM, store, policy, clock=clock, on_change=on_change)
    )
    try:
        fallback_settings = settings.fallback_llm()
    except ValueError as exc:
        raise PermanentError(f"LLM_FALLBACK_PROVIDER is not usable: {exc}") from exc
    if fallback_settings is None:
        return primary
    if not fallback_settings.llm_model.strip():
        raise PermanentError("LLM_FALLBACK_MODEL must be set when LLM_FALLBACK_PROVIDER is set")
    try:
        fallback_model = build(fallback_settings)
    except PermanentError as exc:
        raise PermanentError(
            f"the failover model is misconfigured: {exc} "
            "(LLM_FALLBACK_API_KEY and LLM_FALLBACK_ENDPOINT override the provider's own "
            "variables)"
        ) from exc
    fallback = GuardedLLM(
        fallback_model,
        CircuitBreaker(LLM_FALLBACK, store, policy, clock=clock, on_change=on_change),
    )
    return FailoverLLM(primary, fallback, on_failover=on_failover)


def _model_policy(settings: Settings) -> BreakerPolicy:
    return BreakerPolicy.from_settings(settings, call_timeout_seconds=settings.llm_timeout_seconds)
