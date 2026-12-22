"""The Temporal schedule that starts the polls of the inbox."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleUpdate,
    ScheduleUpdateInput,
)
from temporalio.service import RPCError

from assistant.config import Settings
from assistant.ports import TransientError
from assistant.workflows.contracts import POLL_SCHEDULE_ID, POLL_WORKFLOW

# A poll that hangs would block the schedule for ever, since runs never overlap.
_POLL_TIMEOUT = timedelta(hours=3)
_CATCHUP_WINDOW = timedelta(minutes=1)  # after an outage one poll is enough


def poll_schedule(settings: Settings) -> Schedule:
    """One poll per interval, never two at a time: a poll that is due meanwhile is skipped."""
    return Schedule(
        action=ScheduleActionStartWorkflow(
            POLL_WORKFLOW,
            id=POLL_SCHEDULE_ID,
            task_queue=settings.temporal_task_queue,
            execution_timeout=_POLL_TIMEOUT,
        ),
        spec=ScheduleSpec(
            intervals=[
                ScheduleIntervalSpec(every=timedelta(seconds=settings.poll_interval_seconds))
            ]
        ),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP, catchup_window=_CATCHUP_WINDOW),
    )


async def ensure_schedule(client: Client, settings: Settings) -> None:
    """Create the poll schedule, or bring an existing one up to date. Safe when several
    workers start at once; a schedule an operator paused stays paused."""
    wanted = poll_schedule(settings)

    def update(current: ScheduleUpdateInput) -> ScheduleUpdate | None:
        stored = current.description.schedule
        if _what_matters(stored) == _what_matters(wanted):
            return None
        return ScheduleUpdate(schedule=replace(wanted, state=stored.state))

    try:
        try:
            await client.create_schedule(POLL_SCHEDULE_ID, wanted, trigger_immediately=True)
        except ScheduleAlreadyRunningError:
            await client.get_schedule_handle(POLL_SCHEDULE_ID).update(update)
    except RPCError as error:
        raise TransientError(f"the poll schedule cannot be set: {error.status.name}") from None


def _what_matters(schedule: Schedule) -> tuple[object, ...]:
    """What the settings and this version decide; the server fills in other fields."""
    action = schedule.action
    assert isinstance(action, ScheduleActionStartWorkflow)
    return (
        action.workflow,
        action.task_queue,
        action.execution_timeout,
        [interval.every for interval in schedule.spec.intervals],
        schedule.policy.overlap,
        schedule.policy.catchup_window,
    )
