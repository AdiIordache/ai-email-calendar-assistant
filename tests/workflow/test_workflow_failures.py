"""Outages, refusals and crashes: every run ends, and nothing happens twice."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from temporalio.testing import WorkflowEnvironment

from assistant.domain.models import (
    ActionStatus,
    ActionType,
    ApprovalStatus,
    LLMRequest,
    LLMResponse,
    Outcome,
)
from assistant.ports import (
    ContentRefusedError,
    EndpointUnavailableError,
    LLMClient,
    PermanentError,
    TransientError,
)
from assistant.resilience.circuit import CircuitBreaker
from assistant.resilience.failover import FailoverLLM
from assistant.resilience.guarded import GuardedGmail, GuardedLLM
from assistant.resilience.rules import BreakerPolicy
from assistant.store.breakers import MemoryBreakerStore
from assistant.workflows.activities import Activities
from tests.builders import RECEIVED_AT, make_classification, make_draft

from .harness import Run, new_run, statuses
from .support import SENDER, RoleLLM
from .test_workflow_approval import meeting_run

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]

SALES = make_classification(primary_label="SALES_OUTREACH")


async def _sales_run(temporal: WorkflowEnvironment, llm: LLMClient | None = None) -> Run:
    return await new_run(temporal, llm=llm or RoleLLM(SALES))


def _breaker(run: Run, name: str) -> CircuitBreaker:
    policy = BreakerPolicy.from_settings(run.world.settings, call_timeout_seconds=60)
    return CircuitBreaker(name, MemoryBreakerStore(), policy, clock=run.world.clock)


def _guard_models(run: Run, primary: LLMClient, fallback: LLMClient | None = None) -> None:
    """The model wiring of ``build_resilient_llm``, on the test's clock."""
    llm: LLMClient = GuardedLLM(primary, _breaker(run, "llm"))
    if fallback is not None:
        llm = FailoverLLM(llm, GuardedLLM(fallback, _breaker(run, "llm_fallback")))
    run.world.deps = replace(run.world.deps, llm=llm)
    run.world.activities = Activities(run.world.deps)


class Outage(LLMClient):
    """Fails until the scenario's clock reaches ``until``, then answers."""

    def __init__(self, run: Run, inner: LLMClient, until: datetime) -> None:
        self._run, self._inner, self._until = run, inner, until
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        if self._run.world.clock() < self._until:
            raise TransientError("503 from the model")
        return await self._inner.complete(request)


# --------------------------------------------------------------------------- Gmail


async def test_a_short_gmail_failure_is_retried_without_duplicates(
    temporal: WorkflowEnvironment,
) -> None:
    run = await _sales_run(temporal)
    for method in ("get_message", "modify_labels", "send", "find_sent"):
        run.world.gmail.fail_next(method, TransientError("503"), times=2)

    entry = await run.handled()

    assert entry.outcome is Outcome.COMPLETED
    assert set(statuses(entry).values()) == {ActionStatus.DONE}
    assert len(run.world.gmail.sent) == 1
    await run.assert_no_never_events(SENDER, approved=False)


async def test_a_send_whose_answer_was_lost_goes_out_once(temporal: WorkflowEnvironment) -> None:
    run = await _sales_run(temporal)
    run.world.gmail.fail_after_send(TransientError("timed out"))

    entry = await run.handled()

    assert entry.outcome is Outcome.COMPLETED
    assert len(run.world.gmail.send_keys) == 1


async def test_a_message_deleted_before_the_run_ends_cleanly(
    temporal: WorkflowEnvironment,
) -> None:
    run = await new_run(temporal, deliver=False)

    entry = await run.handled()

    assert entry.outcome is Outcome.COMPLETED
    assert "deleted" in entry.summary
    assert entry.actions == []
    assert entry.error is None


async def test_a_circuit_that_opens_during_a_send_only_delays_it(
    temporal: WorkflowEnvironment,
) -> None:
    run = await _sales_run(temporal)
    guarded = GuardedGmail(run.world.gmail, _breaker(run, "gmail"))
    run.world.deps = replace(run.world.deps, gmail=guarded)
    run.world.activities = Activities(run.world.deps)
    # The server names a wait: the circuit opens and refuses the retries until then.
    run.world.gmail.fail_next("send", TransientError("429", retry_after_seconds=600))

    entry = await run.handled()

    assert entry.outcome is Outcome.COMPLETED
    assert len(run.world.gmail.sent) == 1
    assert len(run.world.gmail.send_keys) == 2
    assert run.world.gmail.messages[_reply_id(run)].date >= RECEIVED_AT + timedelta(seconds=600)


def _reply_id(run: Run) -> str:
    return list(run.world.gmail.messages)[-1]


