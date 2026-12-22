"""Guardrails: code-enforced corrections and reply blocks applied to the model's output.

The model only proposes a classification. Everything that decides whether the system may
answer the sender is derived here from deterministic signals, so a manipulated email can
change at most its own label, never what the system is allowed to do.
"""

from __future__ import annotations

from assistant.domain.models import (
    AuthResult,
    Classification,
    Confidence,
    Decision,
    PrimaryLabel,
    ReplyKind,
    Signals,
)

# Reasons a message gets no reply. The security reasons also put the phishing warning in the
# mails to the manager and defang host names there, not only links.
SUSPICIOUS_LINK = "suspicious_link"
DMARC_FAIL = "dmarc_fail"
REPLY_TO_MISMATCH = "reply_to_mismatch"
SECURITY_REASONS = frozenset({SUSPICIOUS_LINK, DMARC_FAIL, REPLY_TO_MISMATCH})

BULK = "bulk"
AUTO_SUBMITTED = "auto_submitted"
NOREPLY = "noreply"
FROM_SELF = "from_self"
SPAM = "spam"
RATE_LIMITED = "rate_limited"  # applies to automatic replies only


def apply_guardrails(
    classification: Classification, signals: Signals, *, recently_auto_replied: bool
) -> Decision:
    """Turn the model's classification into a decision the policy can act on.

    ``recently_auto_replied`` means the sender may get no automatic reply now.
    """
    label = classification.primary_label
    urgent = classification.urgent
    reply_kind = classification.reply_kind
    meeting = classification.meeting
    overrides: list[str] = []

    dmarc_failed = signals.dmarc is AuthResult.FAIL
    if dmarc_failed and signals.suspicious_links and label is not PrimaryLabel.SPAM:
        overrides.append(f"primary_label {label} -> SPAM: DMARC fail with a suspicious link")
        label = PrimaryLabel.SPAM
        meeting = None
        reply_kind = ReplyKind.NONE

    if label is PrimaryLabel.SPAM and urgent:
        overrides.append("urgent cleared: SPAM is never urgent")
        urgent = False

    causes = [
        (bool(signals.suspicious_links), SUSPICIOUS_LINK),
        (dmarc_failed, DMARC_FAIL),
        (signals.reply_to_mismatch, REPLY_TO_MISMATCH),
        (signals.is_bulk, BULK),
        (signals.is_auto_submitted, AUTO_SUBMITTED),
        (signals.sender_is_noreply, NOREPLY),
        (signals.is_from_self, FROM_SELF),
        (label is PrimaryLabel.SPAM, SPAM),
        (recently_auto_replied, RATE_LIMITED),
    ]
    block_reasons = [reason for present, reason in causes if present]

    return Decision(
        primary_label=label,
        urgent=urgent,
        is_financial_document=classification.is_financial_document,
        language=classification.language,
        reply_kind=reply_kind,
        needs_review=classification.confidence is Confidence.LOW,
        replies_blocked=bool(block_reasons),
        block_reasons=block_reasons,
        overrides=overrides,
        summary=classification.summary,
        reason=classification.reason,
        meeting=meeting,
    )
