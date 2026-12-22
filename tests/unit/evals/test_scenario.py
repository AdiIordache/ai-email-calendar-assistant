"""The settings and the calendar every case runs in."""

from __future__ import annotations

import pytest

from evals.scenario import eval_calendar, eval_settings

from .runner_fakes import CONTEXT, SETTINGS


def test_the_settings_are_the_scenarios() -> None:
    assert SETTINGS.scheduling() == CONTEXT.scheduling()
    assert SETTINGS.policy() == CONTEXT.policy_config()
    assert SETTINGS.manager_address == SETTINGS.gmail_address == CONTEXT.manager_email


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
