"""Map a provider's error response to the port's error classes, the same way for every adapter.

- the endpoint needs a person (rejected key, billing, permission, unknown model or
  deployment, exhausted quota or spend limit): ``EndpointUnavailableError``, whose message
  names the provider and the kind of problem only;
- the provider refused the content: ``ContentRefusedError``;
- 408, 409, 429 and 5xx: ``TransientError`` with the wait the server asked for, if any;
- every other status: ``PermanentError`` with the provider's text on one short line.
"""

from __future__ import annotations

from collections.abc import Mapping

from assistant.http_errors import retry_after_seconds
from assistant.ports import (
    ContentRefusedError,
    EndpointUnavailableError,
    PermanentError,
    TransientError,
)

KEY_REJECTED = "API key rejected"
BILLING = "billing problem on the account"
PERMISSION = "access denied for this key"
NOT_FOUND = "model or deployment not found"
QUOTA = "quota or spend limit exhausted"

_NEEDS_A_PERSON = {401: KEY_REJECTED, 402: BILLING, 403: PERMISSION, 404: NOT_FOUND}

_MAX_PROVIDER_TEXT = 300


def status_error(
    provider: str,
    status: int,
    message: str,
    headers: Mapping[str, str],
    *,
    problem: str | None = None,
    refused: bool = False,
) -> PermanentError | TransientError:
    """The error for an HTTP error response; ``problem`` and ``refused`` are what the adapter
    read from the provider's own error codes."""
    if refused:
        return ContentRefusedError(f"{provider}: HTTP {status}: the content filter refused it")
    problem = problem or _NEEDS_A_PERSON.get(status)
    wait = retry_after_seconds(headers)
    if problem:
        return EndpointUnavailableError(
            f"{provider}: HTTP {status}: {problem}", retry_after_seconds=wait
        )
    text = f"{provider}: HTTP {status}: {provider_text(message)}"
    if _is_transient_status(status):
        return TransientError(text, retry_after_seconds=wait)
    return PermanentError(text)


def provider_text(text: object) -> str:
    """Provider error text fit for an exception message: one line, at most 300 characters.

    The text ends up in logs and the audit entry, and a proxy can answer with a whole page.
    """
    flat = " ".join(str(text).split())
    return flat if len(flat) <= _MAX_PROVIDER_TEXT else flat[: _MAX_PROVIDER_TEXT - 1] + "…"


def _is_transient_status(status: int) -> bool:
    """HTTP statuses worth retrying: the set both SDKs retry by themselves (408, 409, 429, 5xx)."""
    return status in (408, 409, 429) or status >= 500
