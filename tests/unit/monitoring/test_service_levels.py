"""The service levels: percentiles, windows, rates, and which time counts as handling."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from assistant.domain.models import (
    NEEDS_REVIEW_LABEL,
    ApprovalRequest,
    ApprovalStatus,
    AuditEntry,
    Outcome,
)
from assistant.monitoring.service_levels import (
    Percentiles,
    Records,
    ServiceLevels,
    WindowLevels,
    percentile,
    percentiles,
    service_levels,
)
from assistant.monitoring.totals import WINDOW
from tests.unit.monitoring.builders import NOW, approval, audit_entry, usage

HOUR = timedelta(hours=1)


def levels(
    entries: list[AuditEntry] | None = None,
    requests: list[ApprovalRequest] | None = None,
    unfinished: list[datetime] | None = None,
) -> ServiceLevels:
    requests = requests or []
    pending = [r for r in requests if r.status is ApprovalStatus.PENDING]
    records = Records(entries or [], requests, pending, unfinished or [])
    return service_levels(records, now=NOW)


def day(*args: Any) -> WindowLevels:
    return levels(*args).windows[0]


def week(*args: Any) -> WindowLevels:
    return levels(*args).windows[1]


def automatic(name: str, seconds: float = 60, **changes: Any) -> AuditEntry:
    """An email that asked for no approval, finished ``seconds`` after it arrived, an hour ago."""
    received = changes.pop("received_at", NOW - HOUR)
    base = {"actions": [], "outcome": Outcome.COMPLETED, "received_at": received}
    return audit_entry(
        name, **base | {"updated_at": received + timedelta(seconds=seconds)} | changes
    )


# --------------------------------------------------------------------------- percentiles


@pytest.mark.parametrize(
    ("values", "percent", "expected"),
    [
        ([15, 20, 35, 40, 50], 50, 35),
        ([15, 20, 35, 40, 50], 95, 50),
        ([50, 15, 40, 20, 35], 30, 20),  # any order
        ([1, 2], 50, 1),  # a value that was measured, never one in between
        ([7], 95, 7),
        (list(range(1, 101)), 95, 95),
        (list(range(1, 101)), 100, 100),
    ],
)
def test_the_percentile_is_the_nearest_rank(
    values: list[float], percent: int, expected: float
) -> None:
    assert percentile(values, percent) == expected


def test_no_sample_has_no_percentile() -> None:
    assert percentiles([]) == Percentiles(samples=0, p50=None, p95=None)


def test_fewer_than_five_samples_have_no_p95() -> None:
    assert percentiles([3, 1, 2, 4]) == Percentiles(samples=4, p50=2, p95=None)
    assert percentiles([3, 1, 2, 4, 5]) == Percentiles(samples=5, p50=3, p95=5)


# --------------------------------------------------------------------------- windows and rates


def test_an_empty_database_has_no_figures() -> None:
    found = levels()

    assert [window.hours for window in found.windows] == [24, 168]
    for window in found.windows:
        assert (window.emails, window.failed, window.needs_review, window.expired) == (0, 0, 0, 0)
        assert window.error_rate is None
        assert window.needs_review_rate is None
        assert window.handling_time.samples == window.approval_wait.samples == 0
        assert window.models == []
        assert window.complete
    assert (found.in_progress, found.oldest_in_progress_seconds) == (0, None)
    assert (found.pending, found.oldest_pending_seconds) == (0, None)


def test_an_email_counts_in_the_windows_in_which_it_was_received() -> None:
    entries = [
        automatic("new", received_at=NOW - HOUR),
        automatic("edge", received_at=NOW - 24 * HOUR),
        automatic("older", received_at=NOW - 25 * HOUR),
        automatic("late answer", received_at=NOW - 48 * HOUR, updated_at=NOW),
        automatic("too old", received_at=NOW - 169 * HOUR),
    ]

    assert day(entries).emails == 2
    assert week(entries).emails == 4


def test_a_date_in_the_future_counts_as_the_time_of_the_entry() -> None:
    liar = automatic("liar", received_at=datetime(2099, 1, 1, tzinfo=UTC), updated_at=NOW)

    assert day([liar]).emails == 1
    assert day([liar]).handling_time.samples == 0


def test_the_rates_are_shares_of_the_emails_of_the_window() -> None:
    entries = [
        automatic("a"),
        automatic("b", outcome=Outcome.FAILED),
        automatic("c", outcome=Outcome.NEEDS_REVIEW),
        automatic("d", labels=["TASK", NEEDS_REVIEW_LABEL]),
        automatic("old", received_at=NOW - 30 * HOUR, outcome=Outcome.FAILED),
    ]

    today, this_week = levels(entries).windows

    assert (today.emails, today.failed, today.needs_review) == (4, 1, 2)
    assert (today.error_rate, today.needs_review_rate) == (0.25, 0.5)
    assert this_week.error_rate == 0.4


def test_a_window_that_holds_more_than_was_read_says_so() -> None:
    entries = [automatic(f"m{n}", received_at=NOW - 25 * HOUR) for n in range(WINDOW)]

    assert day(entries).complete
    assert not week(entries).complete
    assert week(entries[1:]).complete


# --------------------------------------------------------------------------- handling time


def test_without_an_approval_the_handling_ends_with_the_run() -> None:
    assert day([automatic("a", seconds=42)]).handling_time == Percentiles(
        samples=1, p50=42, p95=None
    )


@pytest.mark.parametrize("outcome", [Outcome.AWAITING_APPROVAL, Outcome.COMPLETED])
def test_with_an_approval_it_ends_when_the_request_was_created(outcome: Outcome) -> None:
    """The time the manager takes is not the assistant's."""
    received = NOW - 5 * HOUR
    entry = audit_entry("msg-1", received_at=received, updated_at=NOW, outcome=outcome)
    request = approval("r1", created_at=received + timedelta(seconds=30))

    assert day([entry], [request]).handling_time.p50 == 30


