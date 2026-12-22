"""Shared domain types. Everything else in the package is built against these.

Every datetime here is timezone-aware: a type refuses a naive one when it is built or loaded. See
DESIGN.md for the meaning of each type.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, computed_field

# --------------------------------------------------------------------------- labels

# PrimaryLabel, Language, ReplyKind and Confidence are part of the output schema sent to the
# model provider: see the note under "model output" before adding a docstring to one.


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
    # Lower-cased; "<>" for a Reply-To that is present but cannot be read, so that it counts
    # as a mismatch and not as a missing header.
    reply_to: str | None = None
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    subject: str = ""
    date: AwareDatetime  # when Gmail received it; the sender's Date header only without that
    body_text: str = ""
    links: list[Link] = Field(default_factory=list)
    attachment_names: list[str] = Field(default_factory=list)
    # By lower-cased name; the values of a repeated header are joined by "\n", in order.
    headers: dict[str, str] = Field(default_factory=dict)
    label_ids: list[str] = Field(default_factory=list)


class AuthResult(StrEnum):
    PASS = "pass"  # noqa: S105 (a check result, not a password)
    FAIL = "fail"
    NONE = "none"


class Signals(BaseModel):
    """Deterministic facts derived from an Email and the configuration."""

    sender_domain: str
    sender_is_internal: bool = False  # an internal domain, and DMARC passed for it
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

# Classification and ReplyDraft, with every class and enum they contain, become the output
# schema sent to the model provider (llm/schema.py). A docstring or a field description on one
# of them travels along and is prompt text; notes for readers of the code go in comments.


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
    block_reasons: list[str] = Field(default_factory=list)
    overrides: list[str] = Field(default_factory=list)  # what the guardrails changed, in words
    summary: str = ""
    reason: str = ""
    meeting: MeetingDetails | None = None

    # Written into every payload, for whoever reads the history, and ignored when one is read.
    @computed_field  # type: ignore[prop-decorator]
    @property
    def replies_blocked(self) -> bool:
        """Whether the sender gets no automatic reply: true when there is any block reason."""
        return bool(self.block_reasons)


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
    """One thing to do for an email, and whether it waits for the manager's approval."""

    type: ActionType
    mode: ApprovalMode = ApprovalMode.AUTO
    add_labels: list[str] = Field(default_factory=list)
    remove_labels: list[str] = Field(default_factory=list)
    template: TemplateId | None = None  # for SEND_TEMPLATE_REPLY
    draft_purpose: DraftPurpose | None = None  # for SEND_DRAFTED_REPLY


class ActionPlan(BaseModel):
    """Everything to do for one email, in execution order."""

    actions: list[Action] = Field(default_factory=list)

    def auto(self) -> list[Action]:
        return [a for a in self.actions if a.mode is ApprovalMode.AUTO]

    def gated(self) -> list[Action]:
        return [a for a in self.actions if a.mode is ApprovalMode.APPROVAL]


# --------------------------------------------------------------------------- scheduling


class TimeSlot(BaseModel):
    start: AwareDatetime
    end: AwareDatetime


class BusyEvent(BaseModel):
    """An event already in the calendar.

    For an all-day event the dates of ``start`` and ``end`` (exclusive) are what counts, read
    in the zone the two carry; they are not instants to convert.
    """

    start: AwareDatetime
    end: AwareDatetime
    summary: str | None = None
    transparent: bool = False  # marked "free" in the calendar: does not block
    all_day: bool = False


class SlotStatus(StrEnum):
    PROPOSED_FREE = "proposed_free"  # a time the sender proposed is free
    COUNTER_PROPOSAL = "counter_proposal"  # none free; alternatives offered
    NO_VALID_TIME = "no_valid_time"  # nothing usable was proposed


class SlotProposal(BaseModel):
    """What the calendar check found for a meeting request."""

    status: SlotStatus
    slot: TimeSlot | None = None
    alternatives: list[TimeSlot] = Field(default_factory=list)
    # For the manager, e.g. "no time zone given, assumed Europe/Berlin".
    notes: list[str] = Field(default_factory=list)


