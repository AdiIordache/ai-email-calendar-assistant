"""Names and payloads shared by the email workflow, the poller and the worker.

Kept free of Temporal imports so every slice (and the dashboard) can import it.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from assistant.domain.ids import workflow_id
from assistant.domain.models import ApprovalVerdict, Outcome

EMAIL_WORKFLOW = "EmailWorkflow"
POLL_WORKFLOW = "PollInboxWorkflow"
POLL_SCHEDULE_ID = "poll-inbox"

# Signal sent to an EmailWorkflow when the manager's reply to its approval request arrives.
APPROVAL_SIGNAL = "approval_decision"
# Query answered by an EmailWorkflow with its current EmailWorkflowStatus.
STATUS_QUERY = "status"


class EmailWorkflowInput(BaseModel):
    message_id: str  # Gmail message id


class ApprovalDecision(BaseModel):
    """The manager's verdict, already authenticated by the router (thread, token, sender)."""

    request_id: str
    verdict: ApprovalVerdict  # APPROVE or REJECT; UNCLEAR replies are answered by the router
    reply_message_id: str  # Gmail id of the manager's reply (for the audit trail)
    received_at: datetime


class EmailWorkflowStatus(BaseModel):
    stage: str  # "classifying" | "acting" | "awaiting_approval" | "executing_approved" | "done"
    request_id: str | None = None


class EmailWorkflowResult(BaseModel):
    message_id: str
    outcome: Outcome


def email_workflow_id(message_id: str) -> str:
    return workflow_id(message_id)
