"""One attempt at an activity: a log line about it, and its error as Temporal should treat it."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from temporalio import activity
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.service import RPCError

from assistant.config import Settings
from assistant.ports import (
    ContentRefusedError,
    EndpointUnavailableError,
    PermanentError,
    TransientError,
)
from assistant.resilience.circuit import CircuitOpenError
from assistant.resilience.retries import retry_schedule

# Part of every log line, which alerts may match: fixed, whatever this module is called.
logger = logging.getLogger("assistant.workflows.activities")

ERROR_CHARS = 500  # of one error message, in history and in the log line

# The types of the errors a workflow tells apart (docs/workflow.md, "Errors and retries").
MESSAGE_DELETED = "MessageDeleted"  # there is nothing left to label
CIRCUIT_OPEN = "CircuitOpen"  # a circuit breaker refused the call
ENDPOINT_UNAVAILABLE = "EndpointUnavailable"  # e.g. a rejected sign-in
TRANSIENT = "Transient"  # a passing failure


class MessageDeletedError(PermanentError):
    """The message this run handles was deleted meanwhile."""


class Steps:
    """Wraps the body of every activity: ``async with steps.attempt("classify", message_id):``.

    ``bug_attempts``: from this attempt on an unexpected exception, which is a bug, is final.
    Without it such an exception is retried like any passing failure.
    """

    def __init__(
        self, settings: Settings, jitter: Callable[[], float], *, bug_attempts: int | None = None
    ) -> None:
        self._max_interval = settings.retry_max_interval_seconds
        self._backoff = retry_schedule(settings)
        self._jitter = jitter
        self._bug_attempts = bug_attempts

    @asynccontextmanager
    async def attempt(
        self, event: str, message_id: str | None = None, **fields: Any
    ) -> AsyncIterator[dict[str, Any]]:
        """Log one line for the attempt and turn every error into an ``ApplicationError``.
        Yields the fields of the line, for facts only known later.

        The original error stays out of history (``from None``): its cause or traceback may
        quote text that does not belong there.
        """
        started = time.monotonic()
        outcome = "cancelled"
        fields["message_id"] = message_id
        try:
            yield fields
            outcome = "ok"
        except Exception as error:
            failure = self._failure(error)
            outcome = failure.type or "error"
            fields["error"] = failure.message
            raise failure from None
        finally:
            line = {
                "event": event,
                **fields,
                "attempt": activity.info().attempt,
                "duration_ms": round((time.monotonic() - started) * 1000),
                "outcome": outcome,
            }
            logger.info(json.dumps(line))

    def _failure(self, error: Exception) -> ApplicationError:
        """The error as Temporal should treat it (docs/workflow.md, "Errors and retries")."""
        type_, non_retryable = _error_type(error)
        known = isinstance(error, TransientError | PermanentError)
        # An unexpected exception may quote anything, so only its type is reported.
        message = str(error) if known else f"unexpected {type(error).__name__}"
        attempt = activity.info().attempt
        if isinstance(error, CircuitOpenError):
            # An open circuit hides the failure that opened it. If an earlier attempt of this
            # step saw that failure, it left it in the heartbeat details, the only state that
            # one attempt can hand to the next; hand it on again.
            earlier = next((d for d in activity.info().heartbeat_details if d), None)
            if earlier is not None:
                activity.heartbeat(earlier)
                message = f"{message}; last failure: {earlier}"
        elif not non_retryable:
            activity.heartbeat(message[:ERROR_CHARS])
        if not known and self._bug_attempts is not None and attempt >= self._bug_attempts:
            type_, non_retryable = "Unexpected", True
        wait = error.retry_after_seconds if isinstance(error, TransientError) else None
        return ApplicationError(
            message[:ERROR_CHARS],
            type=type_,
            non_retryable=non_retryable,
            next_retry_delay=None if wait is None else self._retry_delay(wait, attempt),
        )

    def _retry_delay(self, wait_seconds: float, attempt: int) -> timedelta:
        """The stated wait plus jitter, but never less than the policy's own backoff: a server
        that keeps answering "Retry-After: 1" would otherwise use up the attempts within
        minutes. At most the policy's maximum interval. The server would cut it there too;
        doing it here keeps that independent of its version."""
        most = self._max_interval
        backoff = self._backoff[attempt - 1] if attempt <= len(self._backoff) else most
        seconds = max(max(wait_seconds, 0.0) + self._jitter(), backoff)
        return timedelta(seconds=min(seconds, most))


def _error_type(error: Exception) -> tuple[str, bool]:
    """(type, non-retryable) of the ``ApplicationError`` for ``error``."""
    match error:
        case MessageDeletedError():
            return MESSAGE_DELETED, True
        case ContentRefusedError():
            return "ContentRefused", True
        case PermanentError():
            return "PermanentError", True
        case CircuitOpenError():
            return CIRCUIT_OPEN, False
        case EndpointUnavailableError():
            return ENDPOINT_UNAVAILABLE, False
        case _:
            return TRANSIENT, False


def application_error(error: ActivityError) -> ApplicationError | None:
    """What the failed activity last raised, also behind a timeout; None when it never did."""
    cause: BaseException | None = error.cause
    while cause is not None and not isinstance(cause, ApplicationError):
        cause = cause.__cause__
    return cause


def failure_reason(error: ActivityError) -> str:
    """The step and the error it last ended with, for the audit entry and the log."""
    cause = application_error(error)
    detail = str(error.cause or error) if cause is None else f"{cause.type}: {cause.message}"
    return f"{error.activity_type} failed: {detail}"


def temporal_error(operation: str, error: RPCError) -> TransientError:
    """The error of a step's own call to Temporal. Only the status goes on: the message may
    quote anything."""
    return TransientError(f"Temporal {operation} failed: {error.status.name}")
