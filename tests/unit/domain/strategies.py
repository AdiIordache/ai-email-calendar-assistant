"""Hypothesis strategies covering every combination of labels, flags, reasons and config."""

from __future__ import annotations

from hypothesis import strategies as st

from assistant.config import PolicyConfig, SendMode
from assistant.domain.guardrails import (
    AUTO_SUBMITTED,
    BULK,
    DMARC_FAIL,
    FROM_SELF,
    NOREPLY,
    RATE_LIMITED,
    REPLY_TO_MISMATCH,
    SPAM,
    SUSPICIOUS_LINK,
)
from assistant.domain.models import (
    AuthResult,
    Classification,
    Confidence,
    Decision,
    Language,
    PrimaryLabel,
    ReplyKind,
    Signals,
)

from .builders import meeting

ALL_BLOCK_REASONS = [
    SUSPICIOUS_LINK,
    DMARC_FAIL,
    REPLY_TO_MISMATCH,
    BULK,
    AUTO_SUBMITTED,
    NOREPLY,
    FROM_SELF,
    SPAM,
    RATE_LIMITED,
]

meetings = st.one_of(st.none(), st.just(meeting()))


def classifications() -> st.SearchStrategy[Classification]:
    return st.builds(
        Classification,
        primary_label=st.sampled_from(PrimaryLabel),
        urgent=st.booleans(),
        is_financial_document=st.booleans(),
        language=st.sampled_from(Language),
        reply_kind=st.sampled_from(ReplyKind),
        confidence=st.sampled_from(Confidence),
        summary=st.just("A one-sentence summary."),
        reason=st.just("A short reason."),
        meeting=meetings,
    )


def signal_sets() -> st.SearchStrategy[Signals]:
    return st.builds(
        Signals,
        sender_domain=st.just("example.com"),
        sender_is_internal=st.booleans(),
        sender_is_noreply=st.booleans(),
        is_from_self=st.booleans(),
        is_bulk=st.booleans(),
        is_auto_submitted=st.booleans(),
        spf=st.sampled_from(AuthResult),
        dkim=st.sampled_from(AuthResult),
        dmarc=st.sampled_from(AuthResult),
        suspicious_links=st.lists(st.just("ip_host:http://192.0.2.1/login"), max_size=2),
        reply_to_mismatch=st.booleans(),
    )


def decisions() -> st.SearchStrategy[Decision]:
    """Decisions with every flag drawn independently, including inconsistent ones."""
    return st.builds(
        Decision,
        primary_label=st.sampled_from(PrimaryLabel),
        urgent=st.booleans(),
        is_financial_document=st.booleans(),
        language=st.sampled_from(Language),
        reply_kind=st.sampled_from(ReplyKind),
        needs_review=st.booleans(),
        replies_blocked=st.booleans(),
        block_reasons=st.lists(st.sampled_from(ALL_BLOCK_REASONS), unique=True),
        meeting=meetings,
    )


def policy_configs() -> st.SearchStrategy[PolicyConfig]:
    return st.builds(
        PolicyConfig,
        sales_decline_mode=st.sampled_from(SendMode),
        auto_reply_mode=st.sampled_from(SendMode),
        require_approval_for_all_sends=st.booleans(),
        label_prefix=st.sampled_from(["", "AI/"]),
    )
