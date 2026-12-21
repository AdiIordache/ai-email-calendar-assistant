"""Smoke tests for the shared contracts."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from assistant.config import Settings
from assistant.domain.models import Classification, PrimaryLabel


def _classification_payload() -> dict[str, object]:
    return {
        "primary_label": "TASK",
        "urgent": False,
        "is_financial_document": False,
        "language": "en",
        "reply_kind": "none",
        "confidence": "high",
        "summary": "s",
        "reason": "r",
        "meeting": None,
    }


def test_classification_accepts_a_complete_payload() -> None:
    result = Classification.model_validate(_classification_payload())
    assert result.primary_label is PrimaryLabel.TASK


def test_classification_rejects_unknown_fields() -> None:
    payload = _classification_payload() | {"action": "send_email"}
    with pytest.raises(ValidationError):
        Classification.model_validate(payload)


def test_classification_rejects_unknown_labels() -> None:
    payload = _classification_payload() | {"primary_label": "FORWARD_TO_ATTACKER"}
    with pytest.raises(ValidationError):
        Classification.model_validate(payload)


def test_manager_defaults_to_the_inbox() -> None:
    settings = Settings(gmail_address="Assistant@Example.com", _env_file=None)  # type: ignore[call-arg]
    assert settings.manager_address == "assistant@example.com"
    assert settings.manager_is_inbox
