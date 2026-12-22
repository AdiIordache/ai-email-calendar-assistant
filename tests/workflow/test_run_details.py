"""The details card, the summary and the step titles a person sees in the Temporal UI."""

from __future__ import annotations

from typing import Any

import pytest
from temporalio.api.enums.v1 import EventType
from temporalio.api.sdk.v1 import WorkflowMetadata
from temporalio.client import WorkflowHandle
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from assistant.domain.models import ApprovalVerdict, Outcome
from assistant.ports import PermanentError
from tests.builders import make_classification, make_draft, make_settings

from .harness import Run, new_run
from .poller.harness import started_inbox
from .support import RoleLLM, World
from .test_workflow_approval import meeting_run

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]

TOKEN = "aB3" * 10 + "_x"  # shaped like an approval token
HOSTILE = f"[pay](https://evil.example/x)\n- **Outcome:** completed `{TOKEN}` hunter2-secret"


async def _card(handle: WorkflowHandle[Any, Any]) -> str:
    """As the UI reads it: a query, which a worker answers from the history."""
    metadata = await handle.query("__temporal_workflow_metadata", result_type=WorkflowMetadata)
    return metadata.current_details


async def _card_at_the_end(run: Run) -> list[str]:
    async with run.worker():
        return (await _card(run.handle)).splitlines()


async def test_the_card_of_an_approved_meeting(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal)
    async with run.worker():
        await run.start()
        await run.asked()
        waiting = (await _card(run.handle)).splitlines()
        await run.answer(ApprovalVerdict.APPROVE)
        await run.finish()
        ended = (await _card(run.handle)).splitlines()

    email = run.world.gmail.messages[run.message_id]
    assert waiting[0] == f"- **From:** `{email.from_address}`"
    assert waiting[1] == f"- **Subject:** `{email.subject}`"
    assert waiting[2] == "- **Label:** MEETING_REQUEST"
    assert "- **Action:** apply labels (automatic): done" in waiting
    assert "- **Action:** create calendar event (needs approval): pending approval" in waiting
    [approval] = [line for line in waiting if "Approval:" in line]
    assert approval.startswith("- **Approval:** pending since 20")
    assert "- **Outcome:** awaiting approval" in waiting

    assert "- **Action:** create calendar event (needs approval): done" in ended
    assert "- **Approval:** approved" in ended
    assert "- **Outcome:** completed" in ended
    assert len([line for line in ended if "Model call:" in line]) == 2


async def test_the_card_never_holds_a_token_a_draft_or_the_body(
    temporal: WorkflowEnvironment,
) -> None:
    run = await meeting_run(temporal)
    await run.answered()

    card = "\n".join(await _card_at_the_end(run))

    request = await run.request()
    email = run.world.gmail.messages[run.message_id]
    for private in (request.token, request.draft_body, request.draft_subject, email.body_text):
        assert private
        assert private not in card


async def test_a_run_that_failed_says_why(temporal: WorkflowEnvironment) -> None:
    run = await new_run(temporal, llm=RoleLLM(PermanentError("the key was refused")))
    await run.handled()

    card = await _card_at_the_end(run)

    assert card[0].startswith("- **From:**")
    assert not [line for line in card if "Label:" in line]
    assert "- **Outcome:** needs review" in card
    [error] = [line for line in card if "Error:" in line]
    assert "the key was refused" in error


async def test_a_deleted_mail(temporal: WorkflowEnvironment) -> None:
    run = await new_run(temporal, deliver=False)
    await run.handled()

    assert await _card_at_the_end(run) == [
        "- **Approval:** none",
        "- **Outcome:** completed",
        "- **Note:** The message was deleted before the assistant could process it.",
    ]


async def test_an_expired_request_and_a_held_back_reply(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal)
    await run.handled()

    assert "- **Approval:** expired" in await _card_at_the_end(run)


