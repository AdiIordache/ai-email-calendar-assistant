"""The activities of the email workflow: the reads, the model calls, the automatic actions and
the audit. The steps of an approval are in ``workflows.approval_steps``.

Each activity is one step Temporal may run more than once. Reads and model calls can
simply run again; labels and mail go through ``side_effects``, which does them once. What to do
and what to write is decided in ``assistant.pipeline``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field
from temporalio import activity
from temporalio.common import RetryPolicy

from assistant.config import LLMProvider, Settings
from assistant.domain import action_names, ids
from assistant.domain.models import (
    NEEDS_REVIEW_LABEL,
    Action,
    ApprovalStatus,
    Classification,
    Decision,
    DraftPurpose,
    Email,
    PrimaryLabel,
    Signals,
    SlotProposal,
    TemplateId,
    TimeSlot,
)
from assistant.llm.bridge import ANSWER_TIMEOUT_SECONDS as BRIDGE_ANSWER_TIMEOUT_SECONDS
from assistant.mail.signals import compute_signals
from assistant.pipeline import decisions, outgoing, reasons
from assistant.pipeline.audit import AuditInput, audit_entry
from assistant.pipeline.decisions import Classified, Decided, Drafted
from assistant.pipeline.trim import trim_email
from assistant.ports import (
    GOOGLE_CALL_TIMEOUT_SECONDS,
    NotFoundError,
    PermanentError,
)
from assistant.resilience.retries import activity_retry_budget, activity_retry_policy
from assistant.shown_text import cleaner, shown_address
from assistant.store.rules import storable_time
from assistant.workflows.audit_log import write_entry
from assistant.workflows.side_effects import SideEffects
from assistant.workflows.steps import ERROR_CHARS, MessageDeletedError, Steps

if TYPE_CHECKING:
    from assistant.workflows.deps import Deps

logger = logging.getLogger(__name__)

# The rest of an attempt beside its network calls: the store, and the wait for the calendar
# lock (ports.LOCK_WAIT_SECONDS).
_TIMEOUT_MARGIN_SECONDS = 30
# The development bridge heartbeats at every poll while it waits for a hand-written answer; a
# missing heartbeat means the worker is gone.
_BRIDGE_HEARTBEAT = timedelta(minutes=2)
_LIMIT_WINDOW = timedelta(days=1)  # over which the limits per sender count
# How long a proposed time stays held while its reply is drafted; then the approval request
# holds it. A run that never gets to ask gives the time back after this.
_HOLD = timedelta(minutes=15)
# Suspicious links kept in history. A finding holds the whole URL, which the sender writes:
# unbounded, one mail could exceed Temporal's payload limit (2 MB) and never be processed.
_MAX_FINDINGS = 50
_FINDING_CHARS = 1000


# --------------------------------------------------------------------------- payloads


class RunOptions(BaseModel):
    """The timing of one run, read from the settings once and then kept in its history: a
    configuration change applies to new runs and never disturbs a waiting one.

    The defaults are only used by a run that could not load its options.
    """

    retry: RetryPolicy = Field(
        default_factory=lambda: RetryPolicy(
            maximum_interval=timedelta(minutes=5), non_retryable_error_types=["PermanentError"]
        )
    )
    budget: timedelta = timedelta(hours=1)
    io_timeout: timedelta = timedelta(seconds=150)
    model_timeout: timedelta = timedelta(seconds=210)
    model_heartbeat: timedelta | None = None
    reminder_after: timedelta = timedelta(hours=24)


class Fetched(BaseModel):
    """The trimmed email and the signals computed on the full one."""

    email: Email
    signals: Signals
    # For the run's card in the Temporal UI, cleaned here because a workflow knows no settings and
    # so none of the secrets to hide. Empty in a history from before there were cards.
    shown_sender: str = ""
    shown_subject: str = ""


# --------------------------------------------------------------------------- activities


class Activities:
    """The steps but those of an approval, built on the ports in ``deps``. Register ``all()``."""

    def __init__(self, deps: Deps) -> None:
        self._deps = deps
        self._settings = deps.settings
        self._calendar_lock = ids.calendar_lock(deps.settings.google_calendar_id)
        self._steps = Steps(deps.settings, deps.jitter)
        self._effects = SideEffects(deps.store, deps.gmail)
        self._clean = cleaner(deps.settings)

    def all(self) -> list[Callable[..., Any]]:
        """Every activity, for the worker."""
        return [
            self.load_options,
            self.fetch_and_analyse,
            self.classify,
            self.decide,
            self.draft,
            self.change_labels,
            self.mark_needs_review,
            self.send_template_reply,
            self.notify_manager,
            self.write_audit,
        ]

    # ----------------------------------------------------------------- read and decide

    @activity.defn
    async def load_options(self) -> RunOptions:
        """The timeouts, the retry policy and the reminder time of this run."""
        async with self._steps.attempt("load_options"):
            return _run_options(self._settings)

    @activity.defn
    async def fetch_and_analyse(self, message_id: str) -> Fetched | None:
        """The email and its signals; None when the message was deleted meanwhile.

        Signals are computed before trimming, which can cut a link or header they need.
        """
        async with self._steps.attempt("fetch_and_analyse", message_id):
            try:
                email = await self._deps.gmail.get_message(message_id)
            except NotFoundError:
                return None
            signals = compute_signals(
                email,
                internal_domains=self._settings.internal_domain_list,
                own_address=self._settings.gmail_address,
            )
            findings = [f[:_FINDING_CHARS] for f in signals.suspicious_links[:_MAX_FINDINGS]]
            return Fetched(
                email=trim_email(email),
                signals=signals.model_copy(update={"suspicious_links": findings}),
                shown_sender=shown_address(email.from_address, self._clean),
                shown_subject=self._clean(email.subject),
            )

    @activity.defn
    async def classify(self, message_id: str, signals: Signals) -> Classified | None:
        """Model call 1, on the full email (history only holds the trimmed copy); None when
        the message was deleted meanwhile."""
        async with self._steps.attempt("classify", message_id):
            try:
                email = await self._deps.gmail.get_message(message_id)
            except NotFoundError:
                return None
            classified = await decisions.classify(
                email, signals, llm=self._deps.llm, settings=self._settings
            )
            shown = self._clean(classified.classification.summary)
            return classified.model_copy(update={"shown_summary": shown})

    @activity.defn
    async def decide(
        self, email: Email, signals: Signals, classification: Classification
    ) -> Decided:
        """Guardrails, policy and, for a meeting, the slot search in the calendar."""
        async with self._steps.attempt("decide", email.message_id):
            now = self._deps.clock()
            decide = partial(
                decisions.decide,
                email,
                signals,
                classification,
                auto_reply_block=await self._auto_reply_block(email, now),
                calendar=self._deps.calendar,
                now=now,
                settings=self._settings,
            )
            if classification.primary_label is not PrimaryLabel.MEETING_REQUEST:
                return await decide()
            # One meeting at a time, so that two requests decided together see each other.
            async with self._deps.store.lock(self._calendar_lock):
                decided = await decide(held=await self._held_slots(email.message_id, now))
                slot = decided.proposal.slot if decided.proposal else None
                if slot is not None:
                    await self._deps.store.hold_slot(email.message_id, slot, now + _HOLD)
            return decided

    @activity.defn
    async def draft(
        self,
        email: Email,
        decision: Decision,
        purpose: DraftPurpose,
        proposal: SlotProposal | None,
    ) -> Drafted:
        """Model call 2: the reply the manager will be asked to approve."""
        async with self._steps.attempt("draft", email.message_id):
            drafted = await decisions.draft(
                email, decision, purpose, proposal, llm=self._deps.llm, settings=self._settings
            )
            mail = outgoing.drafted_reply(email, drafted.draft, settings=self._settings)
            if not mail.body_text.strip():
                raise PermanentError("the model wrote an empty reply")
            return drafted

    async def _held_slots(self, message_id: str, now: datetime) -> list[TimeSlot]:
        """The times other messages would take: proposed a moment ago, or waiting for the
        manager's answer. Holds are read first, since a request replaces its hold."""
        store = self._deps.store
        held = await store.held_slots(now)
        slots = [slot for holder, slot in held.items() if holder != message_id]
        for request in await store.list_approvals(ApprovalStatus.PENDING):
            event = request.event
            if event and request.message_id != message_id and request.expires_at > now:
                slots.append(TimeSlot(start=event.start, end=event.end))
        return slots

    async def _auto_reply_block(self, email: Email, now: datetime) -> str | None:
        """Why this email gets no automatic reply, or None. An address the store refuses
        (over-long: the sender writes it) gets none: the limit cannot be kept for it. The rest
        of the plan goes on."""
        store = self._deps.store
        try:
            replies = await store.count_auto_replies(email.from_address, now - _LIMIT_WINDOW)
        except PermanentError as error:
            line = {"event": "auto_reply_lookup_refused", "message_id": email.message_id}
            logger.warning(json.dumps(line | {"error": str(error)[:ERROR_CHARS]}))
            return reasons.SENDER_ADDRESS_TOO_LONG
        answered = await store.ledger_get(ids.auto_reply_key(email.thread_id))
        if answered is not None and answered.kind != _auto_reply_kind(email):
            return reasons.ONE_AUTO_REPLY_PER_THREAD
        if replies >= self._settings.auto_reply_daily_limit:
            return reasons.AUTO_REPLY_LIMIT_REACHED
        return None

    async def _reserve_auto_reply(self, email: Email) -> str | None:
        """Take the reply's place under both limits before it is sent; why not, or None. The
        plan was made earlier: other mails of the sender may have been answered since."""
        store, now = self._deps.store, self._deps.clock()
        if not await store.reserve_auto_reply(
            email.message_id,
            email.from_address,
            now,
            since=now - _LIMIT_WINDOW,
            limit=self._settings.auto_reply_daily_limit,
        ):
            return reasons.AUTO_REPLY_LIMIT_REACHED
        kind = _auto_reply_kind(email)
        answered = await store.ledger_begin(ids.auto_reply_key(email.thread_id), kind)
        return None if answered.kind == kind else reasons.ONE_AUTO_REPLY_PER_THREAD

    # ----------------------------------------------------------------- automatic actions

    @activity.defn
    async def change_labels(self, message_id: str, action: Action) -> None:
        """Labels, archive, spam and star: idempotent in Gmail, so in flight means again."""
        async with self._steps.attempt("change_labels", message_id, action=action.type.value):
            try:
                await self._effects.change_labels(
                    message_id,
                    action.type.value,
                    add=action.add_labels,
                    remove=action.remove_labels,
                )
            except NotFoundError:
                raise MessageDeletedError("the message was deleted") from None

    @activity.defn
    async def mark_needs_review(self, message_id: str) -> None:
        """The label that hands a message the run could not finish to the manager. Without a
        ledger row: applying it again is harmless, and it must not need the database, whose
        failure may be the reason for it."""
        async with self._steps.attempt("mark_needs_review", message_id):
            label = self._settings.label_prefix + NEEDS_REVIEW_LABEL
            await self._deps.gmail.modify_labels(message_id, [label], [])

    @activity.defn
    async def send_template_reply(
        self, email: Email, decision: Decision, template: TemplateId
    ) -> str | None:
        """The automatic fixed-text reply, or why it was held back: at most one per thread and
        a limited number per sender and day."""
        async with self._steps.attempt(
            "send_template_reply", email.message_id, action=template.value
        ) as fields:
            mail = outgoing.template_reply(email, decision, template, settings=self._settings)
            held_back = await self._reserve_auto_reply(email)
            if held_back is not None:
                fields["held_back"] = held_back
                return held_back
            sent = await self._effects.send(email.message_id, action_names.TEMPLATE_REPLY, mail)
            await self._deps.store.ledger_complete(
                ids.auto_reply_key(email.thread_id), sent.model_dump(mode="json")
            )
            return None

    @activity.defn
    async def notify_manager(self, email: Email, decision: Decision) -> str | None:
        """The note that an urgent email arrived, or why it was held back: a limited number per
        sender and day, or a machine that answers each one would keep it going."""
        async with self._steps.attempt("notify_manager", email.message_id) as fields:
            mail = outgoing.manager_notification(email, decision, settings=self._settings)
            held_back = await self._reserve_notice(email)
            if held_back is not None:
                fields["held_back"] = held_back
                return held_back
            await self._effects.send(email.message_id, action_names.NOTIFY_MANAGER, mail)
            return None

    async def _reserve_notice(self, email: Email) -> str | None:
        """Count the notice under the sender's daily limit before it is sent; why not, or None."""
        now = self._deps.clock()
        try:
            reserved = await self._deps.store.reserve_notice(
                email.message_id,
                email.from_address,
                now,
                since=now - _LIMIT_WINDOW,
                limit=self._settings.notify_daily_limit,
            )
        except PermanentError:  # over-long: the limit cannot be kept for it
            return reasons.SENDER_ADDRESS_TOO_LONG
        return None if reserved else reasons.NOTICE_LIMIT_REACHED

    # ----------------------------------------------------------------- audit

    @activity.defn
    async def write_audit(self, entry: AuditInput) -> None:
        """Replace the message's audit entry.

        The store ignores an entry older than the one it has, and the clocks of two workers
        can differ, so a later entry is always given a later time.
        """
        async with self._steps.attempt(
            "write_audit",
            entry.message_id,
            result=entry.outcome.value,
            actions={a.type.value: a.status.value for a in entry.actions},
        ) as fields:
            now = self._deps.clock()
            previous = await self._deps.store.get_audit(entry.message_id)
            if previous is not None:
                now = max(now, previous.updated_at + timedelta(microseconds=1))
            received_at = storable_time(entry.email.date, now) if entry.email else None
            audit = audit_entry(entry, now=now, received_at=received_at)
            fields["labels"] = audit.labels
            fields["block_reasons"] = audit.block_reasons
            await write_entry(self._deps.store, audit)


