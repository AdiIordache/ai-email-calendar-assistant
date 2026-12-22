"""A report over records made by hand."""

from __future__ import annotations

from assistant.monitoring.service_levels import Records
from assistant.monitoring.text import cleaner
from assistant.report.content import Report, Section, build_report
from assistant.resilience.rules import BreakerStatus
from tests.builders import make_settings
from tests.unit.monitoring.builders import NOW

SETTINGS = make_settings(
    manager_timezone="Europe/Berlin",
    database_url="postgresql://assistant:PRIVATE-password@db.invalid/assistant",
)


def make_report(
    records: Records,
    circuits: dict[str, BreakerStatus] | None = None,
    *,
    limit: int = 20,
    sections: frozenset[Section] = frozenset(Section),
) -> Report:
    return build_report(
        records,
        circuits or {},
        sections=sections,
        limit=limit,
        clean=cleaner(SETTINGS),
        now=NOW,
    )
