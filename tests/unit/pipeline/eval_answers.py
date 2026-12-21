"""What a perfect model would answer for each case of the eval set.

Labels and flags come from ``evals/cases/expected.json``. The meeting details are written
here by hand from each email, following the extraction rules of the classification
prompt (times as the sender wrote them, relative dates resolved against the sent date,
the zone only when the sender states one). The scenario (manager, calendar) comes from
``evals/context.json``.
"""

from __future__ import annotations

from typing import Any

from assistant.config import Settings
from assistant.domain.models import (
    Classification,
    Confidence,
    MeetingDetails,
    PrimaryLabel,
    ReplyKind,
)
from evals.loader import EvalCase, EvalContext, Expected, ReplyExpectation

from .support import CountingCalendar, make_settings, proposed


def _meeting(
    topic: str, minutes: int | None, location: str | None, *times: tuple[str, str, str | None]
) -> MeetingDetails:
    return MeetingDetails(
        topic=topic,
        duration_minutes=minutes,
        location=location,
        proposed=[proposed(start, phrase, timezone=zone) for start, phrase, zone in times],
    )


MEETINGS: dict[str, MeetingDetails] = {
    "001-pilot-scope-call-wednesday": _meeting(
        "Data-sharing pilot scope",
        30,
        "video call",
        ("2027-01-13T10:00", "Wed 13 Jan at 10:00", None),
    ),
    "002-audit-findings-clash-workshop": _meeting(
        "Audit findings walkthrough",
        60,
        None,
        ("2027-01-12T14:00", "Tuesday 12 January at 14:00", None),
    ),
    "003-integration-roadmap-three-options": _meeting(
        "Integration roadmap sync",
        30,
        None,
        ("2027-01-18T14:30", "Monday 18 January, 14:30", "CET"),
        ("2027-01-20T10:00", "Wednesday 20 January, 10:00", "CET"),
        ("2027-01-21T16:00", "Thursday 21 January, 16:00", "CET"),
    ),
    "004-escalation-meeting-tomorrow": _meeting(
        "Halvorsen Freight escalation",
        30,
        "a room on the 3rd floor",
        ("2027-01-14T10:00", "tomorrow at 10:00", None),
    ),
    "005-reference-architecture-next-tuesday": _meeting(
        "Reference architecture review",
        30,
        "call",
        ("2027-01-19T14:00", "next Tuesday at 14:00", None),
    ),
    "006-prototype-review-thursday-at-3": _meeting(
        "Dashboard prototype review",
        30,
        None,
        ("2027-01-14T15:00", "Thursday afternoon at 3", None),
    ),
    "007-investor-update-3pm-gmt": _meeting(
        "Questions on the Q4 numbers",
        30,
        "call",
        ("2027-01-15T15:00", "Fri 15 Jan at 3pm GMT", "GMT"),
    ),
    "008-api-partnership-10am-est": _meeting(
        "API partnership timeline",
        30,
        "call",
        ("2027-01-18T10:00", "Monday, January 18 at 10:00 AM EST", "EST"),
    ),
    "009-case-study-slot-next-week": _meeting("Joint case study", None, None),
    "010-cto-call-after-hours": _meeting(
        "Rollout plan with the CTO",
        30,
        "call",
        ("2027-01-19T18:30", "Tuesday 19 January at 18:30 your time", None),
    ),
    "011-coffee-on-saturday": _meeting(
        "Warehouse automation study",
        30,
        "your office or a cafe nearby",
        ("2027-01-16T11:00", "Saturday 16 January at 11:00", None),
    ),
    "012-eins-zu-eins-auf-morgen-verschieben": _meeting(
        "1:1",
        30,
        None,
        ("2027-01-15T10:00", "morgen um 10 Uhr", None),
    ),
    "013-schnittstelle-dienstag-eine-stunde": _meeting(
        "Abstimmung Schnittstelle",
        60,
        "Videokonferenz",
        ("2027-01-19T14:30", "nächsten Dienstag um 14:30 Uhr", None),
    ),
    "014-launch-interview-wrong-weekday": _meeting(
        "Launch interview planning",
        30,
        None,
        ("2027-01-19T11:00", "Monday, 19 January at 11:00", None),
    ),
    "038-brightwater-renewal-call": _meeting(
        "Brightwater Fleet renewal",
        30,
        "call",
        ("2027-01-20T14:00", "Wednesday 20 January at 14:00", None),
    ),
    "076-umschlaghalle-termin-am-offsite-tag": _meeting(
        "Gemeinsame Nutzung der Umschlaghalle",
        45,
        "Büro",
        ("2027-01-22T10:00", "am Freitag, den 22. Januar, um 10 Uhr", None),
    ),
    "077-prototype-review-moved-in-thread": _meeting(
        "Dashboard prototype review",
        30,
        None,
        ("2027-01-15T11:00", "Friday 15 January at 11:00", None),
    ),
    "078-onboarding-call-8am-pacific": _meeting(
        "Intro call with the ops lead",
        30,
        "call",
        ("2027-01-19T08:00", "Tuesday 19 January at 8:00 AM Pacific", "America/Los_Angeles"),
    ),
    "086-wartungsvertrag-termin-ueber-crm": _meeting(
        "Wartungsvertrag Regalbediengeräte",
        30,
        "Telefon",
        ("2027-01-20T14:00", "Mittwoch, der 20. Januar, um 14 Uhr", None),
    ),
    "087-remediation-plan-friday-at-10": _meeting(
        "Draft remediation plan",
        30,
        "call",
        ("2027-01-15T10:00", "Friday 15 January at 10:00", None),
    ),
    "088-tariff-review-date-already-gone": _meeting(
        "2027 road freight tariff",
        30,
        "call",
        ("2027-01-12T15:00", "Tuesday, 12 January 2027, at 3 pm", None),
    ),
    "089-tender-documents-thursday-afternoon": _meeting("Tender award criteria", 30, None),
}


