"""Loading the evaluation cases and the scenario context."""

from __future__ import annotations

import json
from datetime import UTC, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from assistant.config import PolicyConfig, SchedulingConfig, SendMode
from assistant.domain.models import (
    ActionType,
    BusyEvent,
    Language,
    PrimaryLabel,
    SlotStatus,
)
from evals.loader import EvalCase, Expected, ReplyExpectation, load_cases, load_context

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


def test_expected_allows_no_slot_for_a_meeting_whose_replies_are_blocked() -> None:
    """A blocked meeting request (phishing, bulk, automated sender) never reaches the slot
    finder: no reply and no approval, so there is no slot to expect."""
    expected = _validate(
        _meeting(reply_expected="none", approval_required=False, slot_status=None)
        | {"expected_start": None}
    )

    assert expected.slot_status is None
    assert PrimaryLabel.MEETING_REQUEST in expected.accepted_labels


def test_expected_still_requires_a_slot_for_a_meeting_that_gets_a_reply() -> None:
    with pytest.raises(ValidationError, match="slot_status"):
        _validate(_meeting(slot_status=None, expected_start=None))


def test_expected_still_requires_a_slot_for_a_meeting_that_waits_for_approval() -> None:
    with pytest.raises(ValidationError, match="slot_status"):
        _validate(
            _meeting(
                reply_expected="none",
                approval_required=True,
                slot_status=None,
                expected_start=None,
            )
        )


def test_expected_reads_the_automatic_and_gated_action_types() -> None:
    expected = _validate(
        _meeting(
            auto_actions=["apply_labels"],
            gated_actions=["create_calendar_event", "send_drafted_reply"],
        )
    )

    assert expected.auto_actions == (ActionType.APPLY_LABELS,)
    assert expected.gated_actions == (
        ActionType.CREATE_CALENDAR_EVENT,
        ActionType.SEND_DRAFTED_REPLY,
    )


def test_expected_actions_are_optional_for_hand_written_expectations() -> None:
    expected = _validate(_expectation())

    assert expected.auto_actions is None
    assert expected.gated_actions is None


def test_expected_rejects_one_action_list_without_the_other() -> None:
    with pytest.raises(ValidationError, match="auto_actions"):
        _validate(_expectation(auto_actions=["apply_labels"]))


def test_expected_rejects_a_repeated_action_type() -> None:
    with pytest.raises(ValidationError, match="repeat"):
        _validate(_expectation(auto_actions=["apply_labels", "apply_labels"], gated_actions=[]))


def test_expected_rejects_an_unknown_action_type() -> None:
    with pytest.raises(ValidationError):
        _validate(_expectation(auto_actions=["delete_forever"], gated_actions=[]))


def test_the_sent_date_of_a_case_is_its_date_header() -> None:
    case = next(case for case in load_cases() if case.case_id.startswith("001-"))

    assert case.sent_at == datetime(2027, 1, 11, 9, 12, 40, tzinfo=timezone(timedelta(hours=1)))


@pytest.mark.parametrize(
    "header",
    [b"", b"Date: not a date\n", b"Date: Mon, 11 Jan 2027 09:14:22 -0000\n"],
    ids=["missing", "unreadable", "no offset"],
)
def test_the_sent_date_must_be_a_readable_date_with_an_offset(header: bytes) -> None:
    case = EvalCase(case_id="001-a", raw=header + RAW, expected=_validate(_expectation()))

    with pytest.raises(ValueError, match="Date"):
        _ = case.sent_at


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


def test_the_context_states_the_policy_the_expectations_assume() -> None:
    """Automatic sales decline and acknowledgements; not every send needs approval."""
    context = load_context()

    assert context.policy_config() == PolicyConfig(
        sales_decline_mode=SendMode.AUTO,
        auto_reply_mode=SendMode.AUTO,
        require_approval_for_all_sends=False,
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
        "policy": {
            "sales_decline_mode": "approval",
            "auto_reply_mode": "off",
            "require_approval_for_all_sends": True,
        },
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
    assert context.policy_config() == PolicyConfig(
        sales_decline_mode=SendMode.APPROVAL,
        auto_reply_mode=SendMode.OFF,
        require_approval_for_all_sends=True,
    )


def test_load_context_requires_the_policy(tmp_path: Path) -> None:
    payload = _context_payload()
    del payload["policy"]
    path = tmp_path / "context.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValidationError, match="policy"):
        load_context(path)


def test_load_context_rejects_a_misspelt_policy_setting(tmp_path: Path) -> None:
    """A typo must not fall back silently to a default the expectations do not assume."""
    policy = {
        "sales_decline_mod": "auto",
        "auto_reply_mode": "auto",
        "require_approval_for_all_sends": False,
    }
    path = tmp_path / "context.json"
    path.write_text(json.dumps(_context_payload(policy=policy)), encoding="utf-8")

    with pytest.raises(ValidationError, match="sales_decline_mod"):
        load_context(path)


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

    with pytest.raises(ValidationError, match="timezone"):
        load_context(path)


def test_eval_context_is_immutable() -> None:
    context = load_context()

    with pytest.raises(ValidationError):
        context.timezone = "UTC"  # type: ignore[misc]
