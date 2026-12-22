"""What the results of a run add up to: the numbers over the whole set, and the Markdown report.

The same results always give the same text.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from assistant.domain.models import Language, PrimaryLabel
from evals.grader import (
    LABEL_ACCURACY_BAR,
    NeverEventSource,
    Rate,
    Summary,
    summarize,
    ungraded,
)
from evals.loader import EvalCase
from evals.results_file import RunResults, check_known
from evals.runner import CaseRun

NONE = "None."


# --------------------------------------------------------------------------- a stored run


def summarize_run(results: RunResults, cases: Sequence[EvalCase]) -> Summary:
    """The numbers over the whole set: a case that was not run counts as wrong."""
    by_id = {case.case_id: case for case in cases}
    check_known(results, by_id)
    runs = {run.case_id: run for run in results.cases}
    return summarize(
        [
            (case, runs[case_id].grade, list(runs[case_id].never_events))
            if case_id in runs
            else (case, ungraded(case.expected, "not run"), [])
            for case_id, case in by_id.items()
        ]
    )


def meets_bar(results: RunResults, cases: Sequence[EvalCase]) -> bool:
    """The release bar, which a run that stopped early never meets."""
    return len(results.cases) == len(cases) and summarize_run(results, cases).meets_release_bar


def render_run(results: RunResults, cases: Sequence[EvalCase]) -> str:
    """The Markdown report of a run; the same results always give the same text."""
    summary = summarize_run(results, cases)
    runs = results.cases
    title = f"Eval run {results.name}"
    if len(runs) < len(cases):
        title += " (INCOMPLETE: the release bar cannot be met until every case has run)"
    drafts = [run.draft for run in runs if run.draft is not None]
    usages = [
        usage
        for usage in (*(run.usage for run in runs), *(draft.usage for draft in drafts))
        if usage is not None
    ]
    notes = [
        f"Prompt version: {results.prompt_version}",
        f"Date: {results.date.isoformat()}",
        f"Provider: {results.provider}",
        f"Cases run: {len(runs)} of {len(cases)}",
        f"Failed to answer: {sum(run.error is not None for run in runs)} (counted as wrong)",
        f"Tokens reported: {sum(u.input_tokens for u in usages)} input, "
        f"{sum(u.output_tokens for u in usages)} output",
        *_draft_notes(runs),
        "Effects (mail sent, events booked) are not measured here; the workflow tests cover them.",
    ]
    return render_markdown(summary, title=title, model=results.model, notes=notes)


def _draft_notes(runs: Sequence[CaseRun]) -> list[str]:
    planned = sum(run.draft_purpose is not None for run in runs)
    drafts = {run.case_id: run.draft for run in runs if run.draft is not None}
    if not drafts:
        return [f"Drafted replies: not measured ({planned} planned)"]
    passed = sum(draft.passed for draft in drafts.values())
    return [
        f"Drafted replies: {passed} of {len(drafts)} pass the checks in code "
        f"({planned} planned; tone not judged)",
        *(
            f"Draft of `{case_id}`: {draft.error or '; '.join(draft.problems)}"
            for case_id, draft in drafts.items()
            if not draft.passed
        ),
    ]


# --------------------------------------------------------------------------- a summary as text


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
