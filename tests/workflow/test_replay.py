"""A recorded run must replay on today's code: runs wait for days, across deployments.

When this fails, the workflow issues other commands than it did when the history was
recorded, and every run waiting for an approval would get stuck. See docs/workflow.md.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from temporalio import workflow
from temporalio.client import WorkflowHistory
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Replayer

from assistant.workflows.contracts import EMAIL_WORKFLOW, EmailWorkflowInput
from assistant.workflows.email_workflow import EmailWorkflow

from .record_history import HISTORY

pytestmark = pytest.mark.workflow


def _history() -> WorkflowHistory:
    return WorkflowHistory.from_json("email-recorded", HISTORY.read_text(encoding="utf-8"))


async def test_the_recorded_run_replays() -> None:
    replayer = Replayer(workflows=[EmailWorkflow], data_converter=pydantic_data_converter)

    await replayer.replay_workflow(_history())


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
