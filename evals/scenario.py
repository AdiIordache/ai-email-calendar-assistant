"""The fixed world of every case: the manager's settings and calendar, from ``context.json``."""

from __future__ import annotations

from typing import Any

from assistant.config import Settings
from assistant.google.fake_calendar import FakeCalendar
from evals.loader import EvalContext


def eval_settings(context: EvalContext, **overrides: Any) -> Settings:
    """Settings for the scenario: the manager's own address is the assistant's inbox.

    Every setting is given a value, so neither the environment nor a .env file can change
    a prompt or a grade.
    """
    defaults = {
        name: field.get_default(call_default_factory=True)
        for name, field in Settings.model_fields.items()
    }
    scenario: dict[str, Any] = {
        "gmail_address": context.manager_email,
        "manager_email": context.manager_email,
        "manager_name": context.manager_name,
        "manager_timezone": context.timezone,
        "working_hours_start": context.working_hours_start,
        "working_hours_end": context.working_hours_end,
        "working_days": ",".join(str(day) for day in context.working_days),
        "default_meeting_minutes": context.default_meeting_minutes,
        "internal_domains": ",".join(context.internal_domains),
        **context.policy.model_dump(),
    }
    return Settings(_env_file=None, **(defaults | scenario | overrides))


def eval_calendar(context: EvalContext) -> FakeCalendar:
    """An in-memory calendar holding the scenario's events."""
    calendar = FakeCalendar()
    for event in context.events:
        calendar.add_busy(event.start, event.end, event.summary, event.transparent, event.all_day)
    return calendar
