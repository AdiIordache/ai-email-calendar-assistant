"""The workflow on the real store and breaker store."""

from __future__ import annotations

import json
import logging
from dataclasses import replace

import pytest
from temporalio.testing import WorkflowEnvironment

from assistant.config import Settings
from assistant.domain import ids
from assistant.domain.models import (
    ActionStatus,
    ApprovalStatus,
    ApprovalVerdict,
    LedgerState,
    LLMRequest,
    Outcome,
)
from assistant.ports import EndpointUnavailableError, TransientError
from assistant.resilience.circuit import CircuitBreaker
from assistant.resilience.guarded import GuardedCalendar, GuardedGmail, GuardedLLM
from assistant.resilience.rules import BreakerPolicy
from assistant.store.breakers import PostgresBreakerStore
from assistant.store.postgres import Pool, PostgresStore
from assistant.workflows import deps as deps_module
from assistant.workflows.deps import build_deps
from tests.builders import make_classification, make_settings
from tests.workflow.harness import Run, statuses
from tests.workflow.support import SENDER, EmailActivities, ObservedPostgresStore, RoleLLM
from tests.workflow.test_deps import COMPLETE
from tests.workflow.test_workflow_approval import meeting_run

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.workflow,
    pytest.mark.asyncio(loop_scope="session"),
]


async def _guarded_run(temporal: WorkflowEnvironment, pool: Pool) -> Run:
    """A meeting request on PostgreSQL, every port behind a breaker stored there too."""
    run = await meeting_run(temporal, store=ObservedPostgresStore(pool))
    world, breakers = run.world, PostgresBreakerStore(pool)
    policy = BreakerPolicy.from_settings(world.settings, call_timeout_seconds=60)

    def breaker(name: str) -> CircuitBreaker:
        return CircuitBreaker(name, breakers, policy, clock=world.clock)

    world.deps = replace(
        world.deps,
        gmail=GuardedGmail(world.gmail, breaker("gmail")),
        calendar=GuardedCalendar(world.calendar, breaker("calendar")),
        llm=GuardedLLM(world.llm, breaker("llm")),
    )
    world.activities = EmailActivities(world.deps)
    return run


async def test_an_approved_meeting_is_booked_and_confirmed(
    temporal: WorkflowEnvironment, pool: Pool
) -> None:
    run = await _guarded_run(temporal, pool)

    entry = await run.answered(ApprovalVerdict.APPROVE)

    assert entry.outcome is Outcome.COMPLETED
    assert set(statuses(entry).values()) == {ActionStatus.DONE}
    assert len(run.world.calendar.created) == 1
    assert len(run.world.gmail.sent_to(SENDER)) == 1
    assert (await run.request()).status is ApprovalStatus.APPROVED
    booked = await run.world.store.ledger_get(
        ids.ledger_key(run.message_id, "create_calendar_event")
    )
    assert booked is not None
    assert booked.state is LedgerState.DONE
    await run.assert_no_never_events(SENDER, approved=True)


async def test_lost_answers_and_a_restart_repeat_nothing(
    temporal: WorkflowEnvironment, pool: Pool
) -> None:
    run = await _guarded_run(temporal, pool)
    run.world.gmail.fail_after_send(TransientError("timed out"))  # the approval request
    async with run.worker():
        await run.start()
        await temporal.sleep(60)  # past the retry
        await run.asked()

    run.world.calendar.fail_after_create(TransientError("timed out"))
    run.world.gmail.fail_after_send(TransientError("timed out"))  # the reply
    await run.answer(ApprovalVerdict.APPROVE)
    async with run.worker():
        entry = await run.finish()

    assert entry.outcome is Outcome.COMPLETED
    assert run.world.calendar.create_attempts == 1
    assert len(run.world.gmail.send_keys) == 2
    await run.assert_no_never_events(SENDER, approved=True)


async def test_the_production_dependencies_are_guarded_and_close_their_pool(dsn: str) -> None:
    async with build_deps(make_settings(**(COMPLETE | {"database_url": dsn}))) as deps:
        assert isinstance(deps.gmail, GuardedGmail)
        assert isinstance(deps.calendar, GuardedCalendar)
        assert isinstance(deps.llm, GuardedLLM)
        assert isinstance(deps.store, PostgresStore)
        assert await deps.store.get_audit("nothing-yet") is None

    with pytest.raises(TransientError):
        await deps.store.get_audit("nothing-yet")


async def test_a_circuit_change_and_a_failover_leave_one_log_line_each(
    pool: Pool, dsn: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The primary rejects the key: only a person can close its circuit again, so that line is an
    error and is shown at any LOG_LEVEL."""

    def model(settings: Settings, **_: object) -> RoleLLM:
        if settings.llm_model == "primary":
            return RoleLLM(EndpointUnavailableError("key rejected"))
        return RoleLLM(make_classification())

    monkeypatch.setattr(deps_module, "build_llm_client", model)
    settings = make_settings(
        **COMPLETE | {"database_url": dsn, "llm_model": "primary"},
        llm_fallback_provider="openai",
        llm_fallback_model="fallback",
    )
    request = LLMRequest(
        purpose="classify",
        system="",
        user="",
        schema_name="x",
        json_schema={},
        prompt_version="v",
    )

    with caplog.at_level(logging.INFO, logger="assistant.workflows.deps"):
        async with build_deps(settings) as deps:
            await deps.llm.complete(request)

    records = [r for r in caplog.records if r.name == "assistant.workflows.deps"]
    circuit, failover = sorted(
        (json.loads(r.getMessage()) for r in records), key=lambda x: x["event"]
    )
    assert circuit == {
        "event": "circuit_changed",
        "dependency": "llm",
        "old": "closed",
        "new": "open",
        "reason": "endpoint_error",
    }
    assert failover["event"] == "model_failover"
    assert failover["reason"]
    assert sorted(r.levelno for r in records) == [logging.WARNING, logging.ERROR]
