"""The search attributes of a run: what can be found in Temporal at each stage."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, get_args, get_type_hints

import pytest
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowHandle
from temporalio.common import TypedSearchAttributes
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from assistant.domain.models import (
    ApprovalStatus,
    ApprovalVerdict,
    Confidence,
    Outcome,
    PrimaryLabel,
)
from assistant.ports import PermanentError
from assistant.workflows.tags import ATTRIBUTES, RunTags
from tests.builders import make_classification, make_draft

from .harness import Run, new_run
from .support import RoleLLM
from .test_workflow_approval import meeting_run

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]

type Values = dict[str, Any]
STARTED = {
    "AgentCategory": "none",
    "AgentOutcome": "in_progress",
    "AgentApproval": "none",
    "AgentUrgent": False,
}


def _values(attributes: TypedSearchAttributes) -> Values:
    return {pair.key.name: pair.value for pair in attributes}


async def _current(handle: WorkflowHandle[Any, Any]) -> Values:
    return _values((await handle.describe()).typed_search_attributes)


async def _changes(run: Run) -> list[Values]:
    """What each upsert of the run set, in order."""
    found = []
    for event in (await run.handle.fetch_history()).events:
        if event.event_type != EventType.EVENT_TYPE_UPSERT_WORKFLOW_SEARCH_ATTRIBUTES:
            continue
        fields = event.upsert_workflow_search_attributes_event_attributes.search_attributes
        found.append(
            {
                name: (await pydantic_data_converter.decode([payload]))[0]
                for name, payload in fields.indexed_fields.items()
            }
        )
    return found


def _tagged(run: Run) -> Run:
    run.tagged = True
    return run


async def _sales(temporal: WorkflowEnvironment, **options: Any) -> Run:
    llm = RoleLLM(make_classification(primary_label="SALES_OUTREACH"))
    return _tagged(await new_run(temporal, llm=llm, **options))


async def _meeting(temporal: WorkflowEnvironment) -> Run:
    return _tagged(await meeting_run(temporal))


# --------------------------------------------------------------------------- the values


def test_the_four_attributes_and_their_types() -> None:
    assert ATTRIBUTES == {
        "AgentCategory": "Keyword",
        "AgentOutcome": "Keyword",
        "AgentApproval": "Keyword",
        "AgentUrgent": "Bool",
    }


def test_the_attributes_of_a_run_that_begins() -> None:
    assert _values(RunTags().attributes()) == STARTED


def test_a_value_is_a_member_of_an_enum_or_a_bool_and_so_never_text_of_an_email() -> None:
    for field, hint in get_type_hints(RunTags).items():
        kinds = [kind for kind in get_args(hint) or (hint,) if kind is not type(None)]
        assert all(issubclass(kind, StrEnum | bool) for kind in kinds), field


def test_every_value_there_can_be() -> None:
    def of(name: str, *tags: RunTags) -> list[Any]:
        return [_values(each.attributes())[name] for each in tags]

    assert of("AgentCategory", *(RunTags(category=c) for c in (None, *PrimaryLabel))) == [
        "none",
        "MEETING_REQUEST",
        "TASK",
        "INFO_ONLY",
        "SALES_OUTREACH",
        "MARKETING",
        "SPAM",
    ]
    assert of("AgentOutcome", *(RunTags(outcome=o) for o in (None, *Outcome))) == [
        "in_progress",
        "completed",
        "awaiting_approval",
        "needs_review",
        "failed",
    ]
    assert of("AgentApproval", *(RunTags(approval=a) for a in (None, *ApprovalStatus))) == [
        "none",
        "pending",
        "approved",
        "rejected",
        "expired",
    ]


def test_only_what_changed_is_set_again() -> None:
    decided = RunTags(category=PrimaryLabel.TASK)

    assert [update.key.name for update in decided.changes_since(RunTags())] == ["AgentCategory"]
    assert decided.changes_since(decided) == []


# --------------------------------------------------------------------------- the stages


async def test_an_automatic_run(temporal: WorkflowEnvironment) -> None:
    run = await _sales(temporal)

    await run.handled()

    assert await _changes(run) == [
        {"AgentCategory": "SALES_OUTREACH"},
        {"AgentOutcome": "completed"},
    ]
    assert await _current(run.handle) == STARTED | {
        "AgentCategory": "SALES_OUTREACH",
        "AgentOutcome": "completed",
    }


async def test_a_run_that_waits_for_the_manager_and_is_approved(
    temporal: WorkflowEnvironment,
) -> None:
    run = await _meeting(temporal)
    async with run.worker():
        handle = await run.start()
        assert (await _current(handle)).keys() == STARTED.keys()
        await run.asked()
        assert await _current(handle) == {
            "AgentCategory": "MEETING_REQUEST",
            "AgentOutcome": "awaiting_approval",
            "AgentApproval": "pending",
            "AgentUrgent": False,
        }
        await run.answer(ApprovalVerdict.APPROVE)
        await run.finish()

    assert await _changes(run) == [
        {"AgentCategory": "MEETING_REQUEST"},
        {"AgentOutcome": "awaiting_approval", "AgentApproval": "pending"},
        {"AgentOutcome": "in_progress", "AgentApproval": "approved"},
        {"AgentOutcome": "completed"},
    ]


async def test_a_rejected_request(temporal: WorkflowEnvironment) -> None:
    run = await _meeting(temporal)

    await run.answered(ApprovalVerdict.REJECT)

    assert await _current(run.handle) == {
        "AgentCategory": "MEETING_REQUEST",
        "AgentOutcome": "completed",
        "AgentApproval": "rejected",
        "AgentUrgent": False,
    }


async def test_a_request_nobody_answered(temporal: WorkflowEnvironment) -> None:
    run = await _meeting(temporal)

    await run.handled()

    found = await _current(run.handle)
    assert (found["AgentOutcome"], found["AgentApproval"]) == ("completed", "expired")


async def test_a_request_the_run_had_to_withdraw_is_not_pending(
    temporal: WorkflowEnvironment,
) -> None:
    run = await _meeting(temporal)
    run.world.gmail.fail_next("send", PermanentError("400"))

    await run.handled()

    found = await _current(run.handle)
    assert (found["AgentOutcome"], found["AgentApproval"]) == ("needs_review", "expired")


async def test_an_urgent_mail(temporal: WorkflowEnvironment) -> None:
    llm = RoleLLM(make_classification(primary_label="TASK", urgent=True), make_draft())
    run = _tagged(await new_run(temporal, llm=llm))

    await run.handled()

    assert (await _changes(run))[0] == {"AgentCategory": "TASK", "AgentUrgent": True}
    assert (await _current(run.handle))["AgentUrgent"] is True


async def test_a_mail_the_model_is_unsure_about(temporal: WorkflowEnvironment) -> None:
    llm = RoleLLM(make_classification(primary_label="TASK", confidence=Confidence.LOW))
    run = _tagged(await new_run(temporal, llm=llm))

    await run.handled()

    assert (await _current(run.handle))["AgentOutcome"] == "needs_review"


async def test_a_run_that_ends_before_there_is_a_label(temporal: WorkflowEnvironment) -> None:
    run = _tagged(await new_run(temporal, llm=RoleLLM(PermanentError("400"))))

    await run.handled()

    assert await _changes(run) == [{"AgentOutcome": "needs_review"}]
    assert (await _current(run.handle))["AgentCategory"] == "none"


async def test_a_run_that_fails(temporal: WorkflowEnvironment) -> None:
    run = await _sales(temporal)
    run.world.gmail.fail_next("modify_labels", PermanentError("no permission"), times=2)

    await run.handled()

    assert (await _current(run.handle))["AgentOutcome"] == "failed"


async def test_a_run_whose_audit_entry_cannot_be_written(
    temporal: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await _sales(temporal)

    async def broken(entry: object) -> None:
        raise PermanentError("no such table")

    monkeypatch.setattr(run.world.store, "upsert_audit", broken)
    async with run.worker():
        await run.start()
        await run.handle.result()

    assert (await _current(run.handle))["AgentOutcome"] == "failed"


async def test_a_deleted_mail(temporal: WorkflowEnvironment) -> None:
    run = _tagged(await new_run(temporal, deliver=False))

    await run.handled()

    assert await _current(run.handle) == STARTED | {"AgentOutcome": "completed"}


async def test_a_run_whose_input_does_not_say_so_gets_no_attributes(
    temporal: WorkflowEnvironment,
) -> None:
    run = await meeting_run(temporal)

    await run.answered()

    assert await _changes(run) == []
    assert await _current(run.handle) == {}
