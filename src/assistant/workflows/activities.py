"""The activities of the email workflow: every read, model call and side effect of a run.

Each activity is one step Temporal may run more than once. Reads and model calls can
simply run again; a side effect is guarded by the ledger (docs/workflow.md). What to do and
what to write is decided in ``assistant.pipeline``.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field
from temporalio import activity
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

from assistant import pipeline
from assistant.config import LLMProvider, Settings
from assistant.domain.models import (
    Classification,
    Decision,
    DraftPurpose,
    Email,
    Signals,
    SlotProposal,
)
from assistant.google.transport import DEFAULT_TIMEOUT_SECONDS as GOOGLE_CALL_TIMEOUT_SECONDS
from assistant.mail.signals import compute_signals
from assistant.pipeline import Classified, Decided, Drafted
from assistant.ports import (
    ContentRefusedError,
    EndpointUnavailableError,
    NotFoundError,
    PermanentError,
    TransientError,
)
from assistant.resilience import CircuitOpenError, activity_retry_budget, activity_retry_policy

if TYPE_CHECKING:
    from assistant.workflows.deps import Deps

logger = logging.getLogger(__name__)

_TIMEOUT_MARGIN_SECONDS = 30
# The development bridge waits this long for a hand-written answer (llm.bridge) and
# heartbeats at every poll; a missing heartbeat means the worker is gone.
_BRIDGE_WAIT_SECONDS = 1800
_BRIDGE_HEARTBEAT = timedelta(minutes=2)
_ERROR_CHARS = 500


# --------------------------------------------------------------------------- payloads


class RunOptions(BaseModel):
    """The timing of one run, read from the settings once and then kept in its history: a
    configuration change applies to new runs and never disturbs a waiting one.

    The defaults are only used by a run that could not load its options.
    """

    retry: RetryPolicy = Field(
        default_factory=lambda: RetryPolicy(
            maximum_interval=timedelta(minutes=5), non_retryable_error_types=["PermanentError"]
        )
    )
    budget: timedelta = timedelta(hours=1)
    io_timeout: timedelta = timedelta(seconds=150)
    model_timeout: timedelta = timedelta(seconds=210)
    model_heartbeat: timedelta | None = None
    reminder_after: timedelta = timedelta(hours=24)
    expires_after: timedelta = timedelta(hours=72)


class Fetched(BaseModel):
    """The trimmed email and the signals computed on the full one."""

    email: Email
    signals: Signals


# --------------------------------------------------------------------------- activities


class Activities:
    """The activities, built on the ports in ``deps``. Register ``all()`` with the worker."""

    def __init__(self, deps: Deps) -> None:
        self._deps = deps
        self._settings = deps.settings

    # ----------------------------------------------------------------- read and decide

    @activity.defn
    async def load_options(self) -> RunOptions:
        """The timeouts, the retry policy and the approval deadlines of this run."""
        async with self._step("load_options"):
            return _run_options(self._settings)

    @activity.defn
    async def fetch_and_analyse(self, message_id: str) -> Fetched | None:
        """The email and its signals; None when the message was deleted meanwhile.

        Signals are computed before trimming, which can cut a link or header they need.
        """
        async with self._step("fetch_and_analyse", message_id):
            try:
                email = await self._deps.gmail.get_message(message_id)
            except NotFoundError:
                return None
            signals = compute_signals(
                email,
                internal_domains=self._settings.internal_domain_list,
                own_address=self._settings.gmail_address,
            )
            return Fetched(email=pipeline.trim_email(email), signals=signals)

    @activity.defn
    async def classify(self, message_id: str, signals: Signals) -> Classified | None:
        """Model call 1, on the full email (history only holds the trimmed copy); None when
        the message was deleted meanwhile."""
        async with self._step("classify", message_id):
            try:
                email = await self._deps.gmail.get_message(message_id)
            except NotFoundError:
                return None
            return await pipeline.classify(
                email, signals, llm=self._deps.llm, settings=self._settings
            )

    @activity.defn
    async def decide(
        self, email: Email, signals: Signals, classification: Classification
    ) -> Decided:
        """Guardrails, policy and, for a meeting, the slot search in the calendar."""
        async with self._step("decide", email.message_id):
            now = self._deps.clock()
            last = await self._deps.store.last_auto_reply_at(email.from_address)
            window = timedelta(days=self._settings.auto_reply_window_days)
            return await pipeline.decide(
                email,
                signals,
                classification,
                recently_auto_replied=last is not None and now - last < window,
                calendar=self._deps.calendar,
                now=now,
                settings=self._settings,
            )

    @activity.defn
    async def draft(
        self,
        email: Email,
        decision: Decision,
        purpose: DraftPurpose,
        proposal: SlotProposal | None,
    ) -> Drafted:
        """Model call 2: the reply the manager will be asked to approve."""
        async with self._step("draft", email.message_id):
            drafted = await pipeline.draft(
                email, decision, purpose, proposal, llm=self._deps.llm, settings=self._settings
            )
            mail = pipeline.drafted_reply(email, drafted.draft, settings=self._settings)
            if not mail.body_text.strip():
                raise PermanentError("the model wrote an empty reply")
            return drafted

    # ----------------------------------------------------------------- one step

    @asynccontextmanager
    async def _step(
        self, event: str, message_id: str | None = None, **fields: Any
    ) -> AsyncIterator[None]:
        """Log one line for the attempt and turn every error into an ``ApplicationError``.

        The original error stays out of history (``from None``): its cause or traceback may
        quote text that does not belong there.
        """
        started = time.monotonic()
        outcome = "cancelled"
        try:
            yield
            outcome = "ok"
        except Exception as error:
            failure = self._failure(error)
            outcome = failure.type or "error"
            fields["error"] = failure.message
            raise failure from None
        finally:
            line = {
                "event": event,
                "message_id": message_id,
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
        if isinstance(error, CircuitOpenError):
            # Says why the circuit is open, if this step saw it: heartbeat details survive
            # from one attempt to the next.
            earlier = next((d for d in activity.info().heartbeat_details if d), None)
            if earlier is not None:
                activity.heartbeat(earlier)
                message = f"{message}; last failure: {earlier}"
        elif not non_retryable:
            activity.heartbeat(message[:_ERROR_CHARS])
        wait = error.retry_after_seconds if isinstance(error, TransientError) else None
        return ApplicationError(
            message[:_ERROR_CHARS],
            type=type_,
            non_retryable=non_retryable,
            next_retry_delay=None if wait is None else self._retry_delay(wait),
        )

    def _retry_delay(self, wait_seconds: float) -> timedelta:
        """The stated wait plus jitter, at most the policy's maximum interval. The server
        would cut it there too; doing it here keeps that independent of its version."""
        seconds = max(wait_seconds, 0.0) + self._deps.jitter()
        return timedelta(seconds=min(seconds, self._settings.retry_max_interval_seconds))


# --------------------------------------------------------------------------- helpers


def _error_type(error: Exception) -> tuple[str, bool]:
    """(type, non-retryable) of the ``ApplicationError`` for ``error``."""
    match error:
        case ContentRefusedError():
            return "ContentRefused", True
        case PermanentError():
            return "PermanentError", True
        case CircuitOpenError():
            return "CircuitOpen", False
        case EndpointUnavailableError():
            return "EndpointUnavailable", False
        case _:
            return "Transient", False


def _run_options(settings: Settings) -> RunOptions:
    bridge = settings.llm_provider is LLMProvider.BRIDGE
    # One attempt may ask the primary endpoint and then the fallback.
    model_seconds = _BRIDGE_WAIT_SECONDS if bridge else 2 * settings.llm_timeout_seconds
    return RunOptions(
        retry=activity_retry_policy(settings),
        budget=activity_retry_budget(settings),
        # Look for an earlier send, then send: two Google calls, each with its own timeout.
        io_timeout=timedelta(seconds=2 * GOOGLE_CALL_TIMEOUT_SECONDS + _TIMEOUT_MARGIN_SECONDS),
        model_timeout=timedelta(
            seconds=GOOGLE_CALL_TIMEOUT_SECONDS + model_seconds + _TIMEOUT_MARGIN_SECONDS
        ),
        model_heartbeat=_BRIDGE_HEARTBEAT if bridge else None,
        reminder_after=timedelta(hours=settings.approval_reminder_hours),
        expires_after=timedelta(hours=settings.approval_expiry_hours),
    )
