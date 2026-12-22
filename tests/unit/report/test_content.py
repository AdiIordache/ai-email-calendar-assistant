"""What the report holds, and its JSON form."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from assistant.domain.models import NEEDS_REVIEW_LABEL, ApprovalStatus, Outcome
from assistant.monitoring.service_levels import Records
from assistant.report.content import Section, to_json
from assistant.resilience.rules import CIRCUITS, BreakerMode, BreakerStatus, CircuitState
from tests.unit.monitoring.builders import NOW, approval, audit_entry
from tests.unit.report.support import make_report


def _breaker(**changes: Any) -> BreakerStatus:
    closed = BreakerStatus(
        state=CircuitState.CLOSED,
        mode=BreakerMode.AUTO,
        consecutive_failures=0,
        last_failure_at=None,
        opened_at=None,
        open_until=None,
        open_seconds=None,
        trial_started_at=None,
        updated_at=NOW,
    )
    return replace(closed, **changes)


def test_the_newest_emails_come_first_up_to_the_limit() -> None:
    entries = [
        audit_entry("old", received_at=NOW - timedelta(hours=2)),
        audit_entry("new", received_at=NOW - timedelta(minutes=1)),
        audit_entry("middle", received_at=NOW - timedelta(hours=1)),
    ]

    report = make_report(Records(entries, [], [], []), limit=2)

    assert report.emails is not None
    assert [email.message_id for email in report.emails] == ["new", "middle"]


def test_an_email_shows_its_latest_request_also_when_only_the_pending_ones_hold_it() -> None:
    old = approval("r1", status=ApprovalStatus.EXPIRED, created_at=NOW - timedelta(hours=5))
    new = approval("r2", created_at=NOW - timedelta(hours=1))

    report = make_report(Records([audit_entry()], [old], [new], []))

    assert report.emails is not None
    assert report.emails[0].approval is ApprovalStatus.PENDING


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"outcome": Outcome.FAILED, "error": "HTTP 500"}, "HTTP 500"),
        (
            {"outcome": Outcome.NEEDS_REVIEW, "block_reasons": ["bulk mail", "no-reply sender"]},
            "bulk mail; no-reply sender",
        ),
        (
            {"outcome": Outcome.NEEDS_REVIEW, "error": "HTTP 500", "block_reasons": ["bulk mail"]},
            "HTTP 500; bulk mail",
        ),
        # it got the label without ending in review
        ({"labels": ["TASK", NEEDS_REVIEW_LABEL], "block_reasons": ["bulk mail"]}, "bulk mail"),
        ({"outcome": Outcome.NEEDS_REVIEW}, None),
        ({"outcome": Outcome.COMPLETED, "block_reasons": ["bulk mail"]}, None),
        ({"outcome": Outcome.AWAITING_APPROVAL, "block_reasons": ["bulk mail"]}, None),
    ],
)
def test_the_reason_is_given_when_an_email_failed_or_needs_review(
    changes: dict[str, Any], expected: str | None
) -> None:
    entry = audit_entry(**changes)

    report = make_report(Records([entry], [], [], []))

    assert report.emails is not None
    assert report.emails[0].reason == expected


def test_the_reason_is_cleaned_and_cut_like_a_subject() -> None:
    error = "refused\n\x1b[31m for dana@example.com password=hunter2hunter2 \u202e" + "x" * 500
    entry = audit_entry(outcome=Outcome.FAILED, error=error)

    [email] = json.loads(to_json(make_report(Records([entry], [], [], []))))["emails"]

    assert email["reason"].startswith("refused [31m for ***@example.com password=")
    assert "hunter2" not in email["reason"]
    assert "\u202e" not in email["reason"]
    assert len(email["reason"]) == 300


def test_the_connections_are_the_known_circuits_and_any_other_stored_one() -> None:
    until = NOW + timedelta(minutes=5)
    stored = {
        "gmail": _breaker(
            state=CircuitState.OPEN, opened_at=NOW, open_until=until, open_reason="5 \x1b[31mfailed"
        ),
        "llm": _breaker(mode=BreakerMode.FORCED_OPEN),
        "extra": _breaker(),
    }

    found = make_report(Records([], [], [], []), stored).connections

    assert found is not None
    assert [circuit.name for circuit in found.circuits] == [*CIRCUITS, "extra"]
    gmail, calendar, llm, *_ = found.circuits
    assert (gmail.state, gmail.since, gmail.retry_at) == ("open", NOW, until)
    assert gmail.reason == "5 [31mfailed"
    assert calendar.state == "closed"
    assert (llm.state, llm.reason) == ("forced_open", "set by an operator")
    assert found.last_email_received_at is None


@pytest.mark.parametrize(
    ("section", "key"),
    [
        (Section.EMAILS, "emails"),
        (Section.LEVELS, "service_levels"),
        (Section.CONNECTIONS, "connections"),
    ],
)
def test_the_json_holds_only_the_sections_asked_for(section: Section, key: str) -> None:
    report = make_report(Records([audit_entry()], [], [], []), sections=frozenset({section}))

    assert set(json.loads(to_json(report))) == {"generated_at", key}


def test_the_json_document() -> None:
    entry = audit_entry(outcome=Outcome.COMPLETED, subject="\x1b[2JQ2\u202e plan\u3164")
    document = json.loads(to_json(make_report(Records([entry], [], [], []))))

    [email] = document["emails"]
    assert email["received_at"] == "2026-03-02T08:55:00Z"
    assert email["subject"] == "[2JQ2 plan"  # cleaned as in the text
    assert email["sender"] == "dana@example.com"
    assert email["label"] == "MEETING_REQUEST"
    assert email["outcome"] == "completed"
    assert email["approval"] is None
    assert email["reason"] is None
    assert email["actions"][0] == {
        "type": "apply_labels",
        "mode": "auto",
        "status": "done",
        "detail": None,
    }
    levels = document["service_levels"]
    assert [window["hours"] for window in levels["windows"]] == [24, 168]
    assert levels["windows"][0]["handling_time"] == {"samples": 1, "p50": 300.0, "p95": None}
    assert levels["in_progress"] == 0
    assert document["connections"]["last_email_received_at"] == "2026-03-02T08:55:00Z"


def test_nothing_secret_is_in_the_json() -> None:
    request = approval("r1")
    text = to_json(make_report(Records([audit_entry()], [request], [request], [])))

    assert request.token not in text
    assert request.draft_body not in text
    assert audit_entry().summary not in text
