"""The activities of a poll: list the new messages, route each one, move the cursor.

``workflows.poll_workflow`` decides their order, ``workflows.routing`` what a message is, and
``workflows.manager_answers`` handles an answer to an approval request. Each may safely run again:
a routed message has a finished ledger row, a workflow id exists once, and the notices to the
manager go through the same ledger as every other mail (docs/workflow.md).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field
from temporalio import activity
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError

from assistant.domain import action_names, ids
from assistant.domain.models import (
    NEEDS_REVIEW_LABEL,
    ActionRecord,
    ActionStatus,
    ActionType,
    ApprovalMode,
    Email,
    LedgerState,
    NewMessages,
    Outcome,
    PrimaryLabel,
)
from assistant.mail.signals import compute_signals
from assistant.pipeline import reasons
from assistant.pipeline.audit import AuditInput, audit_entry
from assistant.pipeline.run_card import run_summary
from assistant.pipeline.trim import trim_email
from assistant.ports import (
    CursorExpiredError,
    NotFoundError,
    PermanentError,
    TransientError,
)
from assistant.shown_text import cleaner, shown_address
from assistant.store.rules import storable_time
from assistant.workflows.contracts import (
    EMAIL_WORKFLOW,
    EmailWorkflowInput,
)
from assistant.workflows.manager_answers import ManagerAnswers
from assistant.workflows.routing import (
    Ignore,
    IgnoreReason,
    Manager,
    NewEmail,
    RouteKind,
    not_incoming_reason,
    route,
)
from assistant.workflows.side_effects import SideEffects
from assistant.workflows.steps import Steps, temporal_error
from assistant.workflows.tags import RunTags

if TYPE_CHECKING:
    from assistant.workflows.deps import Deps

logger = logging.getLogger(__name__)

MAX_BATCH = 100  # messages one run routes; the rest waits for the next run
FIRST_START = "first_start"  # the name of the stored time of the first poll
BUG_ATTEMPTS = 5  # attempts at a message that fails with an unexpected exception
MAX_STOPS = 10  # runs one message may end early, or miss, before it is given up on


# --------------------------------------------------------------------------- payloads


class Listed(BaseModel):
    """The messages of one run. ``more``: others are waiting, so the cursor must not move."""

    message_ids: list[str]
    cursor: str
    more: bool = False


class Routed(BaseModel):
    """The result of routing one message, kept in its ledger row."""

    kind: RouteKind
    reason: str | None = None  # why it was ignored
    opened_notice_thread: bool = False  # the assistant's own mail to the manager, a new thread


class PollOutcome(StrEnum):
    """How a run ended. ``failed``: it was cut short, not that one message was given up on."""

    OK = "ok"
    SKIPPED_OPEN_CIRCUIT = "skipped_open_circuit"  # the next scheduled run is the retry
    FAILED = "failed"


class PollSummary(BaseModel):
    """The fields of the ``poll_completed`` log line: a contract (docs/operations.md)."""

    outcome: PollOutcome = PollOutcome.OK
    listed: int = 0
    started: int = 0
    signalled: int = 0
    unclear: int = 0
    late: int = 0
    ignored: int = 0
    ignored_reasons: dict[str, int] = Field(default_factory=dict)
    failed: int = 0
    more: bool = False
    duration_ms: int = 0
    error: str | None = None


# --------------------------------------------------------------------------- activities


class PollerActivities:
    """The activities of a poll, beside those of the emails it starts. Register ``all()``."""

    def __init__(
        self,
        deps: Deps,
        *,
        on_poll: Callable[[PollSummary], None] | None = None,
        tag_runs: bool = False,
    ) -> None:
        """``tag_runs``: the namespace has the search attributes of ``workflows.tags``."""
        self._deps = deps
        self._settings = deps.settings
        self._manager = Manager(deps.settings.manager_address, deps.settings.manager_is_inbox)
        self._answers = ManagerAnswers(deps, self._manager)
        # A bug is not retried for the whole budget: the messages behind this one are waiting.
        self._steps = Steps(deps.settings, deps.jitter, bug_attempts=BUG_ATTEMPTS)
        self._effects = SideEffects(deps.store, deps.gmail)
        self._on_poll = on_poll
        self._tag_runs = tag_runs
        self._clean = cleaner(deps.settings)

    def all(self) -> list[Callable[..., Any]]:
        """For the worker. ``PollInboxWorkflow`` also uses ``Activities.load_options``."""
        return [
            self.list_new,
            self.route_message,
            self.give_up_on,
            self.record_failure,
            self.save_cursor,
            self.report_poll,
        ]

    @activity.defn
    async def list_new(self) -> Listed:
        """The messages since the cursor that were not routed yet, oldest first.

        A batch that did not fit is listed again by the next run, from the same cursor: Gmail
        has no cursor for "up to this message".
        """
        async with self._steps.attempt("list_new") as fields:
            store = self._deps.store
            cursor = await store.get_cursor()
            new = await self._new_messages(cursor)
            batch: list[str] = []
            more = False
            for message_id in new.message_ids:
                if await self._is_routed(message_id):
                    continue
                if len(batch) == MAX_BATCH:
                    more = True
                    break
                batch.append(message_id)
            fields["listed"] = len(batch)
            return Listed(message_ids=batch, cursor=new.cursor, more=more)

    @activity.defn
    async def route_message(self, message_id: str) -> Routed:
        """Decide what the message is and act on it; every action may safely run twice."""
        async with self._steps.attempt("route_message", message_id) as fields:
            key = _route_key(message_id)
            entry = await self._deps.store.ledger_begin(key, "route")
            if entry.state is LedgerState.DONE:
                return Routed.model_validate(entry.result)
            routed = await self._route(message_id)
            fields |= {"route": routed.kind.value, "reason": routed.reason}
            await self._remember(message_id, routed.model_dump(mode="json"))
            return routed

    @activity.defn
    async def give_up_on(self, message_id: str) -> bool:
        """Whether this message ended too many runs. Counted in the ledger, so that one
        message Gmail cannot serve does not stop every run at the same place for ever."""
        async with self._steps.attempt("give_up_on", message_id):
            for number in range(1, MAX_STOPS + 1):
                key = ids.ledger_key(message_id, action_names.route_stopped(number))
                stop = await self._deps.store.ledger_begin(key, "stop")
                if stop.state is LedgerState.NEW:
                    return False
            return True

    @activity.defn
    async def record_failure(self, message_id: str, reason: str) -> None:
        """Hand a message that cannot be routed to the manager: the NeedsReview label, best
        effort, and an audit entry. The message then counts as routed."""
        async with self._steps.attempt("record_failure", message_id):
            try:
                if await self._deps.store.get_audit(message_id) is None:
                    await self._record_failure(message_id, reason)
                await self._deps.store.ledger_begin(_route_key(message_id), "route")
                await self._remember(message_id, {"failed": True})
            except PermanentError as error:  # an id the store refuses: the log has to do
                line = {"event": "failure_not_recorded", "message_id": message_id[:100]}
                logger.error(json.dumps(line | {"reason": reason, "error": str(error)}))

    @activity.defn
    async def save_cursor(self, cursor: str) -> None:
        """Move the cursor: everything before it was routed."""
        async with self._steps.attempt("save_cursor"):
            await self._deps.store.set_cursor(cursor)

    @activity.defn
    async def report_poll(self, summary: PollSummary) -> None:
        """The one ``poll_completed`` line of a run."""
        logger.info(json.dumps({"event": "poll_completed", **summary.model_dump(mode="json")}))
        if self._on_poll is not None:
            self._on_poll(summary)

    # ----------------------------------------------------------------- listing

    async def _new_messages(self, cursor: str | None) -> NewMessages:
        store, gmail, now = self._deps.store, self._deps.gmail, self._deps.clock()
        if cursor is None:
            new = await gmail.list_new_messages(None)
            # Before the cursor: a crash in between must not leave a cursor without a first start,
            # which the next poll, perhaps after a long stop, would then set to its own time.
            await store.first_time(FIRST_START, now)
            await store.set_cursor(new.cursor)  # "now" must not move when this run is repeated
            return new
        # Stores the time if the database holds a cursor but no first start.
        first_start = await store.first_time(FIRST_START, now)
        try:
            return await gmail.list_new_messages(cursor)
        except CursorExpiredError:
            return await self._full_sync(cursor, first_start, now)

    async def _full_sync(self, cursor: str, first_start: datetime, now: datetime) -> NewMessages:
        """The recent mail, when Gmail no longer knows the cursor: never from before the
        assistant's first start, which it promised to leave alone.

        The bound is kept until the cursor moves. The mail may take several runs, with an outage
        in between, and a window that moved on meanwhile would drop its oldest messages.
        """
        window = self._settings.full_sync_days
        bound = max(first_start, now - timedelta(days=window))
        since = await self._deps.store.first_time(f"full_sync:{cursor}", bound)
        found = await self._deps.gmail.list_messages_since(since)
        line = {
            "event": "full_sync",
            "window_days": window,
            "since": since.isoformat(),
            "listed": len(found.message_ids),
            "truncated": found.truncated,
        }
        logger.warning(json.dumps(line))
        return found

    # ----------------------------------------------------------------- routing one message

    async def _route(self, message_id: str) -> Routed:
        settings = self._settings
        try:
            email = await self._deps.gmail.get_message(message_id)
        except NotFoundError:
            return Routed(kind=RouteKind.IGNORED, reason="deleted")
        # Before the lookup, which would make the assistant's own request wait for its thread.
        not_incoming = not_incoming_reason(email)
        if not_incoming is not None:
            return Routed(
                kind=RouteKind.IGNORED,
                reason=not_incoming.value,
                opened_notice_thread=not_incoming is IgnoreReason.OWN_MAIL
                and email.thread_id == email.message_id
                and settings.manager_address in email.to,
            )
        signals = compute_signals(
            email,
            internal_domains=settings.internal_domain_list,
            own_address=settings.gmail_address,
        )
        request = await self._answers.request_answered_by(email, signals)
        result = route(
            email,
            signals,
            manager=self._manager,
            pending=request,
            in_notice_thread=request is None and await self._in_notice_thread(email),
        )
        match result:
            case NewEmail():
                await self._start(email)
                return Routed(kind=RouteKind.STARTED)
            case Ignore(reason=reason):
                if reason is IgnoreReason.FILED_AS_SPAM:
                    await self._record_spam(email)
                return Routed(kind=RouteKind.IGNORED, reason=reason.value)
        assert request is not None  # every other route is about it
        return Routed(kind=await self._answers.act_on(result, request, email))

    async def _in_notice_thread(self, email: Email) -> bool:
        """Whether the assistant opened this thread with a notification to the manager. A
        Gmail thread has the id of its first message, and that message was routed before."""
        opened = await self._deps.store.ledger_get(_route_key(email.thread_id))
        return opened is not None and bool((opened.result or {}).get("opened_notice_thread"))

    async def _start(self, email: Email) -> None:
        """Start the email workflow, unless this message has or had one."""
        message_id = email.message_id
        sender = shown_address(email.from_address, self._clean)
        try:
            await activity.client().start_workflow(
                EMAIL_WORKFLOW,
                EmailWorkflowInput(message_id=message_id, tagged=self._tag_runs),
                id=ids.workflow_id(message_id),
                task_queue=activity.info().task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                static_summary=run_summary(sender, self._clean(email.subject)) or None,
                search_attributes=RunTags().attributes() if self._tag_runs else None,
            )
        except WorkflowAlreadyStartedError:
            logger.info(json.dumps({"event": "already_handled", "message_id": message_id}))
        except RPCError as error:
            raise temporal_error("start_workflow", error) from None

    # ----------------------------------------------------------------- bookkeeping

    async def _is_routed(self, message_id: str) -> bool:
        try:
            entry = await self._deps.store.ledger_get(_route_key(message_id))
        except PermanentError:  # refused by the store: routing it fails and is reported
            return False
        return entry is not None and entry.state is LedgerState.DONE

    async def _remember(self, message_id: str, result: dict[str, Any]) -> None:
        """Mark the message as routed. The ledger row goes last: it is what ``_is_routed`` reads."""
        await self._deps.store.mark_processed(message_id)
        await self._deps.store.ledger_complete(_route_key(message_id), result)

    async def _record_spam(self, email: Email) -> None:
        """The audit entry of a message Gmail filed as spam before the assistant saw it. Spam the
        assistant moved there itself has an entry already."""
        if await self._deps.store.get_audit(email.message_id) is not None:
            return
        now = self._deps.clock()
        filed = ActionRecord(
            type=ActionType.MOVE_TO_SPAM,
            mode=ApprovalMode.AUTO,
            status=ActionStatus.SKIPPED,
            detail=reasons.FILED_BY_GMAIL,
        )
        run = AuditInput(
            message_id=email.message_id,
            email=trim_email(email),
            actions=[filed],
            outcome=Outcome.COMPLETED,
        )
        entry = audit_entry(run, now=now, received_at=storable_time(email.date, now))
        # The message had neither a run nor a decision; the label says what Gmail decided.
        changes = {"workflow_id": "", "labels": [PrimaryLabel.SPAM.value]}
        await self._deps.store.upsert_audit(entry.model_copy(update=changes))

    async def _record_failure(self, message_id: str, reason: str) -> None:
        """Label the message, best effort, and write its audit entry without reading it again."""
        label = self._settings.label_prefix + NEEDS_REVIEW_LABEL
        try:
            await self._effects.change_labels(
                message_id, action_names.NEEDS_REVIEW, add=[label], remove=[]
            )
            marked = True
        except (PermanentError, TransientError):
            marked = False
        run = AuditInput(
            message_id=message_id,
            outcome=Outcome.NEEDS_REVIEW if marked else Outcome.FAILED,
            error=reason,
            marked=marked,
        )
        entry = audit_entry(run, now=self._deps.clock())
        await self._deps.store.upsert_audit(entry)


def _route_key(message_id: str) -> str:
    return ids.ledger_key(message_id, action_names.ROUTE)