def test_a_run_that_broke_off_before_its_request_ends_with_the_run() -> None:
    entry = audit_entry(
        received_at=NOW - HOUR, updated_at=NOW - HOUR / 2, outcome=Outcome.NEEDS_REVIEW
    )

    assert day([entry]).handling_time.p50 == 1800


def test_an_email_whose_arrival_is_unknown_has_no_handling_time() -> None:
    """A message that could not be read gets the time of its entry as its time of arrival."""
    unread = automatic("unread", received_at=NOW - HOUR, updated_at=NOW - HOUR)

    assert day([unread]).emails == 1
    assert day([unread]).handling_time.samples == 0


def test_a_request_beyond_the_ones_read_leaves_the_email_out() -> None:
    """Else the wait for the manager would count as handling."""
    entry = audit_entry("asked", received_at=NOW - 9 * HOUR, updated_at=NOW)
    others = [approval(f"r{n}", message_id=f"other-{n}") for n in range(WINDOW)]

    assert day([entry], others).handling_time.samples == 0
    assert day([entry], others[1:]).handling_time.samples == 1


# --------------------------------------------------------------------------- approvals


def test_the_approval_wait_is_from_the_request_to_the_decision() -> None:
    created = NOW - 3 * HOUR
    requests = [
        approval(
            "r1",
            message_id="a",
            created_at=created,
            status=ApprovalStatus.APPROVED,
            decided_at=created + HOUR,
        ),
        approval(
            "r2",
            message_id="b",
            created_at=created,
            status=ApprovalStatus.REJECTED,
            decided_at=created + 2 * HOUR,
        ),
        approval(
            "r3",
            message_id="c",
            created_at=created,
            status=ApprovalStatus.EXPIRED,
            decided_at=NOW,
        ),
        approval("r4", message_id="d", created_at=created),
    ]
    entries = [audit_entry(name, received_at=created) for name in "abcd"]

    found = levels(entries, requests)

    assert found.windows[0].approval_wait == Percentiles(samples=2, p50=3600, p95=None)
    assert found.windows[0].expired == 1
    assert (found.pending, found.oldest_pending_seconds) == (1, 3 * 3600)


def test_a_request_counts_in_the_window_of_its_email() -> None:
    entry = audit_entry("a", received_at=NOW - 25 * HOUR)
    request = approval(
        "r1",
        message_id="a",
        created_at=NOW - 23 * HOUR,
        status=ApprovalStatus.APPROVED,
        decided_at=NOW,
    )

    assert day([entry], [request]).approval_wait.samples == 0
    assert week([entry], [request]).approval_wait.samples == 1
    assert day([], [request]).approval_wait.samples == 1  # its email is not known


def test_a_decision_dated_before_its_request_waited_no_time() -> None:
    """The two times come from two clocks: the worker's and Gmail's."""
    request = approval(
        "r1", created_at=NOW, status=ApprovalStatus.APPROVED, decided_at=NOW - timedelta(seconds=1)
    )

    assert day([], [request]).approval_wait.p50 == 0


# --------------------------------------------------------------------------- in progress, models


def test_emails_in_progress_are_counted_apart_with_the_age_of_the_oldest() -> None:
    found = levels([automatic("a")], None, [NOW - HOUR, NOW - timedelta(minutes=5)])

    assert (found.in_progress, found.oldest_in_progress_seconds) == (2, 3600)
    assert found.windows[0].emails == 1


def test_the_model_calls_are_grouped_by_provider_and_model() -> None:
    small = [
        usage(model="small", latency_ms=ms, input_tokens=100, output_tokens=10)
        for ms in (900, 700, 800, 1000, 4000)
    ]
    entries = [
        automatic("a", model_usage=small[:3]),
        automatic("b", model_usage=[*small[3:], usage(provider="openai", model="x")]),
        automatic("old", received_at=NOW - 30 * HOUR, model_usage=small[:1]),
    ]

    first, second = day(entries).models

    assert (first.provider, first.model, first.calls) == ("anthropic", "small", 5)
    assert first.latency == Percentiles(samples=5, p50=0.9, p95=4.0)
    assert (first.input_tokens, first.output_tokens) == (500, 50)
    assert (second.provider, second.model, second.calls) == ("openai", "x", 1)
    assert week(entries).models[0].calls == 6
