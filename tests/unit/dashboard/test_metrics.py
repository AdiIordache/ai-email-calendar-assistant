"""Prometheus text built from the totals, and the 10-second cache in front of it."""

from __future__ import annotations

from datetime import timedelta

import pytest
from prometheus_client.parser import text_string_to_metric_families
from prometheus_client.samples import Sample

from assistant.domain.models import Outcome, PrimaryLabel
from assistant.monitoring.metrics import CACHE_SECONDS, MetricsCache, render_metrics
from assistant.monitoring.totals import NO_LABEL, summarize
from assistant.ports import TransientError
from tests.unit.monitoring.builders import NOW, FixedClock, audit_entry, usage


def _samples(text: bytes) -> dict[str, list[Sample]]:
    return {
        family.name: list(family.samples)
        for family in text_string_to_metric_families(text.decode("utf-8"))
    }


def _value(samples: list[Sample], **labels: str) -> float:
    matching = [s.value for s in samples if s.labels == labels]
    assert len(matching) == 1, f"{labels} found {len(matching)} times"
    return matching[0]


def test_an_empty_window_renders_zeros_and_no_last_email_time() -> None:
    samples = _samples(render_metrics(summarize([]), pending_approvals=0))

    emails = samples["assistant_emails"]
    assert len(emails) == (len(PrimaryLabel) + 1) * len(Outcome)
    assert all(sample.value == 0 for sample in emails)
    assert _value(samples["assistant_pending_approvals"]) == 0
    assert samples.get("assistant_model_tokens", []) == []
    assert "assistant_last_email_timestamp_seconds" not in samples


def test_values_for_a_seeded_window() -> None:
    entries = [
        audit_entry(
            "a",
            labels=["MEETING_REQUEST"],
            outcome=Outcome.AWAITING_APPROVAL,
            received_at=NOW - timedelta(minutes=10),
            model_usage=[
                usage(provider="anthropic", model="small", input_tokens=900, output_tokens=100),
                usage(provider="anthropic", model="small", input_tokens=300, output_tokens=200),
            ],
        ),
        audit_entry(
            "b",
            labels=["MEETING_REQUEST"],
            outcome=Outcome.AWAITING_APPROVAL,
            received_at=NOW - timedelta(minutes=2),
            model_usage=[usage(provider="openai", model="gpt", input_tokens=5, output_tokens=7)],
        ),
        audit_entry("c", labels=[], outcome=Outcome.FAILED, model_usage=[]),
    ]

    samples = _samples(render_metrics(summarize(entries), pending_approvals=3))

    emails = samples["assistant_emails"]
    assert _value(emails, label="MEETING_REQUEST", outcome="awaiting_approval") == 2
    assert _value(emails, label=NO_LABEL, outcome="failed") == 1
    assert _value(emails, label="SPAM", outcome="completed") == 0
    assert _value(samples["assistant_pending_approvals"]) == 3
    tokens = samples["assistant_model_tokens"]
    assert _value(tokens, provider="anthropic", model="small", direction="input") == 1200
    assert _value(tokens, provider="anthropic", model="small", direction="output") == 300
    assert _value(tokens, provider="openai", model="gpt", direction="input") == 5
    assert _value(tokens, provider="openai", model="gpt", direction="output") == 7
    assert len(tokens) == 4
    newest = (NOW - timedelta(minutes=2)).timestamp()
    assert _value(samples["assistant_last_email_timestamp_seconds"]) == newest


def test_odd_provider_and_model_names_stay_inside_their_label_values() -> None:
    odd = 'we"ird\\name\n{x="1"}'
    entry = audit_entry(model_usage=[usage(provider=odd, model=odd, input_tokens=1)])

    samples = _samples(render_metrics(summarize([entry]), pending_approvals=0))

    assert _value(samples["assistant_model_tokens"], provider=odd, model=odd, direction="input")


# --------------------------------------------------------------------------- cache


class _Counting:
    """A computation that counts its calls and can be told to fail."""

    def __init__(self) -> None:
        self.calls = 0
        self.error: Exception | None = None

    async def __call__(self) -> bytes:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return f"call {self.calls}\n".encode()


async def test_the_first_read_computes() -> None:
    compute = _Counting()
    cache = MetricsCache(compute, FixedClock())

    assert await cache.get() == b"call 1\n"
    assert compute.calls == 1


async def test_reads_within_ten_seconds_reuse_the_result() -> None:
    compute, clock = _Counting(), FixedClock()
    cache = MetricsCache(compute, clock)
    await cache.get()

    clock.advance(CACHE_SECONDS - 0.001)

    assert await cache.get() == b"call 1\n"
    assert compute.calls == 1


async def test_a_read_ten_seconds_later_computes_again() -> None:
    compute, clock = _Counting(), FixedClock()
    cache = MetricsCache(compute, clock)
    await cache.get()

    clock.advance(CACHE_SECONDS)

    assert await cache.get() == b"call 2\n"


async def test_a_clock_that_goes_back_computes_again() -> None:
    compute, clock = _Counting(), FixedClock()
    cache = MetricsCache(compute, clock)
    await cache.get()

    clock.advance(-1)

    assert await cache.get() == b"call 2\n"


async def test_a_failed_computation_is_not_cached() -> None:
    compute, clock = _Counting(), FixedClock()
    cache = MetricsCache(compute, clock)
    compute.error = TransientError("database down")

    with pytest.raises(TransientError):
        await cache.get()
    compute.error = None

    assert await cache.get() == b"call 2\n"


def test_the_cache_lasts_ten_seconds() -> None:
    assert CACHE_SECONDS == 10