async def test_a_one_hour_retry_after_is_probed_at_the_maximum_interval(
    temporal: WorkflowEnvironment,
) -> None:
    run = await _sales_run(temporal)
    model = RoleLLM(SALES)
    model.fail_next("classify", TransientError("429", retry_after_seconds=3600))
    _guard_models(run, model)

    entry = await run.handled()

    # Refused by the circuit every five minutes: the provider saw one request in the hour.
    # The step's second budget outlasts the wait, and the next request is answered.
    assert len(model.requests) == 2
    attempts = [call for call in run.world.gmail.calls if call == "get_message"]
    assert 1 + 12 < len(attempts) <= 1 + 12 + 5  # the fetch, then the classify attempts
    assert entry.outcome is Outcome.COMPLETED
    assert entry.retried_steps == ["classify"]


# --------------------------------------------------------------------------- model


async def test_a_permanent_model_failure_ends_in_review(temporal: WorkflowEnvironment) -> None:
    run = await _sales_run(temporal, RoleLLM(PermanentError("the answer broke the schema")))

    entry = await run.handled()

    assert entry.outcome is Outcome.NEEDS_REVIEW
    assert entry.error == "classify failed: PermanentError: the answer broke the schema"
    assert entry.labels == ["NeedsReview"]
    assert "NeedsReview" in run.world.gmail.labels_of(run.message_id)
    assert run.world.gmail.sent == []


async def test_a_failed_draft_keeps_the_completed_actions(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal)
    llm = run.world.llm
    assert isinstance(llm, RoleLLM)
    llm.standing["draft"] = make_draft(body=" ")

    entry = await run.handled()

    assert entry.outcome is Outcome.NEEDS_REVIEW
    assert statuses(entry) == {
        ActionType.APPLY_LABELS: ActionStatus.DONE,
        ActionType.CREATE_CALENDAR_EVENT: ActionStatus.SKIPPED,
        ActionType.SEND_DRAFTED_REPLY: ActionStatus.SKIPPED,
    }
    assert entry.labels == ["MEETING_REQUEST", "NeedsReview"]
    assert run.world.gmail.sent == []


async def test_the_fallback_model_answers_and_the_audit_names_it(
    temporal: WorkflowEnvironment,
) -> None:
    run = await _sales_run(temporal)
    _guard_models(run, RoleLLM(TransientError("503")), RoleLLM(SALES, provider="second"))

    entry = await run.handled()

    assert entry.outcome is Outcome.COMPLETED
    assert [used.provider for used in entry.model_usage] == ["second"]


async def test_a_rejected_key_is_bridged_by_the_fallback(temporal: WorkflowEnvironment) -> None:
    run = await _sales_run(temporal)
    rejected = RoleLLM(EndpointUnavailableError("the API key was rejected"))
    _guard_models(run, rejected, RoleLLM(SALES, provider="second"))

    assert (await run.handled()).outcome is Outcome.COMPLETED


async def test_a_rejected_key_without_a_fallback_is_named_in_the_end(
    temporal: WorkflowEnvironment,
) -> None:
    run = await _sales_run(temporal)
    model = RoleLLM(EndpointUnavailableError("the API key was rejected"))
    _guard_models(run, model)

    entry = await run.handled()

    assert entry.outcome is Outcome.NEEDS_REVIEW
    assert "the API key was rejected" in (entry.error or "")
    assert 1 < len(model.requests) <= 9  # one per open period of 15 minutes, in two hours


async def test_an_outage_shorter_than_the_budget_only_delays_the_mail(
    temporal: WorkflowEnvironment,
) -> None:
    run = await _sales_run(temporal)
    until = RECEIVED_AT + timedelta(minutes=25)
    primary, fallback = (Outage(run, RoleLLM(SALES), until) for _ in range(2))
    _guard_models(run, primary, fallback)

    entry = await run.handled()

    assert entry.outcome is Outcome.COMPLETED
    assert "NeedsReview" not in run.world.gmail.labels_of(run.message_id)
    assert entry.updated_at - RECEIVED_AT >= timedelta(minutes=25)


async def test_an_outage_longer_than_both_budgets_ends_in_review(
    temporal: WorkflowEnvironment,
) -> None:
    run = await _sales_run(temporal)
    until = RECEIVED_AT + timedelta(hours=5)
    primary, fallback = (Outage(run, RoleLLM(SALES), until) for _ in range(2))
    _guard_models(run, primary, fallback)

    entry = await run.handled()

    assert entry.outcome is Outcome.NEEDS_REVIEW
    assert "503 from the model" in (entry.error or "")
    assert timedelta(minutes=100) < entry.updated_at - RECEIVED_AT <= timedelta(minutes=121)
    assert primary.calls < 20  # the circuit spares a model that is down


