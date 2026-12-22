"""The dry run: what the assistant would do with an email, without doing it.

It runs the code of the workflow's first steps (parse, signals, model call, guardrails, policy) and
stops before the first action. It is given no mailbox, no calendar and no store, so there is
nothing it could change; the model call costs what it always costs.
"""

from __future__ import annotations

from datetime import datetime

from mcp.server.mcpserver.exceptions import ToolError

from assistant.bounded_wait import answer_in_time
from assistant.config import Settings
from assistant.domain.models import BusyEvent, CalendarEvent, Email, Signals
from assistant.mail.parse import parse_rfc822
from assistant.mail.signals import compute_signals
from assistant.mcp_server.results import TriageResult
from assistant.monitoring.text import Clean
from assistant.pipeline.decisions import Classified, Decided, classify, decide
from assistant.ports import CalendarPort, LLMClient, PermanentError, TransientError

NEEDS_A_MODEL = (
    "the dry run needs a real model provider: with LLM_PROVIDER=bridge a person types the answers"
)
NO_SENDER = (
    "raw_message must be a whole email: header lines with at least From, an empty line, the text"
)
MODEL_FAILED = "the model gave no usable answer; the log of the MCP server says why"

NOTHING_DONE = (
    "Nothing was labelled, sent, booked or recorded. The limits on automatic mail per sender and "
    "thread were not checked."
)
NO_CALENDAR = (
    "The calendar was not read: the plan is the one for a calendar without events. In a real run a "
    "busy time leads to a reply that offers other times instead."
)
NO_DRAFT = "The reply was not written. It would be drafted and shown to the manager for approval."

_ID = "dry-run"  # stands for the Gmail ids of the message
_MAX_FINDINGS = 20


class _NoCalendar(CalendarPort):
    """Stands in for the calendar: reading it takes Google credentials that can also write."""

    async def list_events(self, start: datetime, end: datetime) -> list[BusyEvent]:
        return []

    async def create_event(self, event: CalendarEvent) -> str:
        raise PermanentError("a dry run books nothing")

    async def event_exists(self, event_id: str) -> bool:
        return False


async def triage(
    raw_message: str, *, llm: LLMClient | None, settings: Settings, now: datetime, clean: Clean
) -> TriageResult:
    """The decision for ``raw_message``, as if Gmail had received it ``now``. ``ToolError`` when
    it is no email or the model does not answer; ``llm`` is None for the development bridge."""
    if llm is None:
        raise ToolError(NEEDS_A_MODEL)
    email = parse_rfc822(
        raw_message.lstrip().encode(errors="replace"),
        message_id=_ID,
        thread_id=_ID,
        label_ids=[],
        internal_date=now,
    )
    if "@" not in email.from_address:
        raise ToolError(NO_SENDER)
    signals = compute_signals(
        email, internal_domains=settings.internal_domain_list, own_address=settings.gmail_address
    )
    try:
        classified, decided = await answer_in_time(
            _decide(email, signals, llm=llm, settings=settings, now=now),
            model_seconds(settings),
            too_late="the model did not answer in time",
        )
    except (TransientError, PermanentError) as error:
        raise ToolError(MODEL_FAILED) from error
    decision = decided.decision
    return TriageResult(
        label=decision.primary_label,
        urgent=decision.urgent,
        needs_review=decision.needs_review,
        confidence=classified.classification.confidence,
        summary=clean(decision.summary),
        signals=_shown(signals, clean),
        guardrail_changes=decision.overrides,
        held_back_because=decided.held_back,
        plan=decided.plan.actions,
        model_calls=[classified.usage],
        notes=_notes(decided),
    )


def model_seconds(settings: Settings) -> float:
    """How long the model may take: one call may ask the primary endpoint and then the fallback."""
    return 2 * settings.llm_timeout_seconds + 5


async def _decide(
    email: Email, signals: Signals, *, llm: LLMClient, settings: Settings, now: datetime
) -> tuple[Classified, Decided]:
    classified = await classify(email, signals, llm=llm, settings=settings)
    decided = await decide(
        email,
        signals,
        classified.classification,
        auto_reply_block=None,
        calendar=_NoCalendar(),
        now=now,
        settings=settings,
    )
    return classified, decided


def _shown(signals: Signals, clean: Clean) -> Signals:
    return signals.model_copy(
        update={
            "sender_domain": clean(signals.sender_domain),
            "suspicious_links": [clean(f) for f in signals.suspicious_links[:_MAX_FINDINGS]],
        }
    )


def _notes(decided: Decided) -> list[str]:
    notes = [NOTHING_DONE]
    if decided.proposal is not None:
        notes.append(NO_CALENDAR)
    if any(action.draft_purpose for action in decided.plan.actions):
        notes.append(NO_DRAFT)
    return notes
