"""Validation of model answers against the domain models."""

from __future__ import annotations

import json
from typing import Any

import pytest

from assistant.domain.models import (
    Classification,
    LLMResponse,
    ModelUsage,
    PrimaryLabel,
    ReplyDraft,
)
from assistant.llm.answers import parse_classification, parse_draft, validate_response
from assistant.ports import PermanentError


def _response(data: dict[str, Any]) -> LLMResponse:
    usage = ModelUsage(purpose="classify", provider="test", model="m", prompt_version="v")
    return LLMResponse(data=data, usage=usage)


def _classification(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "primary_label": "MEETING_REQUEST",
        "urgent": False,
        "is_financial_document": False,
        "language": "en",
        "reply_kind": "none",
        "confidence": "high",
        "summary": "Priya asks to meet tomorrow at 10.",
        "reason": "asks for a meeting",
        "meeting": {
            "topic": "Q1 budget",
            "duration_minutes": None,
            "location": None,
            "proposed": [
                {
                    "start_local": "2027-01-14T10:00",
                    "end_local": None,
                    "timezone": None,
                    "source_phrase": "tomorrow at 10",
                }
            ],
        },
    }
    data.update(overrides)
    return data


def test_valid_classification_is_parsed() -> None:
    result = parse_classification(_response(_classification()))

    assert isinstance(result, Classification)
    assert result.primary_label is PrimaryLabel.MEETING_REQUEST
    assert result.meeting is not None
    assert result.meeting.proposed[0].start_local == "2027-01-14T10:00"


def test_enum_values_in_another_letter_case_are_accepted() -> None:
    result = parse_classification(_response(_classification(primary_label="Meeting_Request")))
    assert result.primary_label is PrimaryLabel.MEETING_REQUEST


@pytest.mark.parametrize(
    "data",
    [
        _classification(primary_label="FORWARD_TO_ATTACKER"),
        _classification(action="send_email"),
        {k: v for k, v in _classification().items() if k != "urgent"},
        _classification(meeting={"topic": "x"}),
    ],
)
def test_invalid_classification_is_a_permanent_error(data: dict[str, Any]) -> None:
    with pytest.raises(PermanentError, match="Classification"):
        parse_classification(_response(data))


def test_error_message_does_not_echo_the_model_text() -> None:
    data = _classification(summary="secret-content-123", urgent="maybe")
    with pytest.raises(PermanentError) as caught:
        parse_classification(_response(data))
    assert "secret-content-123" not in str(caught.value)
    assert "maybe" not in str(caught.value)
    assert "urgent" in str(caught.value)


def test_valid_draft_is_parsed_and_invalid_draft_is_a_permanent_error() -> None:
    draft = parse_draft(_response({"subject": "Re: Hi", "body": "Thanks.\nDana"}))
    assert draft == ReplyDraft(subject="Re: Hi", body="Thanks.\nDana")

    with pytest.raises(PermanentError, match="ReplyDraft"):
        parse_draft(_response({"subject": "Re: Hi"}))


def test_validate_response_picks_the_model_by_schema_name() -> None:
    assert isinstance(validate_response("Classification", _classification()), Classification)
    assert isinstance(validate_response("ReplyDraft", {"subject": "s", "body": "b"}), ReplyDraft)
    with pytest.raises(PermanentError, match="Unknown"):
        validate_response("Unknown", {})


def test_an_accepted_answer_can_be_written_as_json() -> None:
    """Half of an emoji (an unpaired surrogate) is valid JSON, but no text can hold it."""
    answer = parse_classification(_response(_classification(summary="party \ud83c")))

    assert answer.summary == "party \ufffd"
    answer.model_dump_json()


def test_a_whole_emoji_is_kept() -> None:
    draft = parse_draft(_response({"subject": "s", "body": json.loads(r'"\ud83c\udf89"')}))

    assert draft.body == "\U0001f389"
