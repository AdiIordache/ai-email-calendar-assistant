"""The bounded copy of an email that travels through workflow history, below Temporal's limit."""

from __future__ import annotations

from assistant.domain.models import Email, Link
from assistant.mail.signals import compute_signals
from assistant.ports import KEY_HEADER

# The only headers any step reads. mail.signals needs Gmail's authentication results, the
# bulk-mail and the auto-reply headers; workflows.routing needs the idempotency key.
KEPT_HEADERS = frozenset(
    {
        "authentication-results",
        "auto-submitted",
        "list-id",
        "list-unsubscribe",
        "precedence",
        "x-auto-response-suppress",
        "x-autoreply",
        "x-autorespond",
        KEY_HEADER.lower(),
    }
)

BODY_CUT_MARKER = "\n[the rest of this message was cut by the assistant]"
# Bounds for the trimmed copy; together they keep it far below Temporal's payload limit.
_HEADER_CHARS = 2000  # per kept header, all its instances together
# The receiving server's own Authentication-Results grows with the number of signatures the
# sender adds, and the DMARC result comes last, so it gets more room than any other header.
_AUTH_RESULTS_CHARS = 32000
_SUBJECT_CHARS = 1000
_NAME_CHARS = 200  # display name, each attachment name
_URL_CHARS = 1000
_LINK_TEXT_CHARS = 200
_MAX_LATE_SUSPICIOUS_LINKS = 10  # flagged links kept beyond max_links
_MAX_ATTACHMENTS = 20
_MAX_RECIPIENTS = 20  # each of To and Cc
_ADDRESS_CHARS = 254  # the longest address SMTP can deliver to (RFC 5321)
_MAX_REFERENCES = 10
_MESSAGE_ID_CHARS = 250


def trim_email(email: Email, *, body_chars: int = 20000, max_links: int = 50) -> Email:
    """The bounded copy of ``email`` that travels through workflow history.

    The body is cut to ``body_chars`` (marker included), lists and sender-written fields
    are capped (links the signals flag outlive the link cap, within a bound), and only
    ``KEPT_HEADERS`` stay. The sender and Reply-To are never altered: replies and the
    reply-to check depend on their exact value. Trimming a trimmed copy changes nothing.
    """
    if body_chars <= len(BODY_CUT_MARKER) or max_links < 0:
        raise ValueError("the body budget must exceed the marker and max_links be >= 0")
    body = email.body_text
    if len(body) > body_chars:
        body = body[: body_chars - len(BODY_CUT_MARKER)] + BODY_CUT_MARKER
    message_id = email.rfc822_message_id
    return email.model_copy(
        update={
            "rfc822_message_id": message_id
            if message_id is None or len(message_id) <= _MESSAGE_ID_CHARS
            else None,
            "references": _trimmed_references(email.references),
            "from_name": None if email.from_name is None else email.from_name[:_NAME_CHARS],
            "to": _trimmed_addresses(email.to),
            "cc": _trimmed_addresses(email.cc),
            "subject": email.subject[:_SUBJECT_CHARS],
            "body_text": body,
            "links": _trimmed_links(email, max_links),
            "attachment_names": [
                name[:_NAME_CHARS] for name in email.attachment_names[:_MAX_ATTACHMENTS]
            ],
            "headers": {
                name: _trimmed_header(name, value)
                for name, value in email.headers.items()
                if name in KEPT_HEADERS
            },
        },
        deep=True,
    )


def _trimmed_links(email: Email, max_links: int) -> list[Link]:
    """The first ``max_links`` links, then the later ones the signals flag (up to a bound),
    in their order: harmless links in front must not push a phishing link out of sight."""
    late = email.links[max_links:]
    flagged: set[str] = set()
    if late:
        signals = compute_signals(
            email.model_copy(update={"links": late}), internal_domains=[], own_address=""
        )
        # A finding is "<reason>:<url>"; reasons hold no colon.
        flagged = {finding.partition(":")[2] for finding in signals.suspicious_links}
    kept = (
        email.links[:max_links]
        + [link for link in late if link.url in flagged][:_MAX_LATE_SUSPICIOUS_LINKS]
    )
    return [Link(url=link.url[:_URL_CHARS], text=link.text[:_LINK_TEXT_CHARS]) for link in kept]


def _trimmed_references(references: list[str]) -> list[str]:
    """The thread's first message and the latest ones, as RFC 5322 suggests when trimming."""
    usable = [ref for ref in references if len(ref) <= _MESSAGE_ID_CHARS]
    if len(usable) <= _MAX_REFERENCES:
        return usable
    return [usable[0], *usable[-(_MAX_REFERENCES - 1) :]]


def _trimmed_addresses(addresses: list[str]) -> list[str]:
    """Recipients other than us are only shown: an address too long to exist is dropped."""
    return [address for address in addresses if len(address) <= _ADDRESS_CHARS][:_MAX_RECIPIENTS]


def _trimmed_header(name: str, value: str) -> str:
    """Whole header instances (one per line, in order) while they fit the budget.

    The receiving server's own instance comes first, so it is kept (whole up to a larger
    bound for Authentication-Results); only instances below it, which the sender could have
    written anyway, are dropped.
    """
    first, *others = value.split("\n")
    cap = _AUTH_RESULTS_CHARS if name == "authentication-results" else _HEADER_CHARS
    kept = [first[:cap]]
    size = len(kept[0])
    for line in others:
        size += len(line) + 1
        if size > _HEADER_CHARS:
            break
        kept.append(line)
    return "\n".join(kept)
