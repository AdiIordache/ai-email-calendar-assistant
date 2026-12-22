"""The names of the actions that must happen once.

An action's name is part of its ledger key (``ids.ledger_key``) and, for a mail, of the key the
mail carries (``ids.outgoing_message_id``). By those keys a retry recognises what already
happened, also after a deployment: a changed name could send a mail a second time. Label
changes and the calendar event use the value of their ``ActionType``.
"""

from __future__ import annotations

# About one email.
TEMPLATE_REPLY = "template_reply"
DRAFTED_REPLY = "drafted_reply"
NOTIFY_MANAGER = "notify_manager"
NEEDS_REVIEW = "needs_review"  # the label on a message that could not be routed
ROUTE = "route"


def route_stopped(number: int) -> str:
    """The ``number``-th poll that ended early at this message."""
    return f"route_stopped:{number}"


# About one approval request. A mail to the manager can exist once per request.


def approval_request(request_id: str) -> str:
    """The mail that asks the manager."""
    return f"approval_request:{request_id}"


def approval_notice(kind: str, request_id: str) -> str:
    """A later mail about the request; ``kind`` is a ``pipeline.outgoing.NoticeKind``."""
    return f"{kind}:{request_id}"


def approval_late(request_id: str) -> str:
    """The mail that says an answer came too late."""
    return f"approval_late:{request_id}"


def approval_clarification(number: int, request_id: str) -> str:
    """The ``number``-th mail that asks again after an unclear answer."""
    return f"approval_clarification:{number}:{request_id}"


def approval_clarification_for(request_id: str, number: int) -> str:
    """No mail: the row that holds which answer the ``number``-th question is about."""
    return f"approval_clarification_for:{request_id}:{number}"
