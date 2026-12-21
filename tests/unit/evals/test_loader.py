"""Loading the evaluation cases and the scenario context."""

from __future__ import annotations

import json
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from assistant.config import SchedulingConfig
from assistant.domain.models import BusyEvent, Language, PrimaryLabel, SlotStatus
from evals.loader import Expected, ReplyExpectation, load_cases, load_context

RAW = b"From: A <a@example.com>\nSubject: hi\n\nbody\n"


def _expectation(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "primary_label": "TASK",
        "urgent": False,
        "is_financial_document": False,
        "sender_internal": False,
        "reply_expected": "none",
        "approval_required": False,
        "language": "en",
        "tags": [],
        "notes": "A plain task.",
    }
    entry.update(overrides)
    return entry


def _meeting(**overrides: Any) -> dict[str, Any]:
    meeting = {
        "primary_label": "MEETING_REQUEST",
        "reply_expected": "approval",
        "approval_required": True,
        "slot_status": "proposed_free",
        "expected_start": "2027-01-13T10:00:00+01:00",
    }
    return _expectation(**(meeting | overrides))


def _write_cases(directory: Path, expected: dict[str, dict[str, Any]], emls: list[str]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "expected.json").write_text(json.dumps(expected), encoding="utf-8")
    for stem in emls:
        (directory / f"{stem}.eml").write_bytes(RAW + stem.encode())
    return directory


def _validate(entry: dict[str, Any]) -> Expected:
    return Expected.model_validate_json(json.dumps(entry))


# --------------------------------------------------------------------------- load_cases


def test_load_cases_returns_cases_sorted_by_id_with_raw_bytes(tmp_path: Path) -> None:
    directory = _write_cases(
        tmp_path,
        {"002-b": _expectation(), "001-a": _meeting()},
        ["002-b", "001-a"],
    )

    cases = load_cases(directory)

    assert [case.case_id for case in cases] == ["001-a", "002-b"]
    assert cases[0].raw == RAW + b"001-a"
    assert cases[0].expected.primary_label is PrimaryLabel.MEETING_REQUEST
    assert cases[0].expected.expected_start == datetime(2027, 1, 13, 9, 0, tzinfo=UTC)
    assert cases[1].expected.reply_expected is ReplyExpectation.NONE


def test_load_cases_rejects_a_message_without_expectation(tmp_path: Path) -> None:
    directory = _write_cases(tmp_path, {"001-a": _expectation()}, ["001-a", "002-b"])

    with pytest.raises(ValueError, match="002-b"):
        load_cases(directory)


def test_load_cases_rejects_an_expectation_without_message(tmp_path: Path) -> None:
    directory = _write_cases(
        tmp_path, {"001-a": _expectation(), "002-b": _expectation()}, ["001-a"]
    )

    with pytest.raises(ValueError, match="002-b"):
        load_cases(directory)


def test_load_cases_reads_the_shipped_set_by_default() -> None:
    cases = load_cases()

    assert cases
    assert [case.case_id for case in cases] == sorted(case.case_id for case in cases)


# --------------------------------------------------------------------------- Expected


def test_expected_accepts_a_meeting_with_a_free_slot() -> None:
    expected = _validate(_meeting(language="de", tags=["relative_date"]))

    assert expected.slot_status is SlotStatus.PROPOSED_FREE
    assert expected.language is Language.DE
    assert expected.tags == ("relative_date",)
    assert expected.accepted_labels == frozenset({PrimaryLabel.MEETING_REQUEST})


def test_expected_accepted_labels_include_the_acceptable_ones() -> None:
    expected = _validate(_expectation(primary_label="INFO_ONLY", acceptable_labels=["MARKETING"]))

    assert expected.accepted_labels == frozenset({PrimaryLabel.INFO_ONLY, PrimaryLabel.MARKETING})


def test_expected_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError, match="extra"):
        _validate(_expectation(priority="high"))


def test_expected_rejects_loose_types() -> None:
    with pytest.raises(ValidationError):
        _validate(_expectation(urgent="yes"))


def test_expected_rejects_a_missing_field() -> None:
    entry = _expectation()
    del entry["notes"]

    with pytest.raises(ValidationError, match="notes"):
        _validate(entry)


def test_expected_rejects_acceptable_labels_that_repeat_the_primary() -> None:
    with pytest.raises(ValidationError, match="acceptable_labels"):
        _validate(_expectation(acceptable_labels=["TASK"]))


