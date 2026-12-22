"""What the Temporal UI shows a person about a run: the details card and the one-line summary.

Both are markdown, and the sender, the subject and the model's summary are written by strangers. So
such a value appears only as a code span on one line, in which nothing has a meaning but the
backtick, and that is replaced. (Escaping with backslashes is not enough: the UI makes a link of
an escaped URL.) Addresses of web pages are taken out as well.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from assistant.domain.models import (
    URGENT_LABEL,
    ActionRecord,
    ActionStatus,
    ApprovalMode,
    ApprovalStatus,
    ModelUsage,
    Outcome,
)
from assistant.llm.untrusted import prompt_line
from assistant.shown_text import TEXT_CHARS, clean_without_settings

# Temporal documents 20 KB for details and 200 bytes for a summary (docs.temporal.io, "Enriching
# the user interface"). Every value and list below is cut so that the card always fits.
MAX_CARD_BYTES = 20_000
MAX_SUMMARY_BYTES = 200
_SENDER_CHARS = 320
_SUMMARY_SENDER_BYTES = 80
_DETAIL_CHARS = 100
_NAME_CHARS = 60
_MAX_ACTIONS = 10
_MAX_CALLS = 5
_MAX_REASONS = 10

_LINK = "[link]"
_URL = re.compile(
    r"(?i)[a-z][a-z0-9+.-]*://\S*"
    r"|\bwww\.\S*"
    r"|\b(?:mailto|javascript|data|tel|vbscript):\S*"
    r"|\b(?:[\w-]+\.)+[a-z]{2,}/\S*"  # a host and a path, without a scheme
)


@dataclass(frozen=True)
class RunState:
    """What a run knows so far. ``sender``, ``subject`` and ``summary`` come without secrets and
    tokens (``shown_text``); what is unknown is empty or None and left out of the card."""

    sender: str = ""
    subject: str = ""
    label: str | None = None
    urgent: bool = False
    summary: str = ""
    actions: Sequence[ActionRecord] = ()
    approval: ApprovalStatus | None = None  # None: the manager was not asked
    asked_at: datetime | None = None
    expires_at: datetime | None = None
    outcome: Outcome | None = None  # None: in progress
    error: str | None = None
    reasons: Sequence[str] = field(default_factory=tuple)  # fixed phrases (``pipeline.reasons``)
    note: str = ""  # a fixed text
    usage: Sequence[ModelUsage] = ()


def run_card(state: RunState) -> str:
    """The card, one list item per fact."""
    items = [
        ("From", _code(state.sender, _SENDER_CHARS)),
        ("Subject", _code(state.subject)),
        ("Label", _label(state)),
        ("Summary", _code(state.summary)),
        *(("Action", _action(a, state)) for a in state.actions[:_MAX_ACTIONS]),
        ("More actions", _rest(state.actions, _MAX_ACTIONS)),
        ("Approval", _approval(state)),
        ("Outcome", _words(state.outcome) if state.outcome else ""),
        ("Error", _code(clean_without_settings(state.error or ""))),
        ("Held back", "; ".join(list(dict.fromkeys(state.reasons))[:_MAX_REASONS])),
        ("Note", state.note),
        *(("Model call", _call(used)) for used in state.usage[:_MAX_CALLS]),
        ("More model calls", _rest(state.usage, _MAX_CALLS)),
    ]
    return "\n".join(f"- **{name}:** {value}" for name, value in items if value)


def run_summary(sender: str, subject: str) -> str:
    """The line that names a run: who wrote, and about what."""
    who = _code(_first_bytes(_one_line(sender), _SUMMARY_SENDER_BYTES))
    left = MAX_SUMMARY_BYTES - len(who.encode()) - len(": ``")
    about = _code(_first_bytes(_one_line(subject), left))
    return ": ".join(part for part in (who, about) if part)


def _label(state: RunState) -> str:
    if state.label is None:
        return ""
    return f"{state.label}, {URGENT_LABEL}" if state.urgent else state.label


def _action(action: ActionRecord, state: RunState) -> str:
    mode = "needs approval" if action.mode is ApprovalMode.APPROVAL else "automatic"
    ended = state.outcome not in (None, Outcome.AWAITING_APPROVAL)
    # A run begins with every action skipped; one that was really held back says why.
    planned = action.status is ActionStatus.SKIPPED and action.detail is None and not ended
    status = "planned" if planned else _words(action.status)
    detail = _code(clean_without_settings(action.detail or ""), _DETAIL_CHARS)
    return f"{_words(action.type)} ({mode}): {status}" + (f", {detail}" if detail else "")


def _approval(state: RunState) -> str:
    match state.approval:
        case None:
            gated = any(action.mode is ApprovalMode.APPROVAL for action in state.actions)
            settled = state.outcome is not None or (state.label is not None and not gated)
            return "none" if settled else ""
        case ApprovalStatus.PENDING if state.asked_at and state.expires_at:
            return f"pending since {_time(state.asked_at)} until {_time(state.expires_at)}"
        case decided:
            return decided.value


def _call(used: ModelUsage) -> str:
    model = _code(f"{used.provider[:_NAME_CHARS]} {used.model}", 2 * _NAME_CHARS)
    return (
        f"{used.purpose} with {model}, prompt {_code(used.prompt_version, _NAME_CHARS)}, "
        f"{used.input_tokens} tokens in, {used.output_tokens} out, {used.latency_ms / 1000:.1f} s"
    )


def _rest(items: Sequence[object], shown: int) -> str:
    return str(len(items) - shown) if len(items) > shown else ""


def _words(value: str) -> str:
    return value.replace("_", " ")


def _time(at: datetime) -> str:
    return f"{at.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


def _code(text: str, limit: int = TEXT_CHARS) -> str:
    """``text`` as a code span; empty when there is nothing to see."""
    line = _one_line(text, limit)
    return f"`{line}`" if line else ""


def _one_line(text: str, limit: int = TEXT_CHARS) -> str:
    """No line break, invisible character, web address or backtick, at most ``limit`` long."""
    line = _URL.sub(_LINK, prompt_line(text, limit=limit)).replace("`", "'")
    return prompt_line(line, limit=limit)


def _first_bytes(text: str, limit: int) -> str:
    """As much of ``text`` as fits into ``limit`` bytes."""
    if len(text.encode()) <= limit:
        return text
    return text.encode()[: limit - len("…".encode())].decode(errors="ignore").rstrip() + "…"