async def test_refused_content_is_tried_once_at_the_fallback(
    temporal: WorkflowEnvironment,
) -> None:
    run = await _sales_run(temporal)
    refusing = RoleLLM(ContentRefusedError("content filter"))
    _guard_models(run, refusing, RoleLLM(SALES, provider="second"))
    assert (await run.handled()).outcome is Outcome.COMPLETED

    run = await _sales_run(temporal)
    first, second = (RoleLLM(ContentRefusedError("content filter")) for _ in range(2))
    _guard_models(run, first, second)
    entry = await run.handled()

    assert (len(first.requests), len(second.requests)) == (1, 1)
    assert entry.outcome is Outcome.NEEDS_REVIEW
    assert entry.error == "classify failed: ContentRefused: content filter"
    assert run.world.gmail.sent == []


# --------------------------------------------------------------------------- other endings


async def test_a_nonsense_date_ends_in_review(temporal: WorkflowEnvironment) -> None:
    run = await new_run(temporal, llm=RoleLLM(SALES), email={"date": "9999-12-31T23:00:00-05:00"})

    entry = await run.handled()

    assert entry.outcome is Outcome.NEEDS_REVIEW
    assert "out of range" in (entry.error or "")


async def test_when_even_the_review_label_fails_the_outcome_is_failed(
    temporal: WorkflowEnvironment,
) -> None:
    run = await _sales_run(temporal)
    run.world.gmail.fail_next("modify_labels", PermanentError("no permission"), times=2)

    entry = await run.handled()

    assert entry.outcome is Outcome.FAILED
    assert statuses(entry)[ActionType.APPLY_LABELS] is ActionStatus.FAILED
    assert statuses(entry)[ActionType.SEND_TEMPLATE_REPLY] is ActionStatus.SKIPPED
    assert "no permission" in (entry.error or "")
    assert run.world.gmail.sent == []


async def test_a_run_ends_even_when_the_audit_cannot_be_written(
    temporal: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await _sales_run(temporal)

    async def broken(entry: object) -> None:
        raise PermanentError("no such table")

    monkeypatch.setattr(run.world.store, "upsert_audit", broken)
    async with run.worker():
        await run.start()
        result = await run.handle.result()

    assert result.outcome is Outcome.FAILED


async def test_a_request_that_could_not_be_sent_is_closed(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal)
    run.world.gmail.fail_next("send", PermanentError("400"))

    entry = await run.handled()

    assert entry.outcome is Outcome.NEEDS_REVIEW
    assert (await run.request()).status is ApprovalStatus.EXPIRED
    assert run.world.calendar.created == []


async def test_a_reply_that_fails_after_the_booking_is_told_to_the_manager(
    temporal: WorkflowEnvironment,
) -> None:
    run = await meeting_run(temporal)

    entry = await run.answered(
        before=lambda: run.world.gmail.fail_next("send", PermanentError("400"))
    )

    assert len(run.world.calendar.created) == 1
    assert statuses(entry)[ActionType.CREATE_CALENDAR_EVENT] is ActionStatus.DONE
    assert statuses(entry)[ActionType.SEND_DRAFTED_REPLY] is ActionStatus.FAILED
    notice = run.world.gmail.sent[-1]
    assert "create the calendar event: done" in notice.body_text
    assert "send the reply: failed" in notice.body_text
    assert entry.outcome is Outcome.NEEDS_REVIEW


async def test_lost_answers_while_executing_an_approval_change_nothing(
    temporal: WorkflowEnvironment,
) -> None:
    run = await meeting_run(temporal)

    def lose_both() -> None:
        run.world.calendar.fail_after_create(TransientError("timed out"))
        run.world.gmail.fail_after_send(TransientError("timed out"))

    entry = await run.answered(before=lose_both)

    assert entry.outcome is Outcome.COMPLETED
    assert run.world.calendar.create_attempts == 1
    assert len(run.world.gmail.send_keys) == 2  # the request and the reply
    await run.assert_no_never_events(SENDER, approved=True)


async def test_an_approval_that_cannot_be_recorded_executes_nothing(
    temporal: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await meeting_run(temporal)

    async def broken(*args: object) -> None:
        raise PermanentError("no such table")

    entry = await run.answered(
        before=lambda: monkeypatch.setattr(run.world.store, "set_approval_status", broken)
    )

    assert run.world.calendar.created == []
    assert run.world.gmail.sent_to(SENDER) == []
    assert "send the reply: skipped" in run.world.gmail.sent[-1].body_text
    assert statuses(entry)[ActionType.CREATE_CALENDAR_EVENT] is ActionStatus.SKIPPED
    assert entry.outcome is Outcome.NEEDS_REVIEW


async def test_an_over_long_sender_address_is_labelled_without_a_reply(
    temporal: WorkflowEnvironment,
) -> None:
    address = f"{'a' * 1100}@fernhill.example"
    run = await new_run(temporal, llm=RoleLLM(SALES), email={"from_address": address})

    entry = await run.handled()

    assert entry.outcome is Outcome.COMPLETED
    assert entry.labels == ["SALES_OUTREACH"]
    assert run.world.gmail.sent == []
