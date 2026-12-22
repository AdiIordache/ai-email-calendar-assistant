"""Mail with a phishing signal is never filed away unseen, whatever label the model gave it."""

from __future__ import annotations

import pytest

from assistant.config import PolicyConfig
from assistant.domain.guardrails import BULK, DMARC_FAIL, REPLY_TO_MISMATCH, SUSPICIOUS_LINK
from assistant.domain.models import NEEDS_REVIEW_LABEL, ActionPlan, ActionType
from assistant.domain.policy import build_plan

from .builders import decision, signals

ARCHIVED_LABELS = ["SALES_OUTREACH", "MARKETING", "INFO_ONLY"]


def _plan(label: str, *reasons: str) -> ActionPlan:
    made = decision(
        primary_label=label,
        is_financial_document=label == "INFO_ONLY",
        replies_blocked=bool(reasons),
        block_reasons=list(reasons),
    )
    return build_plan(made, signals(), PolicyConfig())


@pytest.mark.parametrize("label", ARCHIVED_LABELS)
@pytest.mark.parametrize("reason", [SUSPICIOUS_LINK, DMARC_FAIL])
def test_a_phishing_signal_keeps_the_mail_in_the_inbox_for_review(label: str, reason: str) -> None:
    plan = _plan(label, reason)

    types = [action.type for action in plan.actions]
    assert ActionType.ARCHIVE not in types
    assert ActionType.SEND_TEMPLATE_REPLY not in types
    labels = next(a for a in plan.actions if a.type is ActionType.APPLY_LABELS).add_labels
    assert any(name.endswith(NEEDS_REVIEW_LABEL) for name in labels)


@pytest.mark.parametrize("label", ["SALES_OUTREACH", "MARKETING"])
@pytest.mark.parametrize("reason", [BULK, REPLY_TO_MISMATCH])
def test_ordinary_bulk_mail_is_still_archived(label: str, reason: str) -> None:
    # Newsletters routinely answer to another domain; that alone only blocks replies.
    plan = _plan(label, reason)

    assert ActionType.ARCHIVE in [action.type for action in plan.actions]
