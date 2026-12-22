"""Why a reply or a booking was held back, as the audit entry and the dashboard show it.

Fixed phrases only, never text from the email or a provider.
"""

from __future__ import annotations

from assistant.domain.guardrails import (
    AUTO_SUBMITTED,
    BULK,
    DMARC_FAIL,
    FROM_SELF,
    NOREPLY,
    REPLY_TO_MISMATCH,
    SUSPICIOUS_LINK,
)

AUTO_REPLY_LIMIT_REACHED = "automatic reply limit reached"
ONE_AUTO_REPLY_PER_THREAD = "one automatic reply per thread"
NOTICE_LIMIT_REACHED = "urgent notice limit reached"
NO_NOTICE_FOR_AUTOMATIC_MAIL = "no urgent notice for automatic mail"
SENDER_ADDRESS_TOO_LONG = "the sender's address is too long"
APPROVED_TIME_TAKEN = "the approved time is no longer free"
OFFERED_TIME_TAKEN = "an offered time is no longer free"
FILED_BY_GMAIL = "Gmail had already filed it as spam"
REQUEST_WITHDRAWN = "the approval request was withdrawn"
UNCERTAIN = "the classification is uncertain"
# For each reason of the guardrails that has one phrase. RATE_LIMITED has several: the caller of
# ``decisions.decide`` says which.
BLOCK_PHRASES = {
    SUSPICIOUS_LINK: "suspicious link",
    DMARC_FAIL: "sender not authenticated (DMARC)",
    REPLY_TO_MISMATCH: "answers would go to another domain (Reply-To)",
    BULK: "bulk mail",
    AUTO_SUBMITTED: "automatic mail",
    NOREPLY: "no-reply sender",
    FROM_SELF: "sent by the assistant's own address",
}
