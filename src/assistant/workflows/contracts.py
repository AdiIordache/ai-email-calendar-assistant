"""Names and payloads shared by the email workflow, the poller and the worker.

Free of Temporal imports, so a process that is not a worker can import it cheaply.
"""

from __future__ import annotations

from pydantic import AwareDatetime, BaseModel

from assistant.domain.models import ApprovalVerdict, Outcome

EMAIL_WORKFLOW = "EmailWorkflow"
POLL_WORKFLOW = "PollInboxWorkflow"
POLL_SCHEDULE_ID = "poll-inbox"

# Signal sent to an EmailWorkflow when the manager's reply to its approval request arrives.
APPROVAL_SIGNAL = "approval_decision"
# Query answered by an EmailWorkflow with its current EmailWorkflowStatus.
STATUS_QUERY = "status"


class EmailWorkflowInput(BaseModel):
    """The argument of ``EmailWorkflow``."""

    message_id: str  # Gmail message id
    # Whether the namespace has the search attributes of ``workflows.tags``. Setting one it lacks
    # would block the run for ever, so the default, also of older histories, is not to.
    tagged: bool = False


class ApprovalDecision(BaseModel):
    """The manager's verdict, already authenticated when the reply was routed (token and
    sender; ``workflows.manager_answers``)."""

    request_id: str
    verdict: ApprovalVerdict  # APPROVE or REJECT; an unclear reply never gets here
    reply_message_id: str  # Gmail id of the manager's reply, for the history and the log
    received_at: AwareDatetime


class EmailWorkflowStatus(BaseModel):
    """The answer to ``STATUS_QUERY``."""

    stage: str  # "classifying" | "acting" | "awaiting_approval" | "executing_approved" | "done"
    request_id: str | None = None


class EmailWorkflowResult(BaseModel):
    """The result of a finished ``EmailWorkflow``; a failed email is a result too."""

    message_id: str
    outcome: Outcome
