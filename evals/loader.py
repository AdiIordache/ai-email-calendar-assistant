"""Load the evaluation cases and the scenario they were written against.

A case is one RFC 822 file ``cases/<id>.eml`` plus its entry in ``cases/expected.json``.
The scenario (manager, working week, calendar) lives in ``context.json``; a runner feeds
its events to a fake calendar so the expected meeting slots stay valid.
"""

from __future__ import annotations

from datetime import time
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

from assistant.config import SchedulingConfig
from assistant.domain.models import BusyEvent, Language, PrimaryLabel, SlotStatus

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
        if (PrimaryLabel.MEETING_REQUEST in self.accepted_labels) != (self.slot_status is not None):
            raise ValueError("slot_status is required exactly when MEETING_REQUEST is accepted")
        if (self.slot_status is SlotStatus.PROPOSED_FREE) != (self.expected_start is not None):
            raise ValueError("expected_start is required exactly when slot_status is proposed_free")
        return self


class EvalCase(BaseModel):
    """One email as raw bytes, with its expected outcome."""

    model_config = ConfigDict(frozen=True)

    case_id: str
    raw: bytes
    expected: Expected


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