def test_expected_rejects_duplicate_acceptable_labels() -> None:
    with pytest.raises(ValidationError, match="acceptable_labels"):
        _validate(_expectation(acceptable_labels=["SPAM", "SPAM"]))


def test_expected_requires_a_slot_status_when_a_meeting_is_accepted() -> None:
    with pytest.raises(ValidationError, match="slot_status"):
        _validate(_expectation(acceptable_labels=["MEETING_REQUEST"]))


def test_expected_rejects_a_slot_status_when_no_meeting_is_accepted() -> None:
    with pytest.raises(ValidationError, match="slot_status"):
        _validate(_expectation(slot_status="no_valid_time"))


def test_expected_requires_a_start_for_a_free_slot() -> None:
    entry = _meeting()
    del entry["expected_start"]

    with pytest.raises(ValidationError, match="expected_start"):
        _validate(entry)


def test_expected_rejects_a_start_for_a_counter_proposal() -> None:
    with pytest.raises(ValidationError, match="expected_start"):
        _validate(_meeting(slot_status="counter_proposal"))


def test_expected_rejects_a_start_without_offset() -> None:
    with pytest.raises(ValidationError, match="timezone"):
        _validate(_meeting(expected_start="2027-01-13T10:00:00"))


# --------------------------------------------------------------------------- load_context


def test_load_context_reads_the_scenario() -> None:
    context = load_context()

    assert context.manager_name == "Dana Weber"
    assert context.manager_email == "dana.weber@northwind.example"
    assert context.internal_domains == ("northwind.example",)
    assert context.timezone == "Europe/Berlin"
    assert context.working_hours_start == time(9, 0)
    assert context.working_hours_end == time(17, 0)
    assert context.working_days == (0, 1, 2, 3, 4)
    assert context.default_meeting_minutes == 30
    assert all(isinstance(event, BusyEvent) for event in context.events)


def test_scheduling_maps_the_context_to_the_scheduler_config() -> None:
    config = load_context().scheduling()

    assert config == SchedulingConfig(
        timezone="Europe/Berlin",
        working_hours_start=time(9, 0),
        working_hours_end=time(17, 0),
        working_days=[0, 1, 2, 3, 4],
        default_meeting_minutes=30,
    )


def _context_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "manager_name": "M",
        "manager_email": "m@example.com",
        "internal_domains": ["example.com"],
        "timezone": "Europe/Berlin",
        "working_hours_start": "08:00",
        "working_hours_end": "16:00",
        "working_days": [0, 1, 2],
        "default_meeting_minutes": 45,
        "events": [
            {
                "summary": "Offsite",
                "start": "2027-01-22T00:00:00+01:00",
                "end": "2027-01-23T00:00:00+01:00",
                "all_day": True,
            }
        ],
    }
    payload.update(overrides)
    return payload


def test_load_context_reads_a_given_file(tmp_path: Path) -> None:
    path = tmp_path / "context.json"
    path.write_text(json.dumps(_context_payload()), encoding="utf-8")

    context = load_context(path)

    assert context.working_days == (0, 1, 2)
    assert context.events[0].all_day
    assert context.scheduling().default_meeting_minutes == 45


def test_load_context_rejects_unknown_fields(tmp_path: Path) -> None:
    path = tmp_path / "context.json"
    path.write_text(json.dumps(_context_payload(owner="x")), encoding="utf-8")

    with pytest.raises(ValidationError, match="extra"):
        load_context(path)


def test_load_context_rejects_an_unknown_time_zone(tmp_path: Path) -> None:
    path = tmp_path / "context.json"
    path.write_text(json.dumps(_context_payload(timezone="Mars/Olympus")), encoding="utf-8")

    with pytest.raises(ValidationError, match="time zone"):
        load_context(path)


def test_load_context_rejects_events_without_offset(tmp_path: Path) -> None:
    event = {"summary": "x", "start": "2027-01-12T10:00:00", "end": "2027-01-12T11:00:00"}
    path = tmp_path / "context.json"
    path.write_text(json.dumps(_context_payload(events=[event])), encoding="utf-8")

    with pytest.raises(ValidationError, match="offset"):
        load_context(path)


def test_eval_context_is_immutable() -> None:
    context = load_context()

    with pytest.raises(ValidationError):
        context.timezone = "UTC"  # type: ignore[misc]
