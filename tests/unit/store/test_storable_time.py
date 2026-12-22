"""The time an audit entry gets when the sender's Date header holds a nonsense one."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from assistant.store.rules import as_utc, storable_time

FALLBACK = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
EAST, WEST = timezone(timedelta(hours=14)), timezone(timedelta(hours=-12))


@pytest.mark.parametrize("zone", [UTC, EAST, WEST])
@pytest.mark.parametrize("moment", [datetime.min, datetime.max])
def test_a_time_at_the_end_of_the_calendar_is_replaced(moment: datetime, zone: timezone) -> None:
    assert storable_time(moment.replace(tzinfo=zone), FALLBACK) == FALLBACK


@pytest.mark.parametrize("zone", [UTC, EAST, WEST])
@pytest.mark.parametrize(
    "moment", [datetime(1, 1, 3), datetime(2026, 3, 3), datetime(9999, 12, 29)]
)
def test_any_other_time_is_kept_and_can_be_stored(moment: datetime, zone: timezone) -> None:
    aware = moment.replace(tzinfo=zone)

    assert storable_time(aware, FALLBACK) == aware
    as_utc(aware)
