"""The manager's answers: which approval request a message answers, and what is done with it.

Used by the poll's ``route_message`` step, before and after ``workflows.routing`` decided what the
message is. It may run again for the same message: a verdict is signalled to a run that acts on the
first one only, and mail to the manager goes through the ledger.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from temporalio import activity
from temporalio.service import RPCError, RPCStatusCode

from assistant.domain import action_names, ids
from assistant.domain.approval import (
    APPROVAL_SUBJECT_START,
    contains_token,
    parse_verdict,
    quotes_subject,
)
from assistant.domain.models import (
    ApprovalRequest,
    ApprovalStatus,
    ApprovalVerdict,
    Email,
    Signals,
)
from assistant.mail.quotes import strip_quoted_reply
from assistant.pipeline import outgoing
from assistant.ports import TransientError
from assistant.workflows.contracts import APPROVAL_SIGNAL, ApprovalDecision
from assistant.workflows.routing import (
    ApprovalReply,
    ApprovalReplyLate,
    ApprovalReplyRepeated,
    ApprovalReplyUnclear,
    Manager,
    RouteKind,
    decided_by,
)
from assistant.workflows.side_effects import SideEffects
from assistant.workflows.steps import temporal_error

if TYPE_CHECKING:
    from assistant.workflows.deps import Deps

MAX_CLARIFICATIONS = 3  # questions to the manager per approval request
_RECENT_REQUESTS = 100  # how many of the newest approval requests are searched for a token


class ManagerAnswers:
    """Finds the request a message answers (``request_answered_by``) and acts on it (``act_on``)."""

    def __init__(self, deps: Deps, manager: Manager) -> None:
        self._deps = deps
        self._settings = deps.settings
        self._manager = manager
        self._effects = SideEffects(deps.store, deps.gmail)

    # ----------------------------------------------------------------- finding the request

    async def request_answered_by(self, email: Email, signals: Signals) -> ApprovalRequest | None:
        """The approval request the message answers: the one of its thread, unless the manager's
        mail program broke the thread and the mail carries the token of another one."""
        request = await self._request_of_thread(email)
        if request is not None and contains_token(email.subject, email.body_text, request.token):
            return request
        return await self._request_by_token(email, signals) or request

    async def _request_by_token(self, email: Email, signals: Signals) -> ApprovalRequest | None:
        """The one request whose token this mail of the manager carries, for a clear verdict
        only: a forwarded request, or a question about it, is no answer."""
        store = self._deps.store
        if not self._manager.wrote(email, signals):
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
        if request is not None or not quotes_subject(email.subject, APPROVAL_SUBJECT_START):
            return request
        for recent in await store.list_approvals(limit=_RECENT_REQUESTS):
            if recent.approval_thread_id is None and contains_token(
                email.subject, email.body_text, recent.token
            ):
                if recent.status is ApprovalStatus.PENDING:
                    raise TransientError("the thread of this approval request is not stored yet")
                return recent
        return None

    # ----------------------------------------------------------------- acting on the answer

    async def act_on(
        self,
        answer: ApprovalReply | ApprovalReplyRepeated | ApprovalReplyUnclear | ApprovalReplyLate,
        request: ApprovalRequest,
        email: Email,
    ) -> RouteKind:
        """Hand the manager's answer to the waiting run, or say by mail why it had no effect."""
        match answer:
            case ApprovalReplyRepeated():
                return RouteKind.SIGNALLED
            case ApprovalReplyUnclear():
                await self._clarify(request, email)
                return RouteKind.UNCLEAR
            case ApprovalReply(verdict=verdict):
                if await self._signal(request, verdict, email):
                    return RouteKind.SIGNALLED
            case ApprovalReplyLate():
                pass
        # Closed, or its run is over; that run may have acted on this very answer since the
        # request was read.
        current = await self._deps.store.get_approval(request.request_id) or request
        if decided_by(current, email):
            return RouteKind.SIGNALLED
        await self._tell_late(current, email)
        return RouteKind.LATE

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
            raise temporal_error("signal_workflow", error) from None
        return True

    async def _clarify(self, request: ApprovalRequest, reply: Email) -> None:
        """Ask the manager again, at most ``MAX_CLARIFICATIONS`` times per request."""
        number = await self._clarification_number(request, reply)
        if number is None:
            return
        mail = outgoing.clarification_mail(request, reply, number, settings=self._settings)
        action = action_names.approval_clarification(number, request.request_id)
        await self._effects.send(request.message_id, action, mail)

    async def _clarification_number(self, request: ApprovalRequest, reply: Email) -> int | None:
        """Which question this reply gets: the one it already has, else the next free one,
        else None. Each number is a ledger row holding the reply it belongs to."""
        store = self._deps.store
        for number in range(1, MAX_CLARIFICATIONS + 1):
            action = action_names.clarification_owner(number, request.request_id)
            key = ids.ledger_key(request.message_id, action)
            await store.ledger_begin(key, "clarification")
            await store.ledger_complete(key, {"reply": reply.message_id})  # the first one stays
            taken = await store.ledger_get(key)
            if taken is not None and taken.result == {"reply": reply.message_id}:
                return number
        return None

    async def _tell_late(self, request: ApprovalRequest, reply: Email) -> None:
        """One notice per request, however many answers follow."""
        mail = outgoing.late_answer_mail(request, reply, settings=self._settings)
        action = action_names.approval_late(request.request_id)
        await self._effects.send(request.message_id, action, mail)
