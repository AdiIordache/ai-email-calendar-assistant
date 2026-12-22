"""Payloads recorded in the history of a running workflow still load, and look the same again."""

from __future__ import annotations

import json
from typing import Any

import pytest

from assistant.domain.guardrails import BULK, RATE_LIMITED
from assistant.domain.models import Decision


def recorded_decision(block_reasons: list[str]) -> dict[str, Any]:
    """A decision as the history holds it, from the time ``replies_blocked`` was stored."""
    return {
        "primary_label": "SALES_OUTREACH",
        "urgent": False,
        "is_financial_document": False,
        "language": "en",
        "reply_kind": "none",
        "needs_review": False,
        "replies_blocked": bool(block_reasons),
        "block_reasons": block_reasons,
        "overrides": [],
        "summary": "A vendor pitches a tool.",
        "reason": "Unsolicited pitch.",
        "meeting": None,
    }


@pytest.mark.parametrize("block_reasons", [[], [BULK], [BULK, RATE_LIMITED]])
def test_a_recorded_decision_loads_and_is_written_with_the_same_content(
    block_reasons: list[str],
) -> None:
    payload = recorded_decision(block_reasons)

    loaded = Decision.model_validate_json(json.dumps(payload))

    assert loaded.replies_blocked is bool(block_reasons)
    assert loaded.model_dump(mode="json") == payload
    assert json.loads(loaded.model_dump_json()) == payload


def test_replies_are_blocked_exactly_while_there_is_a_reason() -> None:
    free = Decision.model_validate(recorded_decision([]))

    blocked = free.model_copy(update={"block_reasons": [BULK]})

    assert not free.replies_blocked
    assert blocked.replies_blocked
    assert not blocked.model_copy(update={"block_reasons": []}).replies_blocked


def test_a_payload_that_contradicts_itself_follows_its_reasons() -> None:
    contradiction = recorded_decision([BULK]) | {"replies_blocked": False}

    assert Decision.model_validate(contradiction).replies_blocked
