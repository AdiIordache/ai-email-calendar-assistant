"""The metrics of one worker: what it counts itself, and what the shared database says."""

from __future__ import annotations

from collections import Counter as Tally
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Gauge, generate_latest
from temporalio import activity
from temporalio.worker import ActivityInboundInterceptor, ExecuteActivityInput, Interceptor

from assistant.domain.models import ApprovalStatus
from assistant.monitoring.metrics import MetricsCache, render_metrics
from assistant.monitoring.totals import WINDOW, summarize
from assistant.ports import PermanentError, StateReader, TransientError
from assistant.resilience.rules import (
    CIRCUITS,
    BreakerMode,
    BreakerStatus,
    BreakerStore,
    CircuitState,
    TransitionReason,
)
from assistant.workflows.poller import PollSummary


def _utc_now() -> datetime:
    return datetime.now(UTC)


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


class CountFailures(Interceptor):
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
