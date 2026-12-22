"""The workflow of a poll: list the new messages, route each of them, report.

A Temporal Schedule starts it every few seconds and never two at once (``worker.schedule``). The
cursor moves only after every message of the listing was routed or its failure was recorded, so
a crash repeats work and never loses mail. Orchestration only, like ``email_workflow``: the steps
are the activities in ``workflows.poller``.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any

from temporalio import workflow
from temporalio.exceptions import ActivityError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from assistant.ports import GOOGLE_CALL_TIMEOUT_SECONDS
    from assistant.workflows.activities import Activities, RunOptions
    from assistant.workflows.contracts import POLL_WORKFLOW
    from assistant.workflows.poller import PollerActivities, PollOutcome, PollSummary, Routed
    from assistant.workflows.steps import (
        CIRCUIT_OPEN,
        ENDPOINT_UNAVAILABLE,
        TRANSIENT,
        application_error,
        failure_reason,
    )

ROUTE_BUDGET = timedelta(minutes=2)  # of one message in one run: the others are waiting


@workflow.defn(name=POLL_WORKFLOW)
class PollInboxWorkflow:
    """One poll of the inbox. It always completes and reports, except when cancelled."""

    def __init__(self) -> None:
        self._options = RunOptions()
        self._summary = PollSummary()
        self._kinds: Counter[str] = Counter()
        self._reasons: Counter[str] = Counter()

    @workflow.run
    async def run(self) -> PollSummary:
        started = workflow.now()
        summary = self._summary
        try:
            await self._poll()
        except ActivityError as error:
            if is_cancelled_exception(error):
                raise
            circuit = _error_type(error) == CIRCUIT_OPEN
            summary.outcome = PollOutcome.SKIPPED_OPEN_CIRCUIT if circuit else PollOutcome.FAILED
            summary.error = failure_reason(error)
        summary = summary.model_copy(
            update={
                **self._kinds,
                "ignored_reasons": dict(self._reasons),
                "duration_ms": round((workflow.now() - started) / timedelta(milliseconds=1)),
            }
        )
        await self._run(PollerActivities.report_poll, summary)
        return summary

    async def _poll(self) -> None:
        """List, route each message in order, then move the cursor if nothing is left behind."""
        self._options = await self._run(Activities.load_options)
        listed = await self._google(PollerActivities.list_new)
        self._summary.listed, self._summary.more = len(listed.message_ids), listed.more
        for message_id in listed.message_ids:
            routed = await self._route(message_id)
            if routed is None:
                continue
            self._kinds[routed.kind.value] += 1
            if routed.reason is not None:
                self._reasons[routed.reason] += 1
        if not self._summary.more:
            await self._run(PollerActivities.save_cursor, listed.cursor)

    async def _route(self, message_id: str) -> Routed | None:
        """How the message was routed, or None when it failed for good (recorded) or for now:
        then the cursor stays, so the next run tries it again. A failure that says nothing
        about the message ends the run."""
        try:
            return await self._google(
                PollerActivities.route_message,
                message_id,
                budget=min(self._options.budget, ROUTE_BUDGET),
            )
        except ActivityError as error:
            if is_cancelled_exception(error):
                raise
            # None: the attempts ran into their time limit and none reported an error.
            kind = _error_type(error)
            may_pass = kind in (CIRCUIT_OPEN, ENDPOINT_UNAVAILABLE, TRANSIENT, None)
            if may_pass and not await self._run(PollerActivities.give_up_on, message_id):
                if kind != TRANSIENT:
                    raise
                self._summary.more = True
                return None
            await self._run(PollerActivities.record_failure, message_id, failure_reason(error))
            self._summary.failed += 1
            return None

    async def _google[T](
        self,
        method: Callable[..., Awaitable[T]],
        *args: Any,
        budget: timedelta | None = None,
    ) -> T:
        """A step that calls Gmail. An open circuit is not retried here: the next scheduled
        run is the retry."""
        retry = self._options.retry
        types = [*(retry.non_retryable_error_types or []), CIRCUIT_OPEN]
        retry = replace(retry, non_retryable_error_types=types)
        return await self._run(method, *args, retry=retry, budget=budget)

    async def _run[T](
        self,
        method: Callable[..., Awaitable[T]],
        *args: Any,
        retry: Any = None,
        budget: timedelta | None = None,
    ) -> T:
        options = self._options
        return await workflow.execute_activity_method(
            method,
            args=args,
            # One more Google call than an email step: read the message, look for an earlier
            # notice, send the notice.
            start_to_close_timeout=options.io_timeout
            + timedelta(seconds=GOOGLE_CALL_TIMEOUT_SECONDS),
            schedule_to_close_timeout=budget or options.budget,
            retry_policy=retry or options.retry,
        )


def _error_type(error: ActivityError) -> str | None:
    failure = application_error(error)
    return None if failure is None else failure.type
