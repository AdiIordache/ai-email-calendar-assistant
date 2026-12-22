"""The approval steps of the email workflow: ask the manager, record the answer, carry it out.

Nothing here runs without a request, and booking and replying read the stored request again:
only one the manager approved is carried out. Mail goes through ``side_effects``; the calendar
event has its ledger row in ``book_event``. The other steps are in ``workflows.activities``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel
from temporalio import activity

from assistant.domain import action_names, ids
from assistant.domain.models import (
    ActionRecord,
    ActionType,
    ApprovalRequest,
    ApprovalStatus,
    Email,
    LedgerState,
    ReplyDraft,
    TimeSlot,
)
from assistant.pipeline import decisions, outgoing
from assistant.pipeline.approval_request import build_approval_request
from assistant.pipeline.decisions import Decided, Drafted
from assistant.pipeline.outgoing import NoticeKind
from assistant.ports import NotFoundError, PermanentError
from assistant.workflows.side_effects import OutdatedError, SideEffects
from assistant.workflows.steps import Steps

if TYPE_CHECKING:
    from assistant.workflows.deps import Deps


class Booking(BaseModel):
    """Whether the approved event is in the calendar; if not, why its slot is not usable."""

    booked: bool
    detail: str | None = None


class ApprovalActivities:
    """The steps of an approval, built on the ports in ``deps``. Register ``all()``."""

    def __init__(self, deps: Deps) -> None:
        self._deps = deps
        self._settings = deps.settings
        self._calendar_lock = ids.calendar_lock(deps.settings.google_calendar_id)
        self._steps = Steps(deps.settings, deps.jitter)
        self._effects = SideEffects(deps.store, deps.gmail)

    def all(self) -> list[Callable[..., Any]]:
        """Every activity, for the worker."""
        return [
            self.prepare_approval,
            self.send_approval_request,
            self.record_decision,
            self.book_event,
            self.send_approved_reply,
            self.send_notice,
        ]

    @activity.defn
    async def prepare_approval(
        self, email: Email, decided: Decided, drafted: Drafted | None, request_id: str
    ) -> ApprovalRequest:
        """The request with a fresh secret token. No side effect: the result is recorded in
        history before anything is saved or sent, so every later step uses one token."""
        async with self._steps.attempt("prepare_approval", email.message_id):
            return build_approval_request(
                email,
                decided,
                drafted,
                request_id=request_id,
                token=ids.new_approval_token(),
                workflow_id=ids.workflow_id(email.message_id),
                now=self._deps.clock(),
                settings=self._settings,
            )

    @activity.defn
    async def send_approval_request(
        self, request: ApprovalRequest, email: Email, decided: Decided
    ) -> None:
        """Save the request, mail it to the manager, remember the thread the answer comes in."""
        async with self._steps.attempt("send_approval_request", email.message_id):
            mail = outgoing.approval_request_mail(
                request, email, decided.decision, decided.proposal, settings=self._settings
            )
            await self._deps.store.save_approval(request)
            action = action_names.approval_request(request.request_id)
            sent = await self._effects.send(email.message_id, action, mail)
            await self._deps.store.set_approval_thread(request.request_id, sent.thread_id)

    @activity.defn
    async def record_decision(
        self, request_id: str, status: ApprovalStatus, decided_at: datetime
    ) -> ApprovalStatus:
        """Close the request; returns the stored status, since the first decision stands."""
        async with self._steps.attempt("record_decision", action=status.value):
            await self._deps.store.set_approval_status(request_id, status, decided_at)
            return (await self._request(request_id)).status

    @activity.defn
    async def book_event(self, request_id: str) -> Booking:
        """Create the approved event if its slot is still usable.

        The slot is checked in the same attempt as the insert, so retries that take an hour
        cannot book over something new. An event this run already created is recognised
        first: it must not count as a conflict with itself. One booking at a time across all
        workers: two runs approved together would both find their common slot free.
        """
        async with (
            self._steps.attempt("book_event") as fields,
            self._deps.store.lock(self._calendar_lock),
        ):
            request = await self._approved(request_id)
            fields["message_id"] = request.message_id
            event = request.event
            if event is None:
                raise PermanentError("the approved request has no calendar event")
            store, calendar = self._deps.store, self._deps.calendar
            action = ActionType.CREATE_CALENDAR_EVENT.value
            key = ids.ledger_key(request.message_id, action)
            entry = await store.ledger_get(key)
            if entry is not None and entry.state is LedgerState.DONE:
                return Booking(booked=True)
            if entry is None or not await calendar.event_exists(event.event_id):
                problem = await self._slot_problem([TimeSlot(start=event.start, end=event.end)])
                if problem is not None:
                    return Booking(booked=False, detail=problem)
                await store.ledger_begin(key, action)
                await calendar.create_event(event)
            await store.ledger_complete(key, {"event_id": event.event_id})
            return Booking(booked=True)

    @activity.defn
    async def send_approved_reply(
        self, request_id: str, email: Email, decided: Decided
    ) -> str | None:
        """The reply to the sender, with the text stored in the request the manager approved.

        A reply that offers times goes out only while all of them are free; otherwise nothing
        is sent and the result says which time is not. The calendar is read right before the
        send, so a reply that already went out is never judged again.
        """
        async with self._steps.attempt("send_approved_reply", email.message_id):
            request = await self._approved(request_id)
            if request.draft_subject is None or request.draft_body is None:
                raise PermanentError("the approved request has no reply text")
            template = next((a.template for a in request.actions if a.template is not None), None)
            if template is not None:
                mail = outgoing.template_reply(
                    email, decided.decision, template, settings=self._settings
                )
                # The settings may have changed while the manager decided: send what was shown.
                mail = mail.model_copy(update={"body_text": request.draft_body})
                await self._effects.send(email.message_id, action_names.TEMPLATE_REPLY, mail)
                return None
            reply = ReplyDraft(subject=request.draft_subject, body=request.draft_body)
            mail = outgoing.drafted_reply(email, reply, settings=self._settings)
            proposal = decided.proposal
            offered = proposal.alternatives if proposal and request.event is None else []
            check = partial(self._slot_problem, offered) if offered else None
            try:
                await self._effects.send(
                    email.message_id, action_names.DRAFTED_REPLY, mail, check=check
                )
            except OutdatedError as outdated:
                return str(outdated)
            return None

    @activity.defn
    async def send_notice(
        self, request_id: str, email: Email, kind: NoticeKind, actions: list[ActionRecord]
    ) -> None:
        """A short mail to the manager in the thread of the approval request, where an answer
        is recognised. ``actions`` are listed with their result."""
        async with self._steps.attempt("send_notice", email.message_id, action=kind.value):
            request = await self._request(request_id)
            asked = await self._approval_mail(request)
            mail = outgoing.approval_notice_mail(
                request, email, kind, actions, asked=asked, settings=self._settings
            )
            action = action_names.approval_notice(kind.value, request_id)
            await self._effects.send(email.message_id, action, mail)

    # ----------------------------------------------------------------- helpers

    async def _request(self, request_id: str) -> ApprovalRequest:
        request = await self._deps.store.get_approval(request_id)
        if request is None:
            raise PermanentError(f"approval request {request_id} is not in the store")
        return request

    async def _approved(self, request_id: str) -> ApprovalRequest:
        """The stored request, only if the manager approved it: the last check before a
        gated side effect, independent of the workflow's own bookkeeping."""
        request = await self._request(request_id)
        if request.status is not ApprovalStatus.APPROVED:
            raise PermanentError(f"approval request {request_id} is not approved")
        return request

    async def _slot_problem(self, slots: list[TimeSlot]) -> str | None:
        return await decisions.slot_problem(
            slots,
            calendar=self._deps.calendar,
            now=self._deps.clock(),
            settings=self._settings,
        )

    async def _approval_mail(self, request: ApprovalRequest) -> Email | None:
        """The approval mail as Gmail stored it, or None when it cannot be found any more."""
        action = action_names.approval_request(request.request_id)
        sent = await self._effects.sent(request.message_id, action)
        if sent is None:
            return None
        try:
            return await self._deps.gmail.get_message(sent.message_id)
        except NotFoundError:
            return None
