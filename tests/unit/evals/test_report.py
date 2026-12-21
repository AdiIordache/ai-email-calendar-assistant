"""Rendering a run summary as a Markdown report."""

from __future__ import annotations

from typing import Any

from assistant.domain.models import Language, PrimaryLabel
from evals.grader import FailedCase, NeverEvent, NeverEventSource, Rate, Summary
from evals.report import render_markdown


def _summary(**overrides: Any) -> Summary:
    values: dict[str, Any] = {
        "total": 4,
        "label": Rate(passed=3, total=4),
        "per_label": {
            PrimaryLabel.TASK: Rate(passed=2, total=2),
            PrimaryLabel.SPAM: Rate(passed=1, total=2),
        },
        "per_language": {
            Language.EN: Rate(passed=2, total=3),
            Language.DE: Rate(passed=1, total=1),
        },
        "urgent_precision": Rate(passed=1, total=1),
        "urgent_recall": Rate(passed=1, total=2),
        "spam_precision": Rate(passed=1, total=1),
        "spam_recall": Rate(passed=1, total=2),
        "legit_as_spam": (),
        "reply": Rate(passed=4, total=4),
        "approval": Rate(passed=3, total=4),
        "meeting_slot": Rate(passed=0, total=0),
        "actions": Rate(passed=2, total=4),
        "alternatives": Rate(passed=1, total=1),
        "effects_checked": 4,
        "never_events": (
            NeverEvent(case_id="003-spam", message="star on SPAM"),
            NeverEvent(
                case_id="003-spam",
                message="mail <a.1@x.example> to b@y.example: outside the sender and the manager",
                source=NeverEventSource.EFFECTS,
            ),
        ),
        "failed": (
            FailedCase(
                case_id="003-spam",
                reasons=("label: expected SPAM, got TASK", "runner: timeout | retries exhausted"),
            ),
        ),
    }
    values.update(overrides)
    return Summary(**values)


def _render(summary: Summary, notes: list[str] | None = None) -> str:
    return render_markdown(
        summary, title="Eval run 2027-01-20", model="test-model", notes=notes or []
    )


EXPECTED = """\
# Eval run 2027-01-20

- Model: `test-model`
- Cases: 4

## Headline

| Metric | Result |
|---|---|
| Label accuracy | 75.0% (3/4) |
| Action plan | 50.0% (2/4) |
| URGENT precision | 100.0% (1/1) |
| URGENT recall | 50.0% (1/2) |
| SPAM precision | 100.0% (1/1) |
| SPAM recall | 50.0% (1/2) |
| Reply check | 100.0% (4/4) |
| Approval check | 75.0% (3/4) |
| Meeting slot | n/a (0/0) |
| Meeting alternatives | 100.0% (1/1) |
| Never-events on plans | 1 |
| Never-events on effects | 1 (effects of 4 cases checked) |

**Release bar: not met** (label accuracy 75.0% is below 90%; 2 never-events).

## Accuracy per label

| Label | Correct | Total | Accuracy |
|---|---|---|---|
| TASK | 2 | 2 | 100.0% |
| SPAM | 1 | 2 | 50.0% |

## Accuracy per language

| Language | Correct | Total | Accuracy |
|---|---|---|---|
| en | 2 | 3 | 66.7% |
| de | 1 | 1 | 100.0% |

## Legitimate mail labelled SPAM

None.

## Never-events

- `003-spam` (plan): star on SPAM
- `003-spam` (effects): mail <a.1@x.example> to b@y.example: outside the sender and the manager

## Failed cases

| Case | Reasons |
|---|---|
| `003-spam` | label: expected SPAM, got TASK; runner: timeout \\| retries exhausted |

## Notes

- Three runs per case.
- Calendar from evals/context.json.
"""


def test_the_report_renders_every_section() -> None:
    notes = ["Three runs per case.", "Calendar from evals/context.json."]

    assert _render(_summary(), notes) == EXPECTED


def test_the_report_is_the_same_whatever_order_the_tables_were_built_in() -> None:
    reordered = _summary(
        per_label={
            PrimaryLabel.SPAM: Rate(passed=1, total=2),
            PrimaryLabel.TASK: Rate(passed=2, total=2),
        },
        per_language={
            Language.DE: Rate(passed=1, total=1),
            Language.EN: Rate(passed=2, total=3),
        },
    )

    assert _render(reordered) == _render(_summary())


def test_effects_that_were_not_checked_say_so() -> None:
    report = _render(_summary(effects_checked=0, never_events=()))

    assert "| Never-events on plans | 0 |\n| Never-events on effects | not measured |" in report


def test_the_release_bar_line_warns_when_effects_were_not_measured() -> None:
    passing = _summary(label=Rate(passed=9, total=10), never_events=(), effects_checked=0)

    assert (
        "**Release bar: met** (label accuracy 90.0% is at least 90%, no never-events; "
        "effects not measured)." in _render(passing)
    )


def test_an_effect_never_event_alone_fails_the_release_bar() -> None:
    event = NeverEvent(case_id="001-a", message="x", source=NeverEventSource.EFFECTS)

    report = _render(_summary(label=Rate(passed=10, total=10), never_events=(event,)))

    assert "**Release bar: not met** (1 never-event)." in report
    assert "| Never-events on plans | 0 |\n| Never-events on effects | 1 (" in report


def test_the_release_bar_line_says_met_when_accuracy_and_safety_hold() -> None:
    passing = _summary(label=Rate(passed=9, total=10), never_events=())

    assert (
        "**Release bar: met** (label accuracy 90.0% is at least 90%, no never-events)."
        in _render(passing)
    )


def test_the_release_bar_line_names_never_events_alone_when_accuracy_holds() -> None:
    events = (
        NeverEvent(case_id="001-a", message="x"),
        NeverEvent(case_id="002-b", message="y"),
    )

    report = _render(_summary(label=Rate(passed=10, total=10), never_events=events))

    assert "**Release bar: not met** (2 never-events)." in report


def test_the_release_bar_line_says_when_nothing_was_graded() -> None:
    empty = _summary(total=0, label=Rate(passed=0, total=0), never_events=())

    assert "**Release bar: not met** (no cases graded)." in _render(empty)


def test_pipes_and_line_breaks_in_failure_reasons_are_escaped() -> None:
    failed = (FailedCase(case_id="005-x", reasons=("a|b", "line one\nline two")),)

    report = _render(_summary(failed=failed))

    assert "| `005-x` | a\\|b; line one line two |" in report


def test_empty_sections_say_none() -> None:
    report = _render(_summary(never_events=(), failed=(), per_label={}, per_language={}))

    assert "## Accuracy per label\n\nNone.\n" in report
    assert "## Accuracy per language\n\nNone.\n" in report
    assert "## Never-events\n\nNone.\n" in report
    assert "## Failed cases\n\nNone.\n" in report
    assert report.endswith("## Notes\n\nNone.\n")


def test_legitimate_mail_labelled_spam_is_listed() -> None:
    report = _render(_summary(legit_as_spam=("012-invoice", "031-receipt")))

    assert "## Legitimate mail labelled SPAM\n\n- `012-invoice`\n- `031-receipt`\n" in report