# --------------------------------------------------------------------------- helpers


def _auto_reply_kind(email: Email) -> str:
    """The kind of the ledger row for a thread's automatic reply: it names the email whose
    reply took the place, so a repeated step recognises its own."""
    return f"auto_reply:{email.message_id}"


def _run_options(settings: Settings) -> RunOptions:
    bridge = settings.llm_provider is LLMProvider.BRIDGE
    # One attempt may ask the primary endpoint and then the fallback.
    model_seconds = BRIDGE_ANSWER_TIMEOUT_SECONDS if bridge else 2 * settings.llm_timeout_seconds
    return RunOptions(
        retry=activity_retry_policy(settings),
        budget=activity_retry_budget(settings),
        # Look for an earlier send, then send: two Google calls, each with its own timeout.
        io_timeout=timedelta(seconds=2 * GOOGLE_CALL_TIMEOUT_SECONDS + _TIMEOUT_MARGIN_SECONDS),
        model_timeout=timedelta(
            seconds=GOOGLE_CALL_TIMEOUT_SECONDS + model_seconds + _TIMEOUT_MARGIN_SECONDS
        ),
        model_heartbeat=_BRIDGE_HEARTBEAT if bridge else None,
        reminder_after=timedelta(hours=settings.approval_reminder_hours),
    )
