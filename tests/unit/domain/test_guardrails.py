"""Guardrails: code-enforced corrections and reply blocks on top of the model's classification."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from assistant.domain.guardrails import (
    AUTO_SUBMITTED,
    BULK,
    DMARC_FAIL,
    FROM_SELF,
    NOREPLY,
    RATE_LIMITED,
    REPLY_TO_MISMATCH,
    SECURITY_REASONS,
    SPAM,
    SUSPICIOUS_LINK,
    apply_guardrails,
)
from assistant.domain.models import (
    AuthResult,
    Classification,
    Confidence,
    Language,
    PrimaryLabel,
    ReplyKind,
    Signals,
)

from .builders import classification, meeting, signals
from .strategies import ALL_BLOCK_REASONS, classifications, signal_sets

PHISHING_LINK = "text_mismatch:https://login.example-bank.co/verify"


def test_block_reasons_are_distinct_strings() -> None:
    assert len(set(ALL_BLOCK_REASONS)) == len(ALL_BLOCK_REASONS)
    assert all(isinstance(reason, str) and reason for reason in ALL_BLOCK_REASONS)


def test_security_reasons_are_the_phishing_signals() -> None:
    assert frozenset({SUSPICIOUS_LINK, DMARC_FAIL, REPLY_TO_MISMATCH}) == SECURITY_REASONS
    assert isinstance(SECURITY_REASONS, frozenset)


def test_a_clean_classification_is_carried_over_unchanged() -> None:
    model = classification(
        primary_label="MEETING_REQUEST",
        urgent=True,
        is_financial_document=True,
        language="de",
        reply_kind="acknowledge",
        confidence="medium",
        meeting=meeting().model_dump(),
    )

    result = apply_guardrails(model, signals(), recently_auto_replied=False)

    assert result.primary_label is PrimaryLabel.MEETING_REQUEST
    assert result.urgent is True
    assert result.is_financial_document is True
    assert result.language is Language.DE
    assert result.reply_kind is ReplyKind.ACKNOWLEDGE
    assert result.summary == model.summary
    assert result.reason == model.reason
    assert result.meeting == model.meeting
    assert result.needs_review is False
    assert result.replies_blocked is False
    assert result.block_reasons == []
    assert result.overrides == []


def test_spam_clears_urgent_and_records_it() -> None:
    model = classification(primary_label="SPAM", urgent=True)

    result = apply_guardrails(model, signals(), recently_auto_replied=False)

    assert result.primary_label is PrimaryLabel.SPAM
    assert result.urgent is False
    assert result.overrides == ["urgent cleared: SPAM is never urgent"]


def test_spam_from_the_model_is_not_recorded_as_an_override() -> None:
    result = apply_guardrails(
        classification(primary_label="SPAM"), signals(), recently_auto_replied=False
    )

    assert result.overrides == []


def test_dmarc_fail_with_a_suspicious_link_forces_spam() -> None:
    model = classification(
        primary_label="MEETING_REQUEST",
        urgent=True,
        reply_kind="thank_you",
        meeting=meeting().model_dump(),
    )
    risky = signals(dmarc=AuthResult.FAIL, suspicious_links=[PHISHING_LINK])

    result = apply_guardrails(model, risky, recently_auto_replied=False)

    assert result.primary_label is PrimaryLabel.SPAM
    assert result.urgent is False
    assert result.meeting is None
    assert result.reply_kind is ReplyKind.NONE
    assert result.overrides == [
        "primary_label MEETING_REQUEST -> SPAM: DMARC fail with a suspicious link",
        "urgent cleared: SPAM is never urgent",
    ]


def test_dmarc_fail_alone_keeps_the_label_but_blocks_replies() -> None:
    result = apply_guardrails(
        classification(), signals(dmarc=AuthResult.FAIL), recently_auto_replied=False
    )

    assert result.primary_label is PrimaryLabel.TASK
    assert result.replies_blocked is True
    assert result.block_reasons == [DMARC_FAIL]


def test_a_suspicious_link_alone_keeps_the_label_but_blocks_replies() -> None:
    result = apply_guardrails(
        classification(), signals(suspicious_links=[PHISHING_LINK]), recently_auto_replied=False
    )

    assert result.primary_label is PrimaryLabel.TASK
    assert result.block_reasons == [SUSPICIOUS_LINK]


@pytest.mark.parametrize(
    ("signal_values", "reason"),
    [
        ({"suspicious_links": [PHISHING_LINK]}, SUSPICIOUS_LINK),
        ({"dmarc": AuthResult.FAIL}, DMARC_FAIL),
        ({"reply_to_mismatch": True}, REPLY_TO_MISMATCH),
        ({"is_bulk": True}, BULK),
        ({"is_auto_submitted": True}, AUTO_SUBMITTED),
        ({"sender_is_noreply": True}, NOREPLY),
        ({"is_from_self": True}, FROM_SELF),
    ],
)
def test_each_signal_blocks_replies_with_its_own_reason(
    signal_values: dict[str, object], reason: str
) -> None:
    result = apply_guardrails(
        classification(primary_label="MARKETING"),
        signals(**signal_values),
        recently_auto_replied=False,
    )

    assert result.replies_blocked is True
    assert result.block_reasons == [reason]


def test_a_recent_automatic_reply_blocks_replies_as_rate_limited() -> None:
    result = apply_guardrails(classification(), signals(), recently_auto_replied=True)

    assert result.replies_blocked is True
    assert result.block_reasons == [RATE_LIMITED]


def test_spam_blocks_replies() -> None:
    result = apply_guardrails(
        classification(primary_label="SPAM"), signals(), recently_auto_replied=False
    )

    assert result.block_reasons == [SPAM]


def test_forced_spam_lists_every_cause_once_in_a_fixed_order() -> None:
    risky = signals(
        dmarc=AuthResult.FAIL,
        suspicious_links=[PHISHING_LINK, "ip_host:http://192.0.2.1/"],
        reply_to_mismatch=True,
        is_bulk=True,
        is_auto_submitted=True,
        sender_is_noreply=True,
        is_from_self=True,
    )

    result = apply_guardrails(classification(), risky, recently_auto_replied=True)

    assert result.block_reasons == ALL_BLOCK_REASONS


def test_dmarc_pass_or_none_does_not_block() -> None:
    for dmarc in (AuthResult.PASS, AuthResult.NONE):
        result = apply_guardrails(
            classification(), signals(dmarc=dmarc), recently_auto_replied=False
        )
        assert result.replies_blocked is False


@pytest.mark.parametrize(
    ("confidence", "needs_review"),
    [(Confidence.LOW, True), (Confidence.MEDIUM, False), (Confidence.HIGH, False)],
)
def test_low_confidence_sets_needs_review(confidence: Confidence, needs_review: bool) -> None:
    result = apply_guardrails(
        classification(confidence=confidence), signals(), recently_auto_replied=False
    )

    assert result.needs_review is needs_review


def test_internal_sender_comes_from_signals_not_the_decision() -> None:
    model = classification(urgent=True)

    internal = apply_guardrails(
        model, signals(sender_is_internal=True), recently_auto_replied=False
    )
    external = apply_guardrails(model, signals(), recently_auto_replied=False)

    assert internal == external


def test_the_classification_is_not_modified() -> None:
    model = classification(primary_label="TASK", urgent=True, meeting=meeting().model_dump())
    before = model.model_copy(deep=True)

    apply_guardrails(
        model,
        signals(dmarc=AuthResult.FAIL, suspicious_links=[PHISHING_LINK]),
        recently_auto_replied=False,
    )

    assert model == before


@given(classifications(), signal_sets(), st.booleans())
def test_invariants_hold_for_every_input(
    model: Classification, facts: Signals, recently_auto_replied: bool
) -> None:
    result = apply_guardrails(model, facts, recently_auto_replied=recently_auto_replied)

    forced = facts.dmarc is AuthResult.FAIL and bool(facts.suspicious_links)
    assert (result.primary_label is PrimaryLabel.SPAM) == (
        forced or model.primary_label is PrimaryLabel.SPAM
    )
    assert not (result.urgent and result.primary_label is PrimaryLabel.SPAM)
    assert result.replies_blocked == bool(result.block_reasons)
    assert len(set(result.block_reasons)) == len(result.block_reasons)
    assert set(result.block_reasons) <= set(ALL_BLOCK_REASONS)
    assert (RATE_LIMITED in result.block_reasons) == recently_auto_replied
    assert (SPAM in result.block_reasons) == (result.primary_label is PrimaryLabel.SPAM)
    assert result.needs_review == (model.confidence is Confidence.LOW)