class CalendarEvent(BaseModel):
    """An event for the assistant to create."""

    event_id: str  # deterministic; characters a-v and 0-9 only
    summary: str
    start: AwareDatetime
    end: AwareDatetime
    timezone: str
    attendees: list[str] = Field(default_factory=list)
    location: str | None = None
    description: str | None = None


# --------------------------------------------------------------------------- mail out


class OutgoingEmail(BaseModel):
    """A plain-text mail for the assistant to send."""

    to: str
    subject: str
    body_text: str
    # Deterministic idempotency key <id@domain>. Sent as X-Assistant-Key, because Gmail replaces
    # the Message-ID of the mail it sends.
    message_id: str
    thread_id: str | None = None
    in_reply_to: str | None = None
    references: list[str] = Field(default_factory=list)
    auto_submitted: bool = False
    extra_headers: dict[str, str] = Field(default_factory=dict)


class SentMessage(BaseModel):
    message_id: str  # Gmail id
    thread_id: str


class NewMessages(BaseModel):
    """One listing of the mailbox."""

    message_ids: list[str]  # oldest first
    cursor: str  # where the next listing goes on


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
    """What the manager is asked to approve, exactly as it will be carried out."""

    request_id: str
    token: str  # random; an answer has to contain it
    message_id: str  # the email this approval is about
    workflow_id: str
    approval_thread_id: str | None = None  # known once the request has been sent
    summary: str
    actions: list[Action]
    draft_subject: str | None = None
    draft_body: str | None = None
    event: CalendarEvent | None = None
    status: ApprovalStatus = ApprovalStatus.PENDING
    created_at: AwareDatetime
    expires_at: AwareDatetime
    decided_at: AwareDatetime | None = None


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
    """What became of one planned action."""

    type: ActionType
    mode: ApprovalMode
    status: ActionStatus
    detail: str | None = None


class ModelUsage(BaseModel):
    """What one model call cost."""

    purpose: str  # as in LLMRequest
    provider: str
    model: str
    prompt_version: str
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0


class AuditEntry(BaseModel):
    """The record of everything done for one email, one per message."""

    message_id: str
    thread_id: str
    workflow_id: str
    from_address: str
    subject: str
    received_at: AwareDatetime
    labels: list[str] = Field(default_factory=list)
    urgent: bool = False
    actions: list[ActionRecord] = Field(default_factory=list)
    outcome: Outcome
    model_usage: list[ModelUsage] = Field(default_factory=list)
    summary: str = ""
    error: str | None = None
    # Why a reply or action was held back: fixed phrases, never text from the email.
    block_reasons: list[str] = Field(default_factory=list)
    # Steps that used up one retry budget and were given a second one.
    retried_steps: list[str] = Field(default_factory=list)
    # What the guardrails changed in the model's answer (``Decision.overrides``).
    overrides: list[str] = Field(default_factory=list)
    updated_at: AwareDatetime

    @property
    def primary_label(self) -> PrimaryLabel | None:
        """The label from the fixed set of six, if the entry has one."""
        return next((label for label in PrimaryLabel if label.value in self.labels), None)


# --------------------------------------------------------------------------- ledger


class LedgerState(StrEnum):
    NEW = "new"  # this call created the intent: go ahead
    IN_FLIGHT = "in_flight"  # intent exists without outcome: reconcile before retrying
    DONE = "done"  # outcome recorded: skip


class LedgerEntry(BaseModel):
    """One side effect: that it was going to happen and, once known, how it ended."""

    key: str
    kind: str
    state: LedgerState
    result: dict[str, Any] | None = None


# --------------------------------------------------------------------------- llm


class LLMRequest(BaseModel):
    """One model call, independent of the provider."""

    purpose: str  # "classify", "draft", or "check" from the worker's connection check
    system: str
    user: str
    schema_name: str
    json_schema: dict[str, Any]
    prompt_version: str
    max_output_tokens: int = 1024  # for the answer; adapters add room for reasoning


class LLMResponse(BaseModel):
    data: dict[str, Any]  # the JSON answer, not validated yet
    usage: ModelUsage
