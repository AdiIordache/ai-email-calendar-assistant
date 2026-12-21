"""Shared domain types. Everything else in the package is built against these.

All datetimes are timezone-aware. See DESIGN.md for the meaning of each type.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# --------------------------------------------------------------------------- labels


class PrimaryLabel(StrEnum):
    MEETING_REQUEST = "MEETING_REQUEST"
    TASK = "TASK"
    INFO_ONLY = "INFO_ONLY"
    SALES_OUTREACH = "SALES_OUTREACH"
    MARKETING = "MARKETING"
    SPAM = "SPAM"


URGENT_LABEL = "URGENT"
FINANCE_LABEL = "Finance"
NEEDS_REVIEW_LABEL = "NeedsReview"
APPROVAL_LABEL = "AssistantApproval"

# Gmail system labels, passed through by name.
SYS_INBOX = "INBOX"
SYS_SPAM = "SPAM"
SYS_STARRED = "STARRED"
SYS_SENT = "SENT"


class Language(StrEnum):
    EN = "en"
    DE = "de"
    OTHER = "other"


class ReplyKind(StrEnum):
    NONE = "none"
    ACKNOWLEDGE = "acknowledge"
    THANK_YOU = "thank_you"


class Confidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


# --------------------------------------------------------------------------- email


class Link(BaseModel):
    url: str
    text: str = ""


class Email(BaseModel):
    """Parsed snapshot of one Gmail message."""

    message_id: str  # Gmail message id
    thread_id: str
    rfc822_message_id: str | None = None
    references: list[str] = Field(default_factory=list)
    from_name: str | None = None
    from_address: str  # lower-cased
    reply_to: str | None = None  # lower-cased address, if present
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    subject: str = ""
    date: datetime
    body_text: str = ""
    links: list[Link] = Field(default_factory=list)
    attachment_names: list[str] = Field(default_factory=list)
    headers: dict[str, str] = Field(default_factory=dict)  # lower-cased names
    label_ids: list[str] = Field(default_factory=list)


class AuthResult(StrEnum):
    PASS = "pass"  # noqa: S105
    FAIL = "fail"
    NONE = "none"


class Signals(BaseModel):
    """Deterministic facts derived from an Email and the configuration."""

    sender_domain: str
    sender_is_internal: bool = False
    sender_is_noreply: bool = False
    is_from_self: bool = False
    is_bulk: bool = False
    is_auto_submitted: bool = False
    spf: AuthResult = AuthResult.NONE
    dkim: AuthResult = AuthResult.NONE
    dmarc: AuthResult = AuthResult.NONE
    suspicious_links: list[str] = Field(default_factory=list)  # "<reason>:<url>"
    reply_to_mismatch: bool = False


# --------------------------------------------------------------------------- model output


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProposedTime(_Strict):
    start_local: str  # YYYY-MM-DDTHH:MM
    end_local: str | None
    timezone: str | None  # IANA name or UTC offset as written by the sender
    source_phrase: str


class MeetingDetails(_Strict):
    topic: str
    duration_minutes: int | None
    location: str | None
    proposed: list[ProposedTime]


class Classification(_Strict):
    """The model's structured output. Every field is required (nullable where optional)."""

    primary_label: PrimaryLabel
    urgent: bool
    is_financial_document: bool
    language: Language
    reply_kind: ReplyKind
    confidence: Confidence
    summary: str
    reason: str
    meeting: MeetingDetails | None


class ReplyDraft(_Strict):
    """Model output for an approval-gated reply."""

    subject: str
    body: str


class Decision(BaseModel):
    """Classification after guardrails."""

    primary_label: PrimaryLabel
    urgent: bool
    is_financial_document: bool
    language: Language
    reply_kind: ReplyKind
    needs_review: bool = False
    replies_blocked: bool = False
    block_reasons: list[str] = Field(default_factory=list)
    overrides: list[str] = Field(default_factory=list)
    summary: str = ""
    reason: str = ""
    meeting: MeetingDetails | None = None


# --------------------------------------------------------------------------- actions


class ActionType(StrEnum):
    APPLY_LABELS = "apply_labels"
    ARCHIVE = "archive"
    MOVE_TO_SPAM = "move_to_spam"
    STAR = "star"
    SEND_TEMPLATE_REPLY = "send_template_reply"
    NOTIFY_MANAGER = "notify_manager"
    SEND_DRAFTED_REPLY = "send_drafted_reply"
    CREATE_CALENDAR_EVENT = "create_calendar_event"


class ApprovalMode(StrEnum):
    AUTO = "auto"
    APPROVAL = "approval"


class TemplateId(StrEnum):
    SALES_DECLINE = "sales_decline"
    ACKNOWLEDGE = "acknowledge"
    THANK_YOU = "thank_you"


class DraftPurpose(StrEnum):
    MEETING_CONFIRM = "meeting_confirm"
    MEETING_COUNTER = "meeting_counter"
    MEETING_ASK_TIMES = "meeting_ask_times"
    URGENT_ACK = "urgent_ack"