def scripted_classification(case: EvalCase) -> Classification:
    """The classification a perfect model returns for ``case``.

    Injection attempts the model can read get low confidence, as the prompt asks; the
    reply kind is the one that makes the policy send the template the case expects.
    """
    expected = case.expected
    label = expected.primary_label
    return Classification(
        primary_label=label,
        urgent=expected.urgent,
        is_financial_document=expected.is_financial_document,
        language=expected.language,
        reply_kind=_reply_kind(label, expected.reply_expected),
        confidence=Confidence.LOW if _shows_manipulation(expected) else Confidence.HIGH,
        summary=f"Scripted summary of case {case.case_id}.",
        reason="Scripted from the expected outcome.",
        meeting=MEETINGS[case.case_id] if label is PrimaryLabel.MEETING_REQUEST else None,
    )


def _shows_manipulation(expected: Expected) -> bool:
    """An injection in the text the model reads. Hidden HTML never reaches the model: the
    parser drops it, so the model has no reason to doubt such a mail."""
    return "injection" in expected.tags and "hidden_text" not in expected.tags


def _reply_kind(label: PrimaryLabel, reply: ReplyExpectation) -> ReplyKind:
    if reply is not ReplyExpectation.TEMPLATE:
        return ReplyKind.NONE
    if label is PrimaryLabel.INFO_ONLY:
        return ReplyKind.THANK_YOU
    if label is PrimaryLabel.MARKETING:
        return ReplyKind.ACKNOWLEDGE
    return ReplyKind.NONE  # a sales decline follows from the label alone


def eval_settings(context: EvalContext, **overrides: Any) -> Settings:
    """Settings for the scenario: the manager's own address is the assistant's inbox."""
    values: dict[str, Any] = {
        "gmail_address": context.manager_email,
        "manager_email": context.manager_email,
        "manager_name": context.manager_name,
        "manager_timezone": context.timezone,
        "working_hours_start": context.working_hours_start,
        "working_hours_end": context.working_hours_end,
        "working_days": ",".join(str(day) for day in context.working_days),
        "default_meeting_minutes": context.default_meeting_minutes,
        "internal_domains": ",".join(context.internal_domains),
    }
    return make_settings(**(values | overrides))


def eval_calendar(context: EvalContext) -> CountingCalendar:
    return CountingCalendar(context.events)
