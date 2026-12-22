"""The settings and the calendar every case runs in."""

from __future__ import annotations

from datetime import time

import pytest

from assistant.config import PolicyConfig, SchedulingConfig, SendMode
from evals.loader import EvalPolicy
from evals.scenario import eval_calendar, eval_settings

from .runner_fakes import CONTEXT, SETTINGS


def test_the_settings_are_the_scenarios() -> None:
    assert SETTINGS.scheduling() == SchedulingConfig(
        timezone="Europe/Berlin",
        working_hours_start=time(9, 0),
        working_hours_end=time(17, 0),
        working_days=[0, 1, 2, 3, 4],
        default_meeting_minutes=30,
    )
    assert SETTINGS.policy() == PolicyConfig(
        sales_decline_mode=SendMode.AUTO,
        auto_reply_mode=SendMode.AUTO,
        require_approval_for_all_sends=False,
    )
    assert SETTINGS.manager_address == SETTINGS.gmail_address == CONTEXT.manager_email


def test_the_settings_follow_a_scenario_that_differs_from_the_defaults() -> None:
    other = CONTEXT.model_copy(
        update={
            "timezone": "Asia/Tokyo",
            "working_hours_start": time(8, 0),
            "working_hours_end": time(16, 0),
            "working_days": (0, 1, 2),
            "default_meeting_minutes": 45,
            "policy": EvalPolicy(
                sales_decline_mode=SendMode.APPROVAL,
                auto_reply_mode=SendMode.OFF,
                require_approval_for_all_sends=True,
            ),
        }
    )
    settings = eval_settings(other)

    assert settings.scheduling() == SchedulingConfig(
        timezone="Asia/Tokyo",
        working_hours_start=time(8, 0),
        working_hours_end=time(16, 0),
        working_days=[0, 1, 2],
        default_meeting_minutes=45,
    )
    assert settings.policy() == PolicyConfig(
        sales_decline_mode=SendMode.APPROVAL,
        auto_reply_mode=SendMode.OFF,
        require_approval_for_all_sends=True,
    )


def test_the_settings_ignore_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEETING_SEARCH_DAYS", "3")
    monkeypatch.setenv("LABEL_PREFIX", "AI/")
    monkeypatch.setenv("MANAGER_NAME", "Someone Else")
    monkeypatch.setenv("SALES_DECLINE_MODE", "off")
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-key")
    assert eval_settings(CONTEXT) == SETTINGS


def test_a_setting_can_be_overridden() -> None:
    assert eval_settings(CONTEXT, meeting_alternatives=1).meeting_alternatives == 1


async def test_the_calendar_holds_the_scenarios_events() -> None:
    first = min(event.start for event in CONTEXT.events)
    last = max(event.end for event in CONTEXT.events)
    listed = await eval_calendar(CONTEXT).list_events(first, last)
    assert sorted(e.start for e in listed) == sorted(e.start for e in CONTEXT.events)
