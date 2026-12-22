"""Makes text from an email fit to be shown outside the audit trail: one capped line without
hidden characters, secrets or approval tokens."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from assistant.config import Settings
from assistant.llm.untrusted import clean_text, prompt_line
from assistant.logging_setup import JsonFormatter, secret_values

TEXT_CHARS = 300
_ADDRESS_CHARS = 320

type Clean = Callable[[str], str]


def cleaner(settings: Settings) -> Clean:
    """Makes free text fit to be shown. Secrets and tokens are hidden as in the log lines, which
    also hides the part of an address before the "@"."""
    return _cleaner(secret_values(settings))


def _cleaner(secrets: Iterable[str]) -> Clean:
    redact = JsonFormatter(secrets).redact
    # Hidden characters go first, or they could break up a token; the cut comes last, or it could.
    return lambda text: prompt_line(redact(clean_text(text)), limit=TEXT_CHARS)


# For code that may not read the settings: hides what looks like a token or a secret.
clean_without_settings = _cleaner(())


def shown_address(address: str, clean: Clean) -> str:
    """The address, readable: each side of the "@" by itself, as ``clean`` hides the name before
    one. A token or a secret on either side is still hidden."""
    name, at, domain = address.rpartition("@")
    return prompt_line(clean(name) + at + clean(domain), limit=_ADDRESS_CHARS)
