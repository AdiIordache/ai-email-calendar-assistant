"""The Prometheus metrics that both processes serve, and the cache for what they compute.

Each computation fills a registry of its own, so no state is shared between apps or
between computations, and a series that no longer exists simply disappears.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from prometheus_client import CollectorRegistry, Gauge, generate_latest

from assistant.monitoring.totals import WINDOW, Totals

CACHE_SECONDS = 10


def render_metrics(totals: Totals, pending_approvals: int) -> bytes:
    """The Prometheus text exposition of ``totals`` and the pending approval count."""
    registry = CollectorRegistry(auto_describe=True)
    emails = Gauge(
        "assistant_emails",
        f"Emails among the last {WINDOW} processed, by primary label and outcome.",
        ["label", "outcome"],
        registry=registry,
    )
    for (label, outcome), count in totals.by_label_and_outcome.items():
        emails.labels(label=str(label), outcome=outcome.value).set(count)

    Gauge(
        "assistant_pending_approvals",
        "Approval requests waiting for the manager's reply.",
        registry=registry,
    ).set(pending_approvals)

    tokens = Gauge(
        "assistant_model_tokens",
        f"Model tokens used for the last {WINDOW} emails, by provider, model and direction.",
        ["provider", "model", "direction"],
        registry=registry,
    )
    for row in totals.usage:
        tokens.labels(provider=row.provider, model=row.model, direction="input").set(
            row.input_tokens
        )
        tokens.labels(provider=row.provider, model=row.model, direction="output").set(
            row.output_tokens
        )

    if totals.last_received is not None:
        Gauge(
            "assistant_last_email_timestamp_seconds",
            f"Receipt time of the newest of the last {WINDOW} emails, as Unix time.",
            registry=registry,
        ).set(totals.last_received.timestamp())
    return generate_latest(registry)


class MetricsCache:
    """Keeps the last computed exposition for ``CACHE_SECONDS`` by ``clock``.

    A failed computation is not cached, and a clock that went back counts as expired.
    """

    def __init__(
        self,
        compute: Callable[[], Awaitable[bytes]],
        clock: Callable[[], datetime],
    ) -> None:
        self._compute = compute
        self._clock = clock
        self._cached: tuple[datetime, bytes] | None = None  # computed at, exposition

    async def get(self) -> bytes:
        now = self._clock()
        if self._cached is not None:
            computed_at, value = self._cached
            if computed_at <= now < computed_at + timedelta(seconds=CACHE_SECONDS):
                return value
        value = await self._compute()
        self._cached = (now, value)
        return value
