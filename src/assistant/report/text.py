"""The report as plain text for a terminal.

What an email says stands on lines of its own, behind a heading, and is cut to fit 80 columns: no
email can look like a line of the report.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime
from enum import StrEnum
from zoneinfo import ZoneInfo

from assistant.config import LLMProvider
from assistant.monitoring.service_levels import ModelCalls, Percentiles, ServiceLevels, WindowLevels
from assistant.monitoring.totals import WINDOW
from assistant.report.content import Connection, Connections, Email, Report

_TEXT_CELLS = 64
_NAME_CELLS = 40
# More accents than any language puts on one letter would run over the lines above and below.
_MARKS_IN_A_ROW = 3

type Moment = Callable[[datetime], str]


def render(report: Report, zone: ZoneInfo) -> str:
    """The sections of the report, times in ``zone``, with an empty line between two sections."""

    def at(moment: datetime) -> str:
        # The abbreviation keeps the repeated hour at the end of daylight saving time apart.
        local = moment.astimezone(zone)
        return f"{local:%Y-%m-%d %H:%M} {local.tzname()}"

    sections = []
    if report.emails is not None:
        sections.append(_emails(report.emails, at))
    if report.service_levels is not None:
        sections.append(_levels(report.service_levels))
    if report.connections is not None:
        sections.append(_connections(report.connections, at))
    return "\n\n".join("\n".join(section) for section in sections)


def duration_text(seconds: float) -> str:
    """Seconds, minutes or hours with one decimal: the unit in which the number stays small."""
    if round(seconds, 1) < 60:
        return f"{seconds:.1f} s"
    if round(seconds / 60, 1) < 60:
        return f"{seconds / 60:.1f} min"
    return f"{seconds / 3600:.1f} h"


def _emails(emails: Sequence[Email], at: Moment) -> Iterator[str]:
    if not emails:
        yield "Recent emails"
        yield "  No email has been processed yet."
        return
    yield f"Recent emails ({len(emails)}, newest first)"
    for email in emails:
        facts = [
            at(email.received_at),
            email.label.value if email.label else "not classified",
            *(["URGENT"] if email.urgent else []),
            _words(email.outcome),
            *([f"approval: {_words(email.approval)}"] if email.approval else []),
        ]
        actions = [f"{_words(action.type)}: {_words(action.status)}" for action in email.actions]
        yield "  " + "  ".join(facts)
        yield f"    from     {_cut(email.sender, _TEXT_CELLS) or '(unknown)'}"
        yield f"    subject  {_cut(email.subject, _TEXT_CELLS) or '(no subject)'}"
        yield f"    actions  {', '.join(actions) or 'none'}"
        if email.reason:
            yield f"    reason   {_cut(email.reason, _TEXT_CELLS)}"


def _levels(levels: ServiceLevels) -> Iterator[str]:
    windows = levels.windows

    def row(name: str, cell: Callable[[WindowLevels], str]) -> str:
        return f"  {name:<20}" + "".join(f"{cell(w):<22}" for w in windows).rstrip()

    yield f"{'Service levels':<22}" + "".join(f"{_window(w):<22}" for w in windows).rstrip()
    yield row("emails handled", lambda w: str(w.emails))
    yield row("error rate", lambda w: _share(w.error_rate, w.failed, w.emails))
    yield row("needs-review rate", lambda w: _share(w.needs_review_rate, w.needs_review, w.emails))
    yield row("handling time p50", lambda w: _figure(w.handling_time, w.handling_time.p50))
    yield row("handling time p95", lambda w: _figure(w.handling_time, w.handling_time.p95))
    yield row("approval wait p50", lambda w: _figure(w.approval_wait, w.approval_wait.p50))
    yield row("approval wait p95", lambda w: _figure(w.approval_wait, w.approval_wait.p95))
    yield row("approvals expired", lambda w: str(w.expired))
    # At most ``WINDOW`` of these are read, but every pending approval is.
    more = " or more" if levels.in_progress >= WINDOW else ""
    yield f"  in progress now: {_now(levels.in_progress, levels.oldest_in_progress_seconds, more)}"
    yield f"  approvals pending now: {_now(levels.pending, levels.oldest_pending_seconds)}"
    for window in windows:
        yield f"  Model calls, {_window(window)}"
        for calls in window.models:
            yield from _model(calls)
        if not window.models:
            yield "    none"
    if any(calls.provider == LLMProvider.BRIDGE for w in windows for calls in w.models):
        yield "  bridge: a person types the answers, so the latency is a person's time"
    for window in windows:
        if not window.complete:
            yield (
                f"  {_window(window)}: only the latest {WINDOW} emails and requests were read, "
                "and there may be more"
            )


def _model(calls: ModelCalls) -> Iterator[str]:
    yield f"    {_cut(calls.provider, _NAME_CELLS)}  {_cut(calls.model, _NAME_CELLS)}"
    yield (
        f"      {_count(calls.calls, 'call')}, latency p50 {_duration(calls.latency.p50)}, "
        f"p95 {_duration(calls.latency.p95)}, "
        f"{calls.input_tokens} tokens in, {calls.output_tokens} out"
    )


def _connections(connections: Connections, at: Moment) -> Iterator[str]:
    yield "Connections (closed: calls go through)"
    for circuit in connections.circuits:
        yield f"  {_cut(circuit.name, _NAME_CELLS):<14}  {_state(circuit, at)}"
    last = connections.last_email_received_at
    yield f"  last email received: {at(last) if last else 'never'}"


def _state(circuit: Connection, at: Moment) -> str:
    parts = [circuit.state.replace("_", " ")]
    if circuit.since:
        parts.append(f"since {at(circuit.since)}")
    if circuit.retry_at:
        parts.append(f"next try {at(circuit.retry_at)}")
    if circuit.reason:
        parts.append(f"reason: {_cut(circuit.reason, _TEXT_CELLS)}")
    return ", ".join(parts)


def _window(window: WindowLevels) -> str:
    return "last 24 hours" if window.hours == 24 else f"last {window.hours // 24} days"


def _share(rate: float | None, count: int, emails: int) -> str:
    return "n/a (0 emails)" if rate is None else f"{rate:.1%} ({count} of {emails})"


def _figure(percentiles: Percentiles, seconds: float | None) -> str:
    return f"{_duration(seconds)} ({_count(percentiles.samples, 'sample')})"


def _now(count: int, oldest: float | None, more: str = "") -> str:
    number = f"{count}{more}"
    return number if oldest is None else f"{number}, the oldest for {duration_text(oldest)}"


def _duration(seconds: float | None) -> str:
    return "n/a" if seconds is None else duration_text(seconds)


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def _words(value: StrEnum) -> str:
    return value.value.replace("_", " ")


def _cut(text: str, cells: int) -> str:
    """The text on at most ``cells`` columns of a terminal, where some characters take two."""
    shown: list[str] = []
    used = marks = 0
    for char in unicodedata.normalize("NFC", text):
        if unicodedata.category(char) in ("Mn", "Me"):
            marks += 1
            if marks <= _MARKS_IN_A_ROW:
                shown.append(char)
            continue
        marks = 0
        width = 2 if unicodedata.east_asian_width(char) in "WF" else 1
        if used + width > cells:
            return _fit(shown, cells - 1) + "…"
        shown.append(char)
        used += width
    return "".join(shown)


def _fit(chars: list[str], cells: int) -> str:
    """As many of ``chars`` as fit."""
    used = 0
    for index, char in enumerate(chars):
        if unicodedata.category(char) not in ("Mn", "Me"):
            used += 2 if unicodedata.east_asian_width(char) in "WF" else 1
        if used > cells:
            return "".join(chars[:index])
    return "".join(chars)
