"""Totals over the audit window: labels, outcomes, attention counts and model usage."""

from __future__ import annotations

from datetime import timedelta

from assistant.domain.models import (
    FINANCE_LABEL,
    NEEDS_REVIEW_LABEL,
    URGENT_LABEL,
    Outcome,
    PrimaryLabel,
)
from assistant.monitoring.totals import (
    NO_LABEL,
    UsageRow,
    is_urgent,
    needs_review,
    primary_label,
    summarize,
)
from tests.unit.monitoring.builders import NOW, audit_entry, usage


def test_primary_label_is_the_label_from_the_fixed_set() -> None:
    entry = audit_entry(labels=[URGENT_LABEL, PrimaryLabel.INFO_ONLY.value, FINANCE_LABEL])
    assert primary_label(entry) is PrimaryLabel.INFO_ONLY


def test_an_entry_without_a_known_label_has_no_primary_label() -> None:
    assert primary_label(audit_entry(labels=[])) is None
    assert primary_label(audit_entry(labels=["Assistant/TASK", "task"])) is None


def test_urgent_comes_from_the_flag_or_the_label() -> None:
    assert is_urgent(audit_entry(urgent=True, labels=["TASK"]))
    assert is_urgent(audit_entry(urgent=False, labels=["TASK", URGENT_LABEL]))
    assert not is_urgent(audit_entry(urgent=False, labels=["TASK"]))


def test_needs_review_comes_from_the_outcome_or_the_label() -> None:
    assert needs_review(audit_entry(outcome=Outcome.NEEDS_REVIEW, labels=["TASK"]))
    assert needs_review(audit_entry(outcome=Outcome.COMPLETED, labels=[NEEDS_REVIEW_LABEL]))
    assert not needs_review(audit_entry(outcome=Outcome.FAILED, labels=["TASK"]))


def test_an_empty_window_has_zero_everywhere() -> None:
    totals = summarize([])

    assert totals.emails == 0
    assert totals.by_label == dict.fromkeys([*PrimaryLabel, NO_LABEL], 0)
    assert totals.by_outcome == dict.fromkeys(Outcome, 0)
    assert totals.urgent == totals.needs_review == totals.failed == 0
    assert totals.usage == []
    assert totals.last_received is None


def test_counts_per_label_per_outcome_and_per_pair() -> None:
    entries = [
        audit_entry("a", labels=["MEETING_REQUEST"], outcome=Outcome.AWAITING_APPROVAL),
        audit_entry("b", labels=["MEETING_REQUEST"], outcome=Outcome.COMPLETED),
        audit_entry("c", labels=["SPAM"], outcome=Outcome.COMPLETED),
        audit_entry("d", labels=[], outcome=Outcome.FAILED),
    ]

    totals = summarize(entries)

    assert totals.emails == 4
    assert totals.by_label[PrimaryLabel.MEETING_REQUEST] == 2
    assert totals.by_label[PrimaryLabel.SPAM] == 1
    assert totals.by_label[NO_LABEL] == 1
    assert totals.by_label[PrimaryLabel.TASK] == 0
    assert totals.by_outcome[Outcome.COMPLETED] == 2
    assert totals.by_outcome[Outcome.FAILED] == 1
    assert totals.by_label_and_outcome[(PrimaryLabel.MEETING_REQUEST, Outcome.COMPLETED)] == 1
    assert totals.by_label_and_outcome[(NO_LABEL, Outcome.FAILED)] == 1
    assert totals.by_label_and_outcome[(PrimaryLabel.TASK, Outcome.FAILED)] == 0
    assert totals.failed == 1


def test_attention_counts() -> None:
    entries = [
        audit_entry("a", labels=["TASK", URGENT_LABEL], urgent=True),
        audit_entry("b", labels=["TASK", NEEDS_REVIEW_LABEL], outcome=Outcome.COMPLETED),
        audit_entry("c", labels=["TASK"], outcome=Outcome.NEEDS_REVIEW),
        audit_entry("d", labels=["TASK"], outcome=Outcome.COMPLETED),
    ]

    totals = summarize(entries)

    assert totals.urgent == 1
    assert totals.needs_review == 2


def test_model_usage_is_grouped_per_provider_and_model_in_name_order() -> None:
    entries = [
        audit_entry(
            "a",
            model_usage=[
                usage(provider="openai", model="gpt-small", input_tokens=100, output_tokens=10),
                usage(
                    purpose="draft",
                    provider="anthropic",
                    model="model-small",
                    input_tokens=50,
                    output_tokens=20,
                ),
            ],
        ),
        audit_entry(
            "b",
            model_usage=[
                usage(provider="anthropic", model="model-small", input_tokens=7, output_tokens=3)
            ],
        ),
        audit_entry("c", model_usage=[]),
    ]

    totals = summarize(entries)

    assert totals.usage == [
        UsageRow(
            provider="anthropic", model="model-small", calls=2, input_tokens=57, output_tokens=23
        ),
        UsageRow(provider="openai", model="gpt-small", calls=1, input_tokens=100, output_tokens=10),
    ]


def test_last_received_is_the_newest_receipt_whatever_the_list_order() -> None:
    entries = [
        audit_entry("a", received_at=NOW - timedelta(hours=3), updated_at=NOW),
        audit_entry("b", received_at=NOW - timedelta(hours=1), updated_at=NOW - timedelta(hours=1)),
    ]

    assert summarize(entries).last_received == NOW - timedelta(hours=1)
