"""The durable workflow that handles one email, from the fetch to the audit entry.

Orchestration only (docs/workflow.md): it calls activities in order, waits for the
manager, and turns any final failure into a normal ending. It decides nothing about the
email and reads no settings, clock or network, so replaying its history repeats it exactly.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from temporalio import workflow
from temporalio.exceptions import (
    ActivityError,
    RetryState,
    is_cancelled_exception,
)

with workflow.unsafe.imports_passed_through():
    from assistant.domain.approval import VERDICT_STATUS
    from assistant.domain.models import (
        Action,
        ActionRecord,
        ActionStatus,
        ActionType,
        ApprovalMode,
        ApprovalRequest,
        ApprovalStatus,
        ModelUsage,
        Outcome,
    )
    from assistant.pipeline.audit import AuditInput, plan_needs_review
    from assistant.pipeline.decisions import Decided, Drafted
    from assistant.pipeline.outgoing import NoticeKind
    from assistant.pipeline.reasons import (
        APPROVED_TIME_TAKEN,
        OFFERED_TIME_TAKEN,
        REQUEST_WITHDRAWN,
    )
    from assistant.pipeline.run_card import RunState, run_card
    from assistant.workflows.activities import (
        Activities,
        Fetched,
        RunOptions,
    )
    from assistant.workflows.approval_steps import ApprovalActivities
    from assistant.workflows.contracts import (
        APPROVAL_SIGNAL,
        EMAIL_WORKFLOW,
        STATUS_QUERY,
        ApprovalDecision,
        EmailWorkflowInput,
        EmailWorkflowResult,
        EmailWorkflowStatus,
    )
    from assistant.workflows.steps import MESSAGE_DELETED, application_error, failure_reason
    from assistant.workflows.tags import RunTags

_NOT_REACHED = "not reached: an earlier step failed"
# The step kept failing until its time or its attempts were used up; it was not refused.
_OUT_OF_BUDGET = (RetryState.TIMEOUT, RetryState.MAXIMUM_ATTEMPTS_REACHED)
_DELETED_NOTE = "The message was deleted before the assistant could process it."


class _StepFailed(Exception):
    """A step ended without its effect for a reason that is not an activity error."""


@workflow.defn(name=EMAIL_WORKFLOW)
class EmailWorkflow:
    """One run per Gmail message; its id is ``ids.workflow_id``."""

    def __init__(self) -> None:
        self._message_id = ""
        self._stage = "classifying"
        self._options = RunOptions()
        self._fetched: Fetched | None = None
        self._decided: Decided | None = None
        self._records: list[ActionRecord] = []  # one per action of the plan, in its order
        self._usage: list[ModelUsage] = []
        self._request: ApprovalRequest | None = None
        self._status = ApprovalStatus.PENDING
        self._failure_notice = NoticeKind.NOT_CARRIED_OUT
        self._held_back: list[str] = []  # reasons found while carrying out the plan
        self._retried_steps: list[str] = []  # steps that needed a second retry budget
        self._decisions: list[ApprovalDecision] = []  # every signal, in arrival order
        self._summary = ""  # the model's, cleaned to be shown
        self._error: str | None = None  # why the run could not go on
        self._note: str | None = None
        self._tagged = False
        self._tags = RunTags()  # what the run's search attributes say

    # ----------------------------------------------------------------- outside interface

    @workflow.run
    async def run(self, start: EmailWorkflowInput) -> EmailWorkflowResult:
        self._message_id = start.message_id
        self._tagged = start.tagged
        try:
            outcome = await self._handle()
        except (ActivityError, _StepFailed) as error:
            if is_cancelled_exception(error):  # an operator cancelled the run
                raise
            if _message_deleted(error):
                outcome = await self._end_deleted()
            else:
                outcome = await self._end_failed(_reason(error))
        self._stage = "done"
        self._show(outcome)
        return EmailWorkflowResult(message_id=self._message_id, outcome=outcome)

    @workflow.signal(name=APPROVAL_SIGNAL)
    def approval_decision(self, decision: ApprovalDecision) -> None:
        """Keep the answer; it may arrive before the run waits for it."""
        already_answered = self._first_decision() is not None
        self._decisions.append(decision)
        if self._request is not None and (already_answered or self._first_decision() is None):
            self._log("approval_signal_ignored", reply_message_id=decision.reply_message_id)

    @workflow.query(name=STATUS_QUERY)
    def status(self) -> EmailWorkflowStatus:
        """Where the run is, for an operator in the Temporal UI."""
        request_id = self._request.request_id if self._request else None
        return EmailWorkflowStatus(stage=self._stage, request_id=request_id)

    # ----------------------------------------------------------------- the steps

    async def _handle(self) -> Outcome:
        self._options = await self._io(Activities.load_options)
        self._fetched = await self._io(Activities.fetch_and_analyse, self._message_id)
        if self._fetched is None:
            return await self._end_deleted()
        self._show()
        email, signals = self._fetched.email, self._fetched.signals
        classified = await self._model(Activities.classify, self._message_id, signals)
        if classified is None:
            return await self._end_deleted()
        self._usage.append(classified.usage)
        self._summary = classified.shown_summary
        decided = await self._io(Activities.decide, email, signals, classified.classification)
        self._decided = decided
        self._records = [
            ActionRecord(type=action.type, mode=action.mode, status=ActionStatus.SKIPPED)
            for action in decided.plan.actions
        ]

        self._stage = "acting"
        self._show()
        for index, action in self._actions(ApprovalMode.AUTO):
            await self._perform(index, self._automatic(action, self._fetched, decided))
        if decided.plan.gated():
            return await self._ask_and_execute(self._fetched, decided)
        return await self._end(self._outcome(decided))

    async def _automatic(self, action: Action, fetched: Fetched, decided: Decided) -> str | None:
        """Carry out one automatic action; why it was held back, or None."""
        match action.type:
            case ActionType.SEND_TEMPLATE_REPLY if action.template is not None:
                return await self._io(
                    Activities.send_template_reply,
                    fetched.email,
                    decided.decision,
                    action.template,
                )
            case ActionType.NOTIFY_MANAGER:
                return await self._io(Activities.notify_manager, fetched.email, decided.decision)
            case (
                ActionType.APPLY_LABELS
                | ActionType.ARCHIVE
                | ActionType.MOVE_TO_SPAM
                | ActionType.STAR
            ):
                await self._io(
                    Activities.change_labels, self._message_id, action, title=action.type
                )
            case _:  # the policy never plans it; refused here so it can never run ungated
                raise _StepFailed(f"{action.type.value} cannot run without approval")
        return None

    async def _ask_and_execute(self, fetched: Fetched, decided: Decided) -> Outcome:
        """Ask the manager, wait for the answer or the expiry, record it, and carry out the
        gated actions only if the recorded status is approved."""
        drafted = await self._draft(fetched, decided)
        self._request = await self._io(
            ApprovalActivities.prepare_approval,
            fetched.email,
            decided,
            drafted,
            str(workflow.uuid4()),
        )
        request = self._request
        # Deadlines count from here on this clock, whatever the worker's clock says.
        prepared_at = workflow.now()
        await self._io(ApprovalActivities.send_approval_request, request, fetched.email, decided)
        self._stage = "awaiting_approval"
        self._mark_gated(ActionStatus.PENDING_APPROVAL)
        self._show(Outcome.AWAITING_APPROVAL)
        # The request is out: an audit entry that cannot be written must not lose the answer.
        await self._best_effort(self._audit(Outcome.AWAITING_APPROVAL))
        expires_at = prepared_at + (request.expires_at - request.created_at)
        reminder = asyncio.create_task(
            self._remind(request, prepared_at + self._options.reminder_after, expires_at)
        )
        try:
            answer = await self._wait_for_answer(expires_at)
        finally:
            reminder.cancel()
        wanted = VERDICT_STATUS[answer.verdict] if answer else ApprovalStatus.EXPIRED
        decided_at = answer.received_at if answer else request.expires_at

        self._mark_gated(ActionStatus(wanted.value))
        # Set before it is recorded: if recording fails, the request must not count as unanswered,
        # which would withdraw it.
        self._status = wanted
        # The store's answer is the one that counts: a decision is recorded once.
        self._status = await self._io(
            ApprovalActivities.record_decision,
            request.request_id,
            wanted,
            decided_at,
            title=wanted,
        )
        self._mark_gated(ActionStatus(self._status.value))
        self._show()
        if self._status is ApprovalStatus.APPROVED:
            self._stage = "executing_approved"
            await self._execute(request, fetched, decided)
            return await self._end(Outcome.COMPLETED)
        if self._status is ApprovalStatus.REJECTED:
            return await self._end(Outcome.COMPLETED)
        await self._best_effort(self._notice(request, NoticeKind.EXPIRED))
        return await self._end(self._outcome(decided))

    async def _draft(self, fetched: Fetched, decided: Decided) -> Drafted | None:
        """The model-written reply, when the plan holds one."""
        for action in decided.plan.gated():
            if action.draft_purpose is not None:
                drafted = await self._model(
                    Activities.draft,
                    fetched.email,
                    decided.decision,
                    action.draft_purpose,
                    decided.proposal,
                )
                self._usage.append(drafted.usage)
                return drafted
        return None

    async def _execute(self, request: ApprovalRequest, fetched: Fetched, decided: Decided) -> None:
        """The approved actions in order; the first that fails ends the execution."""
        for index, action in self._actions(ApprovalMode.APPROVAL):
            if action.type is ActionType.CREATE_CALENDAR_EVENT:
                await self._perform(index, self._book(request))
            else:
                await self._perform(index, self._reply(request, fetched, decided))

    async def _book(self, request: ApprovalRequest) -> None:
        booking = await self._io(ApprovalActivities.book_event, request.request_id)
        if not booking.booked:
            self._failure_notice = NoticeKind.SLOT_TAKEN
            self._held_back.append(APPROVED_TIME_TAKEN)
            raise _StepFailed(booking.detail or "the time is no longer free")

    async def _reply(self, request: ApprovalRequest, fetched: Fetched, decided: Decided) -> None:
        problem = await self._io(
            ApprovalActivities.send_approved_reply, request.request_id, fetched.email, decided
        )
        if problem is not None:
            self._failure_notice = NoticeKind.OFFER_OUTDATED
            self._held_back.append(OFFERED_TIME_TAKEN)
            raise _StepFailed(problem)

    # ----------------------------------------------------------------- waiting

    def _first_decision(self) -> ApprovalDecision | None:
        """The first signal that approves or rejects this run's request."""
        if self._request is None:
            return None
        for decision in self._decisions:
            if (
                decision.request_id == self._request.request_id
                and decision.verdict in VERDICT_STATUS
            ):
                return decision
        return None

    async def _wait_for_answer(self, expires_at: datetime) -> ApprovalDecision | None:
        """The answer, or None at the expiry. It may have arrived before the wait began."""
        left = max(expires_at - workflow.now(), timedelta(0))
        with suppress(TimeoutError):
            await workflow.wait_condition(lambda: self._first_decision() is not None, timeout=left)
        return self._first_decision()

    async def _remind(self, request: ApprovalRequest, due: datetime, expires_at: datetime) -> None:
        """One reminder, beside the wait, so an answer never waits for a mail to go out."""
        if due >= expires_at:
            return
        await workflow.sleep(max(due - workflow.now(), timedelta(0)))
        await self._best_effort(self._notice(request, NoticeKind.REMINDER))

    async def _notice(self, request: ApprovalRequest, kind: NoticeKind) -> None:
        assert self._fetched is not None
        gated = [r for r in self._records if r.mode is ApprovalMode.APPROVAL]
        await self._io(
            ApprovalActivities.send_notice,
            request.request_id,
            self._fetched.email,
            kind,
            gated,
            title=kind,
        )

    # ----------------------------------------------------------------- endings

    def _outcome(self, decided: Decided) -> Outcome:
        """Completed, unless the plan itself hands the message to the manager."""
        return Outcome.NEEDS_REVIEW if plan_needs_review(decided.plan) else Outcome.COMPLETED

    async def _end_deleted(self) -> Outcome:
        self._note = _DELETED_NOTE
        return await self._end(Outcome.COMPLETED)

    async def _end_failed(self, reason: str) -> Outcome:
        """Hand the message to the manager. Each step here is best effort: a second failure
        must not hide the first, nor keep the run alive."""
        self._error = reason
        for index, record in enumerate(self._records):
            if record.status in (ActionStatus.PENDING_APPROVAL, ActionStatus.APPROVED):
                self._mark(index, ActionStatus.SKIPPED, _NOT_REACHED)
        request = self._request
        if request is not None and self._status is ApprovalStatus.APPROVED:
            await self._best_effort(self._notice(request, self._failure_notice))
        elif request is not None and self._status is ApprovalStatus.PENDING:
            # Nobody waits for this answer any more. The request may have reached the manager,
            # even when the step that mails it failed, so closing it is not enough.
            closed = self._io(
                ApprovalActivities.record_decision,
                request.request_id,
                ApprovalStatus.EXPIRED,
                workflow.now(),
                title=ApprovalStatus.EXPIRED,
            )
            if await self._best_effort(closed):
                self._held_back.append(REQUEST_WITHDRAWN)
                await self._best_effort(self._notice(request, NoticeKind.WITHDRAWN))
            self._status = ApprovalStatus.EXPIRED
        marked = await self._best_effort(self._io(Activities.mark_needs_review, self._message_id))
        outcome = Outcome.NEEDS_REVIEW if marked else Outcome.FAILED
        return await self._end(outcome, marked=marked)

    async def _end(self, outcome: Outcome, *, marked: bool = False) -> Outcome:
        """The final audit entry. Without it nobody would see the result, so the run then
        counts as failed; the reason is in the history."""
        written = await self._best_effort(self._audit(outcome, marked=marked))
        return outcome if written else Outcome.FAILED

    async def _audit(self, outcome: Outcome, *, marked: bool = False) -> None:
        """Write the audit entry. ``marked``: the message got the NeedsReview label."""
        entry = AuditInput(
            message_id=self._message_id,
            email=self._fetched.email if self._fetched else None,
            decided=self._decided,
            actions=self._records,
            usage=self._usage,
            outcome=outcome,
            held_back=self._held_back,
            retried_steps=self._retried_steps,
            error=self._error,
            note=self._note,
            marked=marked,
        )
        await self._io(Activities.write_audit, entry, title=outcome)

    # ----------------------------------------------------------------- what Temporal shows

    def _show(self, outcome: Outcome | None = None) -> None:
        """Bring the run's details card and its search attributes up to date; no outcome means in
        progress. The card is no part of the history: the UI asks a worker for it."""
        try:
            workflow.set_current_details(run_card(self._state(outcome)))
        except Exception as error:  # a bug in the card must not stop the run
            self._log("run_card_failed", error=type(error).__name__)
        if self._tagged:  # else the namespace lacks the attributes
            decision = self._decided.decision if self._decided else None
            tags = RunTags(
                category=decision.primary_label if decision else None,
                outcome=outcome,
                approval=self._status if self._request else None,
                urgent=decision.urgent if decision else False,
            )
            workflow.upsert_search_attributes(tags.changes_since(self._tags))
            self._tags = tags

    def _state(self, outcome: Outcome | None) -> RunState:
        """What the card shows."""
        fetched, decided, request = self._fetched, self._decided, self._request
        return RunState(
            sender=fetched.shown_sender if fetched else "",
            subject=fetched.shown_subject if fetched else "",
            label=decided.decision.primary_label.value if decided else None,
            urgent=decided.decision.urgent if decided else False,
            summary=self._summary,
            actions=self._records,
            approval=self._status if request else None,
            asked_at=request.created_at if request else None,
            expires_at=request.expires_at if request else None,
            outcome=outcome,
            error=self._error,
            reasons=[*(decided.held_back if decided else []), *self._held_back],
            note=self._note or "",
            usage=self._usage,
        )

    # ----------------------------------------------------------------- bookkeeping

    def _actions(self, mode: ApprovalMode) -> list[tuple[int, Action]]:
        assert self._decided is not None
        actions = enumerate(self._decided.plan.actions)
        return [(index, action) for index, action in actions if action.mode is mode]

    def _mark(self, index: int, status: ActionStatus, detail: str | None = None) -> None:
        update = {"status": status, "detail": detail}
        self._records[index] = self._records[index].model_copy(update=update)

    def _mark_gated(self, status: ActionStatus) -> None:
        for index, _ in self._actions(ApprovalMode.APPROVAL):
            self._mark(index, status)

    async def _perform(self, index: int, step: Awaitable[str | None]) -> None:
        """Run one action of the plan and record how it ended. A step that returns a reason
        was held back, which is no failure: the run goes on."""
        try:
            held_back = await step
        except (ActivityError, _StepFailed) as error:
            if _message_deleted(error):
                self._mark(index, ActionStatus.SKIPPED, "the message was deleted")
            else:
                self._mark(index, ActionStatus.FAILED, _reason(error))
            for later in range(index + 1, len(self._records)):
                self._mark(later, ActionStatus.SKIPPED, _NOT_REACHED)
            raise
        if held_back is None:
            self._mark(index, ActionStatus.DONE)
        else:
            self._held_back.append(held_back)
            self._mark(index, ActionStatus.SKIPPED, held_back)
        self._show()

    async def _best_effort(self, step: Awaitable[Any]) -> bool:
        """Whether the step succeeded; its failure is logged and stays in the history."""
        try:
            await step
        except ActivityError as error:
            if is_cancelled_exception(error):
                raise
            self._log("step_given_up", error=_reason(error))
            return False
        return True

    def _log(self, event: str, **fields: str) -> None:
        line = {"event": event, "message_id": self._message_id, **fields}
        workflow.logger.warning(json.dumps(line))

    # ----------------------------------------------------------------- calling activities

    async def _io[T](
        self, method: Callable[..., Awaitable[T]], *args: Any, title: StrEnum | None = None
    ) -> T:
        """A step against Gmail, the calendar or the store. ``title`` tells the uses of one step
        apart in the timeline of the UI: a member of an enum, so never text from an email."""
        return await self._activity(method, args, self._options.io_timeout, title=title)

    async def _model[T](self, method: Callable[..., Awaitable[T]], *args: Any) -> T:
        """A step with a model call: longer, with heartbeats for the development bridge."""
        options = self._options
        return await self._activity(method, args, options.model_timeout, options.model_heartbeat)

    async def _activity[T](
        self,
        method: Callable[..., Awaitable[T]],
        args: Sequence[Any],
        attempt_limit: timedelta,
        heartbeat: timedelta | None = None,
        *,
        title: StrEnum | None = None,
    ) -> T:
        """Run one step within its retry budget. A step that used it up gets one more, once: an
        outage or a stop of the workers can outlast the first without the email being at fault."""

        async def within_budget() -> T:
            return await workflow.execute_activity_method(
                method,
                args=args,
                start_to_close_timeout=attempt_limit,
                schedule_to_close_timeout=self._options.budget,
                heartbeat_timeout=heartbeat,
                retry_policy=self._options.retry,
                summary=title.value.replace("_", " ") if title else None,
            )

        try:
            return await within_budget()
        except ActivityError as error:
            if error.retry_state not in _OUT_OF_BUDGET:
                raise
            self._log("step_retry_budget_renewed", step=error.activity_type, error=_reason(error))
            if error.activity_type not in self._retried_steps:
                self._retried_steps.append(error.activity_type)
        return await within_budget()


def _message_deleted(error: ActivityError | _StepFailed) -> bool:
    cause = application_error(error) if isinstance(error, ActivityError) else None
    return cause is not None and cause.type == MESSAGE_DELETED


def _reason(error: ActivityError | _StepFailed) -> str:
    """Why the run could not go on."""
    return str(error) if isinstance(error, _StepFailed) else failure_reason(error)
