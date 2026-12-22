"""A recorded run must replay on today's code: runs wait for days, across deployments.

When this fails, the workflow issues other commands than it did when the history was
recorded, and every run waiting for an approval would get stuck. See docs/workflow.md.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from temporalio import workflow
from temporalio.client import WorkflowHistory
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Replayer

from assistant.workflows.contracts import EMAIL_WORKFLOW, EmailWorkflowInput
from assistant.workflows.email_workflow import EmailWorkflow
from assistant.workflows.poll_workflow import PollInboxWorkflow

from .record_history import HISTORY, POLL_HISTORY, TAGGED_HISTORY

pytestmark = pytest.mark.workflow


def _history(path: Path = HISTORY) -> WorkflowHistory:
    return WorkflowHistory.from_json("email-recorded", path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", [HISTORY, TAGGED_HISTORY], ids=["untagged", "tagged"])
async def test_the_recorded_run_replays(path: Path) -> None:
    replayer = Replayer(workflows=[EmailWorkflow], data_converter=pydantic_data_converter)

    await replayer.replay_workflow(_history(path))


def test_one_recorded_run_sets_search_attributes_and_the_other_does_not() -> None:
    """The first is from before a run could: its input has no field that asks for them."""

    def upserts(path: Path) -> int:
        kinds = [event["eventType"] for event in json.loads(path.read_text())["events"]]
        return kinds.count("EVENT_TYPE_UPSERT_WORKFLOW_SEARCH_ATTRIBUTES")

    assert upserts(HISTORY) == 0
    assert upserts(TAGGED_HISTORY) == 4


def test_the_recorded_run_covers_the_reminder_and_the_approval() -> None:
    events: list[dict[str, Any]] = json.loads(HISTORY.read_text(encoding="utf-8"))["events"]
    scheduled = [
        event["activityTaskScheduledEventAttributes"]["activityType"]["name"]
        for event in events
        if "activityTaskScheduledEventAttributes" in event
    ]

    assert scheduled == [
        "load_options",
        "fetch_and_analyse",
        "classify",
        "decide",
        "change_labels",
        "draft",
        "prepare_approval",
        "send_approval_request",
        "write_audit",
        "send_notice",
        "record_decision",
        "book_event",
        "send_approved_reply",
        "write_audit",
    ]


@workflow.defn(name=EMAIL_WORKFLOW, sandboxed=False)
class _ChangedWorkflow:
    """A workflow whose first step differs from the recorded one."""

    @workflow.run
    async def run(self, start: EmailWorkflowInput) -> None:
        await workflow.sleep(1)


async def test_a_changed_workflow_would_be_noticed() -> None:
    replayer = Replayer(workflows=[_ChangedWorkflow], data_converter=pydantic_data_converter)

    with pytest.raises(workflow.NondeterminismError):
        await replayer.replay_workflow(_history())


# --------------------------------------------------------------------------- the poll


def _poll_history() -> WorkflowHistory:
    return WorkflowHistory.from_json("poll-recorded", POLL_HISTORY.read_text(encoding="utf-8"))


async def test_the_recorded_poll_replays() -> None:
    """A poll is short, but one that runs while a new version is deployed must still end."""
    replayer = Replayer(workflows=[PollInboxWorkflow], data_converter=pydantic_data_converter)

    await replayer.replay_workflow(_poll_history())


def test_the_recorded_poll_covers_every_step() -> None:
    events: list[dict[str, Any]] = json.loads(POLL_HISTORY.read_text(encoding="utf-8"))["events"]
    scheduled = [
        event["activityTaskScheduledEventAttributes"]["activityType"]["name"]
        for event in events
        if "activityTaskScheduledEventAttributes" in event
    ]

    assert scheduled == [
        "load_options",
        "list_new",
        "route_message",
        "route_message",
        "give_up_on",
        "record_failure",
        "save_cursor",
        "report_poll",
    ]