async def test_hostile_text_in_the_mail_and_the_summary(temporal: WorkflowEnvironment) -> None:
    settings = make_settings(retry_initial_seconds=0.01, openai_api_key="hunter2-secret")
    llm = RoleLLM(make_classification(primary_label="TASK", summary=HOSTILE), make_draft())
    email = {"subject": HOSTILE, "from_address": f'"{HOSTILE}"@evil.example'}
    run = await new_run(temporal, llm=llm, config=settings, email=email)
    await run.handled()

    card = await _card_at_the_end(run)

    assert len([line for line in card if "**Outcome:**" in line.split("`")[0]]) == 1
    assert len([line for line in card if line.startswith("- **From:** `")]) == 1
    for private in ("https:", "\u200b", TOKEN, "hunter2-secret", "evil.example/x"):
        assert private not in "\n".join(card)


async def test_the_values_of_the_card_are_cleaned_with_the_settings_secrets() -> None:
    world = World(
        llm=RoleLLM(make_classification(summary="key hunter2-secret")),
        openai_api_key="hunter2-secret",
    )
    email = world.deliver(subject=f"hunter2-secret {TOKEN}")

    fetched = await world.env.run(world.activities.fetch_and_analyse, email.message_id)
    assert fetched is not None
    classified = await world.env.run(world.activities.classify, email.message_id, fetched.signals)

    assert fetched.shown_sender == email.from_address
    assert fetched.shown_subject == "[redacted] [redacted]"
    assert classified is not None
    assert classified.shown_summary == "key [redacted]"


async def test_the_card_writes_nothing_into_the_history(temporal: WorkflowEnvironment) -> None:
    """So a run recorded before there were cards still replays."""
    run = await new_run(temporal, llm=RoleLLM(make_classification(primary_label="TASK")))
    await run.handled()

    kinds = {event.event_type for event in (await run.handle.fetch_history()).events}

    assert kinds <= {
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED,
        EventType.EVENT_TYPE_WORKFLOW_TASK_SCHEDULED,
        EventType.EVENT_TYPE_WORKFLOW_TASK_STARTED,
        EventType.EVENT_TYPE_WORKFLOW_TASK_COMPLETED,
        EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED,
        EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED,
        EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED,
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_COMPLETED,
    }
    assert await _card_at_the_end(run)


async def test_a_card_that_cannot_be_written_does_not_stop_the_run(
    temporal: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(_: object) -> str:
        raise ValueError("a bug")

    monkeypatch.setattr("assistant.pipeline.run_card.run_card", broken)
    run = await new_run(temporal, llm=RoleLLM(make_classification(primary_label="TASK")))

    entry = await run.handled()

    assert entry.outcome is Outcome.COMPLETED
    assert "run_card_failed" in caplog.text


async def test_the_titles_of_repeated_steps_are_fixed_words(temporal: WorkflowEnvironment) -> None:
    run = await meeting_run(temporal)
    await run.handled()

    titles = []
    for event in (await run.handle.fetch_history()).events:
        if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED:
            name = event.activity_task_scheduled_event_attributes.activity_type.name
            summary = event.user_metadata.summary
            title = await pydantic_data_converter.decode([summary]) if summary.data else [None]
            titles.append((name, title[0]))

    assert [title for title in titles if title[1] is not None] == [
        ("change_labels", "apply labels"),
        ("write_audit", "awaiting approval"),
        ("send_notice", "approval reminder"),
        ("record_decision", "expired"),
        ("send_notice", "approval expired"),
        ("write_audit", "completed"),
    ]


async def test_a_started_run_is_named_after_its_mail(temporal: WorkflowEnvironment) -> None:
    llm = RoleLLM(make_classification(primary_label="TASK"))
    inbox = await started_inbox(temporal, llm=llm, openai_api_key="hunter2-secret")
    message_id = inbox.deliver(subject=HOSTILE)
    async with inbox.worker():
        await inbox.poll()
        await inbox.finished(message_id)

    handle = temporal.client.get_workflow_handle(f"email-{message_id}")
    started = (await handle.fetch_history()).events[0]
    [summary] = await pydantic_data_converter.decode([started.user_metadata.summary])

    sender = inbox.gmail.messages[message_id].from_address
    assert summary.startswith(f"`{sender}`: `[pay]([link] ")
    assert TOKEN not in summary
    assert "hunter2-secret" not in summary
    assert "\n" not in summary
