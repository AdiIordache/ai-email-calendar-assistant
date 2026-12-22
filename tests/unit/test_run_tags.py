"""The search attributes themselves: names, types and every value they can take."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, get_args, get_type_hints

from temporalio.common import TypedSearchAttributes

from assistant.domain.models import ApprovalStatus, Outcome, PrimaryLabel
from assistant.workflows.tags import ATTRIBUTES, RunTags


def values(attributes: TypedSearchAttributes) -> dict[str, Any]:
    return {pair.key.name: pair.value for pair in attributes}


def test_the_four_attributes_and_their_types() -> None:
    assert ATTRIBUTES == {
        "AgentCategory": "Keyword",
        "AgentOutcome": "Keyword",
        "AgentApproval": "Keyword",
        "AgentUrgent": "Bool",
    }


def test_the_attributes_of_a_run_that_begins() -> None:
    assert values(RunTags().attributes()) == {
        "AgentCategory": "none",
        "AgentOutcome": "in_progress",
        "AgentApproval": "none",
        "AgentUrgent": False,
    }


def test_a_value_is_a_member_of_an_enum_or_a_bool_and_so_never_text_of_an_email() -> None:
    for field, hint in get_type_hints(RunTags).items():
        kinds = [kind for kind in get_args(hint) or (hint,) if kind is not type(None)]
        assert all(issubclass(kind, StrEnum | bool) for kind in kinds), field


def test_every_value_there_can_be() -> None:
    def of(name: str, *tags: RunTags) -> list[Any]:
        return [values(each.attributes())[name] for each in tags]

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
