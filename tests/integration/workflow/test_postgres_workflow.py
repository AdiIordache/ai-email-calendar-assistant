"""The workflow on the real store and breaker store."""

from __future__ import annotations

from dataclasses import replace

import pytest
from temporalio.testing import WorkflowEnvironment

from assistant.domain import ids
from assistant.domain.models import (
    ActionStatus,
    ApprovalStatus,
    ApprovalVerdict,
    LedgerState,
    Outcome,
)
from assistant.ports import TransientError
from assistant.resilience import (
    BreakerPolicy,
    CircuitBreaker,
    GuardedCalendar,
    GuardedGmail,
    GuardedLLM,
    PostgresBreakerStore,
)
from assistant.store.postgres import Pool, PostgresStore
from assistant.workflows.activities import Activities
from assistant.workflows.deps import build_deps
from tests.unit.pipeline.support import make_settings
from tests.workflow.harness import Run, statuses
from tests.workflow.support import SENDER, ObservedPostgresStore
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
    world.activities = Activities(world.deps)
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
