"""Makes text from emails, models and errors fit to be shown outside the assistant."""

from __future__ import annotations

from collections.abc import Callable

from assistant.config import Settings
from assistant.llm.untrusted import clean_text, prompt_line
from assistant.logging_setup import JsonFormatter, secret_values

TEXT_CHARS = 300
_ADDRESS_CHARS = 320

type Clean = Callable[[str], str]


def cleaner(settings: Settings) -> Clean:
    """Makes free text one capped line without hidden characters. Secrets and tokens are hidden as
    in the log lines, which also hides the part of an address before the "@"."""
    redact = JsonFormatter(secret_values(settings)).redact
    # Hidden characters go first, or they could break up a token; the cut comes last, or it could.
    return lambda text: prompt_line(redact(clean_text(text)), limit=TEXT_CHARS)


def clean_address(address: str, clean: Clean) -> str:
    """The address, readable: each side of the "@" by itself, as ``clean`` hides the name before
    one. A token or a secret on either side is still hidden."""
    name, at, domain = address.rpartition("@")
    return prompt_line(clean(name) + at + clean(domain), limit=_ADDRESS_CHARS)