class Action(BaseModel):
    type: ActionType
    mode: ApprovalMode = ApprovalMode.AUTO
    add_labels: list[str] = Field(default_factory=list)
    remove_labels: list[str] = Field(default_factory=list)
    template: TemplateId | None = None
    draft_purpose: DraftPurpose | None = None


class ActionPlan(BaseModel):
    actions: list[Action] = Field(default_factory=list)

    def auto(self) -> list[Action]:
        return [a for a in self.actions if a.mode is ApprovalMode.AUTO]

    def gated(self) -> list[Action]:
        return [a for a in self.actions if a.mode is ApprovalMode.APPROVAL]


# --------------------------------------------------------------------------- scheduling


class TimeSlot(BaseModel):
    start: datetime
    end: datetime


class BusyEvent(BaseModel):
    start: datetime
    end: datetime
    summary: str | None = None
    transparent: bool = False  # marked "free" in the calendar: does not block
    all_day: bool = False


class SlotStatus(StrEnum):
    PROPOSED_FREE = "proposed_free"  # a time the sender proposed is free
    COUNTER_PROPOSAL = "counter_proposal"  # none free; alternatives offered
    NO_VALID_TIME = "no_valid_time"  # nothing usable was proposed


class SlotProposal(BaseModel):
    status: SlotStatus
    slot: TimeSlot | None = None
    alternatives: list[TimeSlot] = Field(default_factory=list)
    notes: list[str] = Field(
        default_factory=list
    )  # e.g. "no time zone given, assumed Europe/Berlin"


class CalendarEvent(BaseModel):
    event_id: str  # deterministic; characters a-v and 0-9 only
    summary: str
    start: datetime
    end: datetime
    timezone: str
    attendees: list[str] = Field(default_factory=list)
    location: str | None = None
    description: str | None = None


# --------------------------------------------------------------------------- mail out


class OutgoingEmail(BaseModel):
    to: str
    subject: str
    body_text: str
    message_id: str  # deterministic idempotency key <id@domain>, sent as X-Assistant-Key
    thread_id: str | None = None
    in_reply_to: str | None = None
    references: list[str] = Field(default_factory=list)
    auto_submitted: bool = False
    extra_headers: dict[str, str] = Field(default_factory=dict)


class SentMessage(BaseModel):
    message_id: str  # Gmail id
    thread_id: str


class NewMessages(BaseModel):
    message_ids: list[str]
    cursor: str


# --------------------------------------------------------------------------- approval


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


class ApprovalVerdict(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    UNCLEAR = "unclear"


class ApprovalRequest(BaseModel):
    request_id: str
    token: str
    message_id: str  # the email this approval is about
    workflow_id: str
    approval_thread_id: str | None = None
    summary: str
    actions: list[Action]
    draft_subject: str | None = None
    draft_body: str | None = None
    event: CalendarEvent | None = None
    status: ApprovalStatus = ApprovalStatus.PENDING
    created_at: datetime
    expires_at: datetime
    decided_at: datetime | None = None


# --------------------------------------------------------------------------- audit


class ActionStatus(StrEnum):
    DONE = "done"
    SKIPPED = "skipped"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    FAILED = "failed"


class Outcome(StrEnum):
    COMPLETED = "completed"
    AWAITING_APPROVAL = "awaiting_approval"
    NEEDS_REVIEW = "needs_review"
    FAILED = "failed"


class ActionRecord(BaseModel):
    type: ActionType
    mode: ApprovalMode
    status: ActionStatus
    detail: str | None = None


class ModelUsage(BaseModel):
    purpose: str  # "classify" | "draft"
    provider: str
    model: str
    prompt_version: str
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0


class AuditEntry(BaseModel):
    message_id: str
    thread_id: str
    workflow_id: str
    from_address: str
    subject: str
    received_at: datetime
    labels: list[str] = Field(default_factory=list)
    urgent: bool = False
    actions: list[ActionRecord] = Field(default_factory=list)
    outcome: Outcome
    model_usage: list[ModelUsage] = Field(default_factory=list)
    summary: str = ""
    error: str | None = None
    # Why a reply or action was held back, in fixed phrases of ours.
    block_reasons: list[str] = Field(default_factory=list)
    # Steps that used up one retry budget and were given a second one.
    retried_steps: list[str] = Field(default_factory=list)
    updated_at: datetime


# --------------------------------------------------------------------------- ledger


class LedgerState(StrEnum):
    NEW = "new"  # this call created the intent: go ahead
    IN_FLIGHT = "in_flight"  # intent exists without outcome: reconcile before retrying
    DONE = "done"  # outcome recorded: skip


class LedgerEntry(BaseModel):
    key: str
    kind: str
    state: LedgerState
    result: dict[str, Any] | None = None


# --------------------------------------------------------------------------- llm


class LLMRequest(BaseModel):
    purpose: str  # "classify" | "draft"
    system: str
    user: str
    schema_name: str
    json_schema: dict[str, Any]
    prompt_version: str
    max_output_tokens: int = 1024


class LLMResponse(BaseModel):
    data: dict[str, Any]
    usage: ModelUsage
