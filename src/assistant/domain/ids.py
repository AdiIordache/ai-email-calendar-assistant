"""Identifiers for runs, ledger rows, outgoing mail and calendar events.

Everything except the approval token is derived deterministically from its inputs, so a
retried step produces the same id and the receiving system can recognise the duplicate.
The ids live on in Temporal, PostgreSQL, Gmail and Google Calendar: with another format, the
effects already carried out would no longer be recognised and could be repeated.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets

# A dot-atom domain: nothing that could end the Message-ID or start a new header.
_DOMAIN = re.compile(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*")
_TOKEN_BYTES = 24  # 192 random bits, 32 characters once encoded


def workflow_id(message_id: str) -> str:
    """The Temporal workflow id of the run for one Gmail message."""
    return f"email-{message_id}"


def ledger_key(message_id: str, action: str) -> str:
    """The unique key of one side effect in the ledger."""
    return f"{message_id}:{action}"


def auto_reply_key(thread_id: str) -> str:
    """The ledger key of the one automatic reply a Gmail thread may get."""
    return f"thread:{thread_id}:auto_reply"


def calendar_lock(calendar_id: str) -> str:
    """The name of the lock on a calendar, held across all workers from the look at it to the
    insert or the hold."""
    return f"calendar:{calendar_id}"


def outgoing_message_id(source_message_id: str, action: str, domain: str) -> str:
    """A deterministic id, in RFC 5322 Message-ID form, for the mail an action sends.

    It is the idempotency key of the send (see ``OutgoingEmail.message_id``).
    The digest is taken over a JSON list, so ("a:b", "c") and ("a", "b:c") never collide.
    """
    if not _DOMAIN.fullmatch(domain):
        raise ValueError(f"not a valid Message-ID domain: {domain!r}")
    encoded = json.dumps([source_message_id, action]).encode()
    return f"<assistant.{hashlib.sha256(encoded).hexdigest()}@{domain}>"


def calendar_event_id(key: str) -> str:
    """A deterministic Google Calendar event id: base32hex (a-v, 0-9) of a SHA-256, 52 chars."""
    # surrogatepass: a lone surrogate in the key must give an id, not an encoding error.
    digest = hashlib.sha256(key.encode("utf-8", errors="surrogatepass")).digest()
    return base64.b32hexencode(digest).decode("ascii").rstrip("=").lower()


def new_approval_token() -> str:
    """A fresh random token for one approval request; whoever answers has to know it."""
    return secrets.token_urlsafe(_TOKEN_BYTES)
