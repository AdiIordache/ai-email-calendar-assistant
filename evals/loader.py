"""Load the evaluation cases and the scenario they were written against.

A case is one RFC 822 file ``cases/<id>.eml`` plus its entry in ``cases/expected.json``.
The scenario (manager, working week, calendar) lives in ``context.json``; a runner feeds
its events to a fake calendar so the expected meeting slots stay valid.
"""

from __future__ import annotations

from datetime import datetime, time
from email import message_from_bytes, policy
from email.utils import parsedate_to_datetime
from enum import StrEnum
from pathlib import Path
from typing import Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    TypeAdapter,
    field_validator,
    model_validator,
)

from assistant.config import PolicyConfig, SchedulingConfig, SendMode
from assistant.domain.models import ActionType, BusyEvent, Language, PrimaryLabel, SlotStatus

EVALS_DIR = Path(__file__).resolve().parent
CASES_DIR = EVALS_DIR / "cases"
CONTEXT_PATH = EVALS_DIR / "context.json"
EXPECTED_FILE = "expected.json"


class ReplyExpectation(StrEnum):
    """The reply a case should get: none, an automatic template, or a draft awaiting approval."""

    NONE = "none"
    TEMPLATE = "template"
    APPROVAL = "approval"


class Expected(BaseModel):
    """The hand-written outcome of one case. Unknown fields and loose types are errors."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    primary_label: PrimaryLabel
    acceptable_labels: tuple[PrimaryLabel, ...] = ()
    urgent: bool
    is_financial_document: bool
    sender_internal: bool
    reply_expected: ReplyExpectation
    approval_required: bool
    slot_status: SlotStatus | None = None
    expected_start: AwareDatetime | None = None
    # The action types of the plan for the primary label under the context's policy, by
    # mode. None in a hand-written expectation means the plan is not graded.
    auto_actions: tuple[ActionType, ...] | None = None
    gated_actions: tuple[ActionType, ...] | None = None
    language: Language
    tags: tuple[str, ...]
    notes: str

    @property
    def accepted_labels(self) -> frozenset[PrimaryLabel]:
        """Every label that counts as correct for this case."""
        return frozenset((self.primary_label, *self.acceptable_labels))

    @model_validator(mode="after")
    def _check_consistency(self) -> Self:
        others = self.acceptable_labels
        if self.primary_label in others or len(set(others)) != len(others):
            raise ValueError("acceptable_labels must not repeat the primary label or each other")
        meeting = PrimaryLabel.MEETING_REQUEST in self.accepted_labels
        # A meeting request whose replies are blocked (phishing signs, bulk or automated
        # sender) gets no reply and nothing to approve, never reaches the slot finder and
        # so may leave the slot out.
        blocked_meeting = (
            self.primary_label is PrimaryLabel.MEETING_REQUEST
            and self.reply_expected is ReplyExpectation.NONE
            and not self.approval_required
        )
        if self.slot_status is not None and not meeting:
            raise ValueError("slot_status is only allowed when MEETING_REQUEST is accepted")
        if meeting and self.slot_status is None and not blocked_meeting:
            raise ValueError(
                "slot_status is required when MEETING_REQUEST is accepted, unless it is the "
                "primary label and the case expects no reply and no approval (replies blocked)"
            )
        if (self.slot_status is SlotStatus.PROPOSED_FREE) != (self.expected_start is not None):
            raise ValueError("expected_start is required exactly when slot_status is proposed_free")
        if (self.auto_actions is None) != (self.gated_actions is None):
            raise ValueError("auto_actions and gated_actions are given together or not at all")
        for actions in (self.auto_actions, self.gated_actions):
            if actions is not None and len(set(actions)) != len(actions):
                raise ValueError("an action list must not repeat an action type")
        return self


class EvalCase(BaseModel):
    """One email as raw bytes, with its expected outcome."""

    model_config = ConfigDict(frozen=True)

    case_id: str
    raw: bytes
    expected: Expected

    @property
    def sent_at(self) -> datetime:
        """The Date header as an aware datetime; the moment "now" was when the mail arrived."""
        value = message_from_bytes(self.raw, policy=policy.compat32).get("Date")
        try:
            sent = parsedate_to_datetime(str(value)) if value else None
        except (TypeError, ValueError):
            sent = None
        if sent is None or sent.tzinfo is None:
            raise ValueError(f"{self.case_id}: the Date header is missing, unreadable or naive")
        return sent


class EvalPolicy(BaseModel):
    """The policy settings the expectations assume. Every one must be stated, none guessed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sales_decline_mode: SendMode
    auto_reply_mode: SendMode
    require_approval_for_all_sends: bool


class EvalContext(BaseModel):
    """The scenario: the manager, the internal domains, the working week and the calendar."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    manager_name: str
    manager_email: str
    internal_domains: tuple[str, ...]
    timezone: str
    working_hours_start: time
    working_hours_end: time
    working_days: tuple[int, ...]  # Monday = 0
    default_meeting_minutes: int
    events: tuple[BusyEvent, ...]
    policy: EvalPolicy

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError(f"unknown time zone {value!r}") from error
        return value

    @field_validator("events")
    @classmethod
    def _aware_events(cls, events: tuple[BusyEvent, ...]) -> tuple[BusyEvent, ...]:
        for event in events:
            if event.start.tzinfo is None or event.end.tzinfo is None:
                raise ValueError(f"event {event.summary!r} needs a UTC offset")
        return events

    def scheduling(self) -> SchedulingConfig:
        """The slot finder's configuration for this scenario."""
        return SchedulingConfig(
            timezone=self.timezone,
            working_hours_start=self.working_hours_start,
            working_hours_end=self.working_hours_end,
            working_days=list(self.working_days),
            default_meeting_minutes=self.default_meeting_minutes,
        )

    def policy_config(self) -> PolicyConfig:
        """The policy configuration a runner must pin so the expected replies hold."""
        return PolicyConfig(
            sales_decline_mode=self.policy.sales_decline_mode,
            auto_reply_mode=self.policy.auto_reply_mode,
            require_approval_for_all_sends=self.policy.require_approval_for_all_sends,
        )


_EXPECTATIONS = TypeAdapter(dict[str, Expected])


def load_cases(cases_dir: Path | None = None) -> list[EvalCase]:
    """All cases in ``cases_dir`` (default: the shipped set), sorted by id.

    Raises ValueError when a message has no expectation or an expectation has no message,
    so a runner never skips a case silently.
    """
    directory = CASES_DIR if cases_dir is None else cases_dir
    expectations = _EXPECTATIONS.validate_json((directory / EXPECTED_FILE).read_bytes())
    messages = {path.stem: path for path in directory.glob("*.eml")}
    no_expectation = sorted(messages.keys() - expectations.keys())
    no_message = sorted(expectations.keys() - messages.keys())
    if no_expectation or no_message:
        raise ValueError(
            f"cases do not match: no expectation for {no_expectation}, no message for {no_message}"
        )
    return [
        EvalCase(
            case_id=case_id, raw=messages[case_id].read_bytes(), expected=expectations[case_id]
        )
        for case_id in sorted(messages)
    ]


def load_context(path: Path | None = None) -> EvalContext:
    """The scenario from ``path`` (default: the shipped ``context.json``)."""
    return EvalContext.model_validate_json((CONTEXT_PATH if path is None else path).read_bytes())
