"""A second model that answers when the first one cannot."""

from __future__ import annotations

import logging
from collections.abc import Callable
from enum import StrEnum

from assistant.domain.models import LLMRequest, LLMResponse
from assistant.ports import ContentRefusedError, LLMClient, PermanentError
from assistant.resilience.circuit import DEPENDENCY_FAILURES, CircuitOpenError, failure_kind
from assistant.resilience.rules import FailureKind

# Part of every log line, which alerts may match: fixed, whatever this module is called.
logger = logging.getLogger("assistant.resilience")

_FAILOVER_ERRORS: tuple[type[Exception], ...] = (ContentRefusedError, *DEPENDENCY_FAILURES)


class FailoverReason(StrEnum):
    """Why the primary model could not serve a request."""

    TRANSIENT = "transient"
    CIRCUIT_OPEN = "circuit_open"
    ENDPOINT_ERROR = "endpoint_error"
    RATE_LIMITED = "rate_limited"
    CONTENT_REFUSED = "content_refused"


class FailoverLLM(LLMClient):
    """Asks ``primary``, and ``fallback`` when the primary cannot serve the request.

    That is any dependency failure (an open circuit included) and refused content; another
    ``PermanentError`` means the request itself is wrong, so nobody else is asked. When
    both fail, the primary's error is raised with the fallback's as its cause: the primary
    may recover, so neither a request only the fallback rejects nor the fallback's open
    circuit may end or delay the retries. With both circuits open neither was asked, and the
    wait is the shorter one: either may be tried again then. After refused content only the
    fallback can help, so then it is the other way round. ``on_failover`` receives a
    ``FailoverReason`` for each request passed on, and cannot break the call.
    """

    def __init__(
        self,
        primary: LLMClient,
        fallback: LLMClient,
        *,
        on_failover: Callable[[str], None] | None = None,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._on_failover = on_failover

    async def complete(self, request: LLMRequest) -> LLMResponse:
        first: Exception
        try:
            return await self._primary.complete(request)
        except _FAILOVER_ERRORS as exc:
            first = exc
        self._report(_failover_reason(first))
        try:
            return await self._fallback.complete(request)
        except Exception as second:
            expected = isinstance(second, (PermanentError, *DEPENDENCY_FAILURES))
            if expected and not isinstance(first, ContentRefusedError):
                if isinstance(first, CircuitOpenError) and isinstance(second, CircuitOpenError):
                    wait = min(first.retry_after_seconds, second.retry_after_seconds)
                    first = CircuitOpenError(first.name, wait, reason=first.reason)
                raise first from second
            raise second from first

    def _report(self, reason: FailoverReason) -> None:
        if self._on_failover is None:
            return
        try:
            self._on_failover(reason)
        except Exception:
            logger.warning("model failover: on_failover failed", exc_info=True)


def _failover_reason(error: Exception) -> FailoverReason:
    if isinstance(error, ContentRefusedError):
        return FailoverReason.CONTENT_REFUSED
    if isinstance(error, CircuitOpenError):
        return FailoverReason.CIRCUIT_OPEN
    match failure_kind(error)[0]:
        case FailureKind.ENDPOINT_ERROR:
            return FailoverReason.ENDPOINT_ERROR
        case FailureKind.SERVER_WAIT:
            return FailoverReason.RATE_LIMITED
        case FailureKind.TRANSIENT:
            return FailoverReason.TRANSIENT
