"""The inbox poll: one workflow run lists the new messages and routes each of them.

A Temporal Schedule starts ``PollInboxWorkflow`` every few seconds and never two at once
(``assistant.worker``). The cursor moves only after every message of the listing was routed
or its failure was recorded, so a crash repeats work and never loses mail. Repeating is
harmless: a routed message has a finished ledger row, a workflow id exists once, and the
notices to the manager go through the same ledger as every other mail (docs/workflow.md).
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from temporalio import activity, workflow
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    WorkflowAlreadyStartedError,
    is_cancelled_exception,
)
from temporalio.service import RPCError, RPCStatusCode

with workflow.unsafe.imports_passed_through():
    from assistant import pipeline
    from assistant.domain import ids
    from assistant.domain.approval import (
        contains_token,
        is_authentic_manager_reply,
        parse_verdict,
    )
    from assistant.domain.models import (
        NEEDS_REVIEW_LABEL,
        ActionRecord,
        ActionStatus,
        ActionType,
        ApprovalMode,
        ApprovalRequest,
        ApprovalStatus,
        ApprovalVerdict,
        Email,
        LedgerState,
        NewMessages,
        Outcome,
        OutgoingEmail,
        PrimaryLabel,
        Signals,
    )
    from assistant.domain.templates import single_line
    from assistant.google.transport import DEFAULT_TIMEOUT_SECONDS as GOOGLE_CALL_TIMEOUT_SECONDS
    from assistant.mail.parse import strip_quoted_reply
    from assistant.mail.signals import compute_signals
    from assistant.ports import (
        CursorExpiredError,
        NotFoundError,
        PermanentError,
        TransientError,
    )
    from assistant.workflows.activities import Activities, RunOptions, storable_time
    from assistant.workflows.contracts import (
        APPROVAL_SIGNAL,
        EMAIL_WORKFLOW,
        POLL_WORKFLOW,
        ApprovalDecision,
        EmailWorkflowInput,
        email_workflow_id,
    )
    from assistant.workflows.routing import (
        ApprovalReply,
        ApprovalReplyLate,
        ApprovalReplyRepeated,
        ApprovalReplyUnclear,
        Ignore,
        IgnoreReason,
        NewEmail,
        decided_by,
        not_incoming_reason,
        route,
    )

if TYPE_CHECKING:
    from assistant.workflows.deps import Deps

logger = logging.getLogger(__name__)

MAX_BATCH = 100  # messages one run routes; the rest waits for the next run
FIRST_START = "first_start"  # the name of the stored time of the first poll
MAX_CLARIFICATIONS = 3  # questions to the manager per approval request
BUG_ATTEMPTS = 5  # attempts at a message that fails with an unexpected exception
MAX_STOPS = 10  # runs one message may end early, or miss, before it is given up on
ROUTE_BUDGET = timedelta(minutes=2)  # of one message in one run: the others are waiting
# The error types Activities gives a refused call, a rejected sign-in and a passing failure.
_CIRCUIT_OPEN, _ENDPOINT, _TRANSIENT = "CircuitOpen", "EndpointUnavailable", "Transient"
_APPROVAL_TAG = "[assistant approval "  # in the subject of every request and its replies
_RECENT_REQUESTS = 100  # how many of the newest approval requests are searched for a token


# --------------------------------------------------------------------------- payloads


class Listed(BaseModel):
    """The messages of one run. ``more``: others are waiting, so the cursor must not move."""

    message_ids: list[str]
    cursor: str
    more: bool = False


class RouteKind(StrEnum):
    """What became of one message; each value is also a counter of ``PollSummary``."""

    STARTED = "started"  # a new email: its workflow runs
    SIGNALLED = "signalled"  # APPROVE or REJECT, handed to the waiting workflow
    UNCLEAR = "unclear"  # the manager was asked again (or often enough)
    LATE = "late"  # an answer to a closed request
    IGNORED = "ignored"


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


class PollerActivities(Activities):
    """The activities of a poll. They share the steps, the error mapping and the send ledger
    of the email activities; ``all()`` is only what the poll adds to those."""

    def __init__(self, deps: Deps, *, on_poll: Callable[[PollSummary], None] | None = None) -> None:
        super().__init__(deps)
        self._on_poll = on_poll

    def all(self) -> list[Callable[..., Any]]:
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
        async with self._step("list_new") as fields:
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
        async with self._step("route_message", message_id) as fields:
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
        async with self._step("give_up_on", message_id):
            for number in range(1, MAX_STOPS + 1):
                key = ids.ledger_key(message_id, f"route_stopped:{number}")
                stop = await self._deps.store.ledger_begin(key, "stop")
                if stop.state is LedgerState.NEW:
                    return False
            return True

    @activity.defn
    async def record_failure(self, message_id: str, reason: str) -> None:
        """Hand a message that cannot be routed to the manager: the NeedsReview label, best
        effort, and an audit entry. The message then counts as routed."""
        async with self._step("record_failure", message_id):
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
        async with self._step("save_cursor"):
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
        request = await self._request_answered_by(email, signals)
        result = route(
            email,
            signals,
            manager_address=settings.manager_address,
            manager_is_inbox=settings.manager_is_inbox,
            pending=request,
            in_notice_thread=request is None and await self._in_notice_thread(email),
        )
        match result:
            case NewEmail():
                await self._start(message_id)
                return Routed(kind=RouteKind.STARTED)
            case Ignore(reason=reason):
                if reason is IgnoreReason.FILED_AS_SPAM:
                    await self._record_spam(email)
                return Routed(kind=RouteKind.IGNORED, reason=reason.value)
        assert request is not None  # every other route is about it
        match result:
            case ApprovalReply(verdict=verdict) if await self._signal(request, verdict, email):
                return Routed(kind=RouteKind.SIGNALLED)
            case ApprovalReplyRepeated():
                return Routed(kind=RouteKind.SIGNALLED)
            case ApprovalReplyUnclear():
                await self._clarify(request, email)
                return Routed(kind=RouteKind.UNCLEAR)
            case ApprovalReply() | ApprovalReplyLate():
                # The run may have acted on this very answer since the request was read.
                current = await self._deps.store.get_approval(request.request_id) or request
                if decided_by(current, email):
                    return Routed(kind=RouteKind.SIGNALLED)
                await self._tell_late(current, email)
                return Routed(kind=RouteKind.LATE)

    async def _request_answered_by(self, email: Email, signals: Signals) -> ApprovalRequest | None:
        """The approval request the message answers: the one of its thread, unless the manager's
        mail program broke the thread and the mail carries the token of another one."""
        request = await self._request_of_thread(email)
        if request is not None and contains_token(email.subject, email.body_text, request.token):
            return request
        return await self._request_by_token(email, signals) or request

    async def _request_by_token(self, email: Email, signals: Signals) -> ApprovalRequest | None:
        """The one request whose token this mail of the manager carries, for a clear verdict
        only: a forwarded request, or a question about it, is no answer."""
        settings, store = self._settings, self._deps.store
        if not is_authentic_manager_reply(
            email,
            signals,
            manager_address=settings.manager_address,
            manager_is_inbox=settings.manager_is_inbox,
        ):
            return None
        if parse_verdict(strip_quoted_reply(email.body_text)) is ApprovalVerdict.UNCLEAR:
            return None
        for requests in (
            await store.list_approvals(ApprovalStatus.PENDING),
            await store.list_approvals(limit=_RECENT_REQUESTS),
        ):
            named = [r for r in requests if contains_token(email.subject, email.body_text, r.token)]
            if len(named) == 1:
                return named[0]
            if named:  # which one is meant is a guess
                return None
        return None

    async def _request_of_thread(self, email: Email) -> ApprovalRequest | None:
        """The approval request of the message's thread.

        The thread is stored just after the request was mailed. A reply that arrives in
        between (the database was down) must not be taken for a new email, so it waits.
        """
        store = self._deps.store
        request = await store.get_approval_by_thread(email.thread_id)
        if request is not None or _APPROVAL_TAG not in email.subject.casefold():
            return request
        for recent in await store.list_approvals(limit=_RECENT_REQUESTS):
            if recent.approval_thread_id is None and contains_token(
                email.subject, email.body_text, recent.token
            ):
                if recent.status is ApprovalStatus.PENDING:
                    raise TransientError("the thread of this approval request is not stored yet")
                return recent
        return None

    async def _in_notice_thread(self, email: Email) -> bool:
        """Whether the assistant opened this thread with a notification to the manager. A
        Gmail thread has the id of its first message, and that message was routed before."""
        opened = await self._deps.store.ledger_get(_route_key(email.thread_id))
        return opened is not None and bool((opened.result or {}).get("opened_notice_thread"))

    async def _start(self, message_id: str) -> None:
        """Start the email workflow, unless this message has or had one."""
        try:
            await activity.client().start_workflow(
                EMAIL_WORKFLOW,
                EmailWorkflowInput(message_id=message_id),
                id=email_workflow_id(message_id),
                task_queue=activity.info().task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            )
        except WorkflowAlreadyStartedError:
            logger.info(json.dumps({"event": "already_handled", "message_id": message_id}))
        except RPCError as error:
            raise _temporal_error("start_workflow", error) from None

    async def _signal(
        self, request: ApprovalRequest, verdict: ApprovalVerdict, email: Email
    ) -> bool:
        """Hand the verdict to the waiting run; False when that run is over."""
        decision = ApprovalDecision(
            request_id=request.request_id,
            verdict=verdict,
            reply_message_id=email.message_id,
            received_at=email.date,
        )
        handle = activity.client().get_workflow_handle(request.workflow_id)
        try:
            await handle.signal(APPROVAL_SIGNAL, decision)
        except RPCError as error:
            if error.status is RPCStatusCode.NOT_FOUND:
                return False
            raise _temporal_error("signal_workflow", error) from None
        return True

    # ----------------------------------------------------------------- mail to the manager

    async def _clarify(self, request: ApprovalRequest, reply: Email) -> None:
        """Ask the manager again, at most ``MAX_CLARIFICATIONS`` times per request."""
        number = await self._clarification_number(request, reply)
        if number is None:
            return
        expires = request.expires_at.astimezone(ZoneInfo(self._settings.manager_timezone))
        lines = [
            "I could not read your answer, so nothing was done yet.",
            "Reply with only APPROVE or only REJECT on the first line.",
            f"The request expires on {expires:%Y-%m-%d %H:%M %Z}.",
        ]
        await self._answer(request, reply, f"clarification:{number}", lines)

    async def _clarification_number(self, request: ApprovalRequest, reply: Email) -> int | None:
        """Which question this reply gets: the one it already has, else the next free one,
        else None. Each number is a ledger row holding the reply it belongs to."""
        store = self._deps.store
        for number in range(1, MAX_CLARIFICATIONS + 1):
            action = f"approval_clarification_for:{request.request_id}:{number}"
            key = ids.ledger_key(request.message_id, action)
            await store.ledger_begin(key, "clarification")
            await store.ledger_complete(key, {"reply": reply.message_id})  # the first one stays
            taken = await store.ledger_get(key)
            if taken is not None and taken.result == {"reply": reply.message_id}:
                return number
        return None

    async def _tell_late(self, request: ApprovalRequest, reply: Email) -> None:
        """One notice per request, however many answers follow."""
        closed = request.status if request.status is not ApprovalStatus.PENDING else "closed"
        lines = [
            f"This approval request was already {closed} when your answer arrived.",
            "Your answer changed nothing. If something still has to be done, "
            "please handle the email yourself.",
        ]
        await self._answer(request, reply, "late", lines)

    async def _answer(
        self, request: ApprovalRequest, reply: Email, name: str, lines: list[str]
    ) -> None:
        """A short mail in the approval thread, where an answer to it is recognised."""
        action = f"approval_{name}:{request.request_id}"
        _, _, domain = self._settings.gmail_address.rpartition("@")
        parent = reply.rfc822_message_id
        subject = single_line(reply.subject)
        mail = OutgoingEmail(
            to=self._settings.manager_address,
            subject=subject if subject.casefold().startswith("re:") else f"Re: {subject}",
            body_text="\n".join(lines),
            message_id=ids.outgoing_message_id(request.message_id, action, domain),
            thread_id=reply.thread_id,
            in_reply_to=parent,
            references=[parent] if parent else [],
            auto_submitted=True,
        )
        await self._send_once(request.message_id, action, mail)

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
            detail=pipeline.FILED_BY_GMAIL,
        )
        entry = pipeline.audit_entry(
            pipeline.trim_email(email),
            None,
            workflow_id="",  # it had no run
            actions=[filed],
            usage=[],
            outcome=Outcome.COMPLETED,
            error=None,
            now=now,
            received_at=storable_time(email.date, now),
        )
        labels = [PrimaryLabel.SPAM.value]
        await self._deps.store.upsert_audit(entry.model_copy(update={"labels": labels}))

    async def _record_failure(self, message_id: str, reason: str) -> None:
        """Label the message, best effort, and write its audit entry without reading it again."""
        label = self._settings.label_prefix + NEEDS_REVIEW_LABEL
        try:
            await self._change_labels(message_id, "needs_review", add=[label], remove=[])
            marked = True
        except (PermanentError, TransientError):
            marked = False
        now = self._deps.clock()
        entry = pipeline.audit_entry(
            Email(message_id=message_id, thread_id="", from_address="", date=now),
            None,
            workflow_id=email_workflow_id(message_id),
            actions=[],
            usage=[],
            outcome=Outcome.NEEDS_REVIEW if marked else Outcome.FAILED,
            error=reason,
            now=now,
        )
        labels = [NEEDS_REVIEW_LABEL] if marked else []
        await self._deps.store.upsert_audit(entry.model_copy(update={"labels": labels}))

    def _failure(self, error: Exception) -> ApplicationError:
        """As for the email activities, but a bug is not retried for the whole budget: the
        messages behind this one are waiting."""
        failure = super()._failure(error)
        known = isinstance(error, TransientError | PermanentError)
        if known or activity.info().attempt < BUG_ATTEMPTS:
            return failure
        return ApplicationError(failure.message, type="Unexpected", non_retryable=True)


def _route_key(message_id: str) -> str:
    return ids.ledger_key(message_id, "route")


def _temporal_error(operation: str, error: RPCError) -> TransientError:
    """Only the status goes on: the message of the error may quote anything."""
    return TransientError(f"Temporal {operation} failed: {error.status.name}")


# --------------------------------------------------------------------------- workflow


@workflow.defn(name=POLL_WORKFLOW)
class PollInboxWorkflow:
    """One poll of the inbox. It always completes and reports, except when cancelled."""

    def __init__(self) -> None:
        self._options = RunOptions()
        self._summary = PollSummary()
        self._kinds: Counter[str] = Counter()
        self._reasons: Counter[str] = Counter()

    @workflow.run
    async def run(self) -> PollSummary:
        started = workflow.now()
        summary = self._summary
        try:
            await self._poll()
        except ActivityError as error:
            if is_cancelled_exception(error):
                raise
            circuit = _error_type(error) == _CIRCUIT_OPEN
            summary.outcome = PollOutcome.SKIPPED_OPEN_CIRCUIT if circuit else PollOutcome.FAILED
            summary.error = _reason(error)
        summary = summary.model_copy(
            update={
                **self._kinds,
                "ignored_reasons": dict(self._reasons),
                "duration_ms": round((workflow.now() - started) / timedelta(milliseconds=1)),
            }
        )
        await self._run(PollerActivities.report_poll, summary)
        return summary

    async def _poll(self) -> None:
        """List, route each message in order, then move the cursor if nothing is left behind."""
        self._options = await self._run(PollerActivities.load_options)
        listed = await self._google(PollerActivities.list_new)
        self._summary.listed, self._summary.more = len(listed.message_ids), listed.more
        for message_id in listed.message_ids:
            routed = await self._route(message_id)
            if routed is None:
                continue
            self._kinds[routed.kind.value] += 1
            if routed.reason is not None:
                self._reasons[routed.reason] += 1
        if not self._summary.more:
            await self._run(PollerActivities.save_cursor, listed.cursor)

    async def _route(self, message_id: str) -> Routed | None:
        """How the message was routed, or None when it failed for good (recorded) or for now:
        then the cursor stays, so the next run tries it again. A failure that says nothing
        about the message ends the run."""
        try:
            return await self._google(
                PollerActivities.route_message,
                message_id,
                budget=min(self._options.budget, ROUTE_BUDGET),
            )
        except ActivityError as error:
            if is_cancelled_exception(error):
                raise
            # None: the attempts ran into their time limit and none reported an error.
            kind = _error_type(error)
            again = kind in (_CIRCUIT_OPEN, _ENDPOINT, _TRANSIENT, None)
            if again and not await self._run(PollerActivities.give_up_on, message_id):
                if kind != _TRANSIENT:
                    raise
                self._summary.more = True
                return None
            await self._run(PollerActivities.record_failure, message_id, _reason(error))
            self._summary.failed += 1
            return None

    async def _google[T](
        self,
        method: Callable[..., Awaitable[T]],
        *args: Any,
        budget: timedelta | None = None,
    ) -> T:
        """A step that calls Gmail. An open circuit is not retried here: the next scheduled
        run is the retry."""
        retry = self._options.retry
        types = [*(retry.non_retryable_error_types or []), _CIRCUIT_OPEN]
        retry = replace(retry, non_retryable_error_types=types)
        return await self._run(method, *args, retry=retry, budget=budget)

    async def _run[T](
        self,
        method: Callable[..., Awaitable[T]],
        *args: Any,
        retry: Any = None,
        budget: timedelta | None = None,
    ) -> T:
        options = self._options
        return await workflow.execute_activity_method(
            method,
            args=args,
            # One more Google call than an email step: read the message, look for an earlier
            # notice, send the notice.
            start_to_close_timeout=options.io_timeout
            + timedelta(seconds=GOOGLE_CALL_TIMEOUT_SECONDS),
            schedule_to_close_timeout=budget or options.budget,
            retry_policy=retry or options.retry,
        )


def _application_error(error: ActivityError) -> ApplicationError | None:
    """What the activity last failed with, also behind a timeout; None when it never said."""
    cause: BaseException | None = error.cause
    while cause is not None and not isinstance(cause, ApplicationError):
        cause = cause.__cause__
    return cause


def _error_type(error: ActivityError) -> str | None:
    failure = _application_error(error)
    return None if failure is None else failure.type


def _reason(error: ActivityError) -> str:
    failure = _application_error(error)
    detail = str(error.cause or error) if failure is None else f"{failure.type}: {failure.message}"
    return f"{error.activity_type} failed: {detail}"
