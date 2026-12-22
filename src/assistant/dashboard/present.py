"""Pure display helpers for the dashboard templates.

Everything the dashboard shows came from an email or a model, so it is untrusted. Jinja's
autoescape handles markup; these helpers handle what escaping cannot: invisible
characters that reorder or hide text, values too long for a table cell, and the parts of
a URL. Links are built from percent-encoded parts and never from raw text.
"""

from __future__ import annotations

import re
from datetime import datetime
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

from assistant.domain.models import ActionStatus, ActionType, ApprovalStatus, Outcome

ELLIPSIS = "…"

# Control characters other than tab and line breaks; the Unicode direction controls, which
# can make "invoice\u202efdp.exe" read as "invoiceexe.pdf"; and characters that show nothing
# (zero-width space, line separators, word joiner, byte order mark, tags), which can hide
# text. The zero-width joiners stay: emoji and several scripts need them.
_HIDDEN = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200b\u200e\u200f\u2028-\u202e"
    r"\u2060-\u2064\u2066-\u2069\ufeff\U000e0000-\U000e007f]"
)

_ACTION_NAMES = {
    ActionType.APPLY_LABELS: "labels",
    ActionType.ARCHIVE: "archive",
    ActionType.MOVE_TO_SPAM: "spam",
    ActionType.STAR: "star",
    ActionType.SEND_TEMPLATE_REPLY: "template reply",
    ActionType.NOTIFY_MANAGER: "notify manager",
    ActionType.SEND_DRAFTED_REPLY: "drafted reply",
    ActionType.CREATE_CALENDAR_EVENT: "calendar event",
}

type Status = ActionStatus | Outcome | ApprovalStatus

_TONES: dict[Status, str] = {
    ActionStatus.DONE: "ok",
    ActionStatus.APPROVED: "ok",
    ActionStatus.PENDING_APPROVAL: "wait",
    ActionStatus.SKIPPED: "muted",
    ActionStatus.REJECTED: "muted",
    ActionStatus.EXPIRED: "muted",
    ActionStatus.FAILED: "bad",
    Outcome.COMPLETED: "ok",
    Outcome.AWAITING_APPROVAL: "wait",
    Outcome.NEEDS_REVIEW: "attention",
    Outcome.FAILED: "bad",
    ApprovalStatus.PENDING: "wait",
    ApprovalStatus.APPROVED: "ok",
    ApprovalStatus.REJECTED: "muted",
    ApprovalStatus.EXPIRED: "muted",
}


def clean(text: str) -> str:
    """``text`` with control, direction-control and invisible characters shown as visible markers.

    Tab and line breaks stay. The markers make a disguised name visible instead of
    letting it reorder the text around it.
    """
    return _HIDDEN.sub(_marker, text)


def display(text: str, limit: int | None = None) -> str:
    """``text`` cut to ``limit`` characters (ellipsis included), then cleaned."""
    if limit is not None and len(text) > limit:
        text = text[: limit - 1] + ELLIPSIS
    return clean(text)


def local_time(moment: datetime, zone: ZoneInfo) -> str:
    """``moment`` in ``zone`` as ``YYYY-MM-DD HH:MM`` and the zone's abbreviation.

    The abbreviation keeps the repeated hour at the end of daylight saving apart.
    """
    local = moment.astimezone(zone)
    return f"{local:%Y-%m-%d %H:%M} {local.tzname()}"


def email_href(message_id: str) -> str:
    """The dashboard path of one email, with every reserved character percent-encoded."""
    return "/emails/" + quote(message_id, safe="")


def temporal_href(base_url: str, namespace: str, workflow_id: str) -> str | None:
    """The Temporal UI page of one run, or None when ``base_url`` is not an http(s) URL or the
    email had no run."""
    parts = urlsplit(base_url)
    if not workflow_id or parts.scheme not in {"http", "https"} or not parts.netloc:
        return None
    return (
        f"{base_url.rstrip('/')}/namespaces/{quote(namespace, safe='')}"
        f"/workflows/{quote(workflow_id, safe='')}"
    )


def action_name(kind: ActionType) -> str:
    """A short name for an action, for a chip."""
    return _ACTION_NAMES[kind]


def status_text(status: Status) -> str:
    """A status as words: ``pending_approval`` reads ``pending approval``."""
    return status.value.replace("_", " ")


def tone(status: Status) -> str:
    """The colour family of a status; the status is always shown as text as well."""
    return _TONES[status]


def _marker(match: re.Match[str]) -> str:
    return f"[U+{ord(match.group()):04X}]"
