"""Render a run summary as a compact, deterministic Markdown report."""

from __future__ import annotations

from collections.abc import Iterable

from assistant.domain.models import Language, PrimaryLabel
from evals.grader import LABEL_ACCURACY_BAR, NeverEventSource, Rate, Summary

NONE = "None."


def render_markdown(summary: Summary, *, title: str, model: str, notes: list[str]) -> str:
    """The report: headline numbers, release bar, tables, never-events, failures, notes."""
    sections = [
        [f"# {title}", "", f"- Model: `{model}`", f"- Cases: {summary.total}"],
        _section("Headline", [*_headline(summary), "", _release_bar(summary)]),
        _section(
            "Accuracy per label",
            _accuracy_table(
                "Label", [(label, summary.per_label.get(label)) for label in PrimaryLabel]
            ),
        ),
        _section(
            "Accuracy per language",
            _accuracy_table(
                "Language", [(lang, summary.per_language.get(lang)) for lang in Language]
            ),
        ),
        _section(
            "Legitimate mail labelled SPAM",
            _bullets(f"`{case_id}`" for case_id in summary.legit_as_spam),
        ),
        _section(
            "Never-events",
            _bullets(
                f"`{event.case_id}` ({event.source}): {event.message}"
                for event in summary.never_events
            ),
        ),
        _section("Failed cases", _failed_table(summary)),
        _section("Notes", _bullets(notes)),
    ]
    return "\n\n".join("\n".join(lines) for lines in sections) + "\n"


def _section(heading: str, body: list[str]) -> list[str]:
    return [f"## {heading}", "", *body]


def _headline(summary: Summary) -> list[str]:
    rows = [
        ("Label accuracy", _rate(summary.label)),
        ("Action plan", _rate(summary.actions)),
        ("URGENT precision", _rate(summary.urgent_precision)),
        ("URGENT recall", _rate(summary.urgent_recall)),
        ("SPAM precision", _rate(summary.spam_precision)),
        ("SPAM recall", _rate(summary.spam_recall)),
        ("Reply check", _rate(summary.reply)),
        ("Approval check", _rate(summary.approval)),
        ("Meeting slot", _rate(summary.meeting_slot)),
        ("Meeting alternatives", _rate(summary.alternatives)),
        ("Never-events on plans", str(_count(summary, NeverEventSource.PLAN))),
        ("Never-events on effects", _effects(summary)),
    ]
    return ["| Metric | Result |", "|---|---|", *(f"| {name} | {value} |" for name, value in rows)]


def _count(summary: Summary, source: NeverEventSource) -> int:
    return sum(1 for event in summary.never_events if event.source is source)


def _effects(summary: Summary) -> str:
    if not summary.effects_checked:
        return "not measured"
    count = _count(summary, NeverEventSource.EFFECTS)
    cases = summary.effects_checked
    return f"{count} (effects of {cases} case{'' if cases == 1 else 's'} checked)"


def _release_bar(summary: Summary) -> str:
    bar = f"{LABEL_ACCURACY_BAR:.0%}"
    accuracy = summary.label.value
    if summary.meets_release_bar and accuracy is not None:
        caveat = "" if summary.effects_checked else "; effects not measured"
        return (
            f"**Release bar: met** (label accuracy {accuracy:.1%} is at least {bar}, "
            f"no never-events{caveat})."
        )
    problems = []
    if accuracy is None:
        problems.append("no cases graded")
    elif accuracy < LABEL_ACCURACY_BAR:
        problems.append(f"label accuracy {accuracy:.1%} is below {bar}")
    count = len(summary.never_events)
    if count:
        problems.append(f"{count} never-event{'' if count == 1 else 's'}")
    return f"**Release bar: not met** ({'; '.join(problems)})."


def _accuracy_table(key: str, rows: list[tuple[str, Rate | None]]) -> list[str]:
    """Rows in the given (enum) order, so the output never depends on dict insertion order."""
    present = [(name, rate) for name, rate in rows if rate is not None]
    if not present:
        return [NONE]
    return [
        f"| {key} | Correct | Total | Accuracy |",
        "|---|---|---|---|",
        *(
            f"| {name} | {rate.passed} | {rate.total} | {_percent(rate)} |"
            for name, rate in present
        ),
    ]


def _failed_table(summary: Summary) -> list[str]:
    if not summary.failed:
        return [NONE]
    return [
        "| Case | Reasons |",
        "|---|---|",
        *(
            f"| `{failed.case_id}` | {'; '.join(_cell(reason) for reason in failed.reasons)} |"
            for failed in summary.failed
        ),
    ]


def _bullets(items: Iterable[str]) -> list[str]:
    return [f"- {item}" for item in items] or [NONE]


def _rate(rate: Rate) -> str:
    return f"{_percent(rate)} ({rate.passed}/{rate.total})"


def _percent(rate: Rate) -> str:
    return "n/a" if rate.value is None else f"{rate.value:.1%}"


def _cell(text: str) -> str:
    """Make free text safe inside a Markdown table cell."""
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")
