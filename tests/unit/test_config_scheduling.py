"""Scheduling settings are validated when the settings load, not at the first meeting."""

import pytest
from pydantic import ValidationError

from assistant.config import SchedulingConfig, Settings


def _settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def test_defaults_are_valid() -> None:
    scheduling = _settings().scheduling()
    assert scheduling.alternatives == 3
    assert scheduling.search_days == 10


def test_alternatives_and_search_days_come_from_the_settings() -> None:
    scheduling = _settings(meeting_alternatives=5, meeting_search_days=4).scheduling()
    assert (scheduling.alternatives, scheduling.search_days) == (5, 4)


@pytest.mark.parametrize(
    ("values", "variable"),
    [
        ({"manager_timezone": "Mars/Base"}, "MANAGER_TIMEZONE"),
        ({"working_days": "0,1,x"}, "WORKING_DAYS"),
        ({"working_days": ""}, "WORKING_DAYS"),
        ({"working_days": "0,7"}, "WORKING_DAYS"),
        ({"working_hours_start": "17:00", "working_hours_end": "09:00"}, "WORKING_HOURS_END"),
        ({"meeting_buffer_minutes": -30}, "MEETING_BUFFER_MINUTES"),
        ({"default_meeting_minutes": 0}, "DEFAULT_MEETING_MINUTES"),
        ({"meeting_alternatives": -1}, "MEETING_ALTERNATIVES"),
        ({"meeting_search_days": 0}, "MEETING_SEARCH_DAYS"),
    ],
)
def test_bad_values_fail_at_load_and_name_the_variable(
    values: dict[str, object], variable: str
) -> None:
    with pytest.raises(ValidationError, match=variable):
        _settings(**values)


def test_a_negative_buffer_cannot_be_constructed_directly() -> None:
    with pytest.raises(ValidationError, match="MEETING_BUFFER_MINUTES"):
        SchedulingConfig(buffer_minutes=-30)
