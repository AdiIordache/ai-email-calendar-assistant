"""Refining the meeting actions once the calendar has been checked."""

from __future__ import annotations

from datetime import UTC, datetime

from assistant.config import PolicyConfig
from assistant.domain.models import (
    ActionPlan,
    ActionType,
    ApprovalMode,
    DraftPurpose,
    SlotProposal,
    SlotStatus,
    TimeSlot,
)
from assistant.domain.policy import build_plan, refine_meeting_plan

from .builders import decision, signals

A = ActionType
SLOT = TimeSlot(
    start=datetime(2027, 1, 12, 13, 0, tzinfo=UTC), end=datetime(2027, 1, 12, 13, 30, tzinfo=UTC)
)
FREE = SlotProposal(status=SlotStatus.PROPOSED_FREE, slot=SLOT)
COUNTER = SlotProposal(status=SlotStatus.COUNTER_PROPOSAL, alternatives=[SLOT])
NO_TIME = SlotProposal(status=SlotStatus.NO_VALID_TIME, notes=["no time was proposed"])


def meeting_plan(*, urgent: bool = False) -> ActionPlan:
    return build_plan(
        decision(primary_label="MEETING_REQUEST", urgent=urgent),
        signals(sender_is_internal=True),
        PolicyConfig(),
    )


def types(plan: ActionPlan) -> list[ActionType]:
    return [action.type for action in plan.actions]


def drafted_purpose(plan: ActionPlan) -> DraftPurpose | None:
    (reply,) = [action for action in plan.actions if action.type is A.SEND_DRAFTED_REPLY]
    return reply.draft_purpose


def test_a_free_proposed_slot_leaves_the_plan_unchanged() -> None:
    plan = meeting_plan()

    assert refine_meeting_plan(plan, FREE) == plan


def test_a_counter_proposal_drops_the_event_and_drafts_a_counter() -> None:
    refined = refine_meeting_plan(meeting_plan(), COUNTER)

    assert types(refined) == [A.APPLY_LABELS, A.SEND_DRAFTED_REPLY]
    assert drafted_purpose(refined) is DraftPurpose.MEETING_COUNTER
    assert refined.actions[-1].mode is ApprovalMode.APPROVAL


def test_no_valid_time_drops_the_event_and_asks_for_times() -> None:
    refined = refine_meeting_plan(meeting_plan(), NO_TIME)

    assert types(refined) == [A.APPLY_LABELS, A.SEND_DRAFTED_REPLY]
    assert drafted_purpose(refined) is DraftPurpose.MEETING_ASK_TIMES
    assert refined.actions[-1].mode is ApprovalMode.APPROVAL


def test_other_actions_are_kept_in_order() -> None:
    refined = refine_meeting_plan(meeting_plan(urgent=True), COUNTER)

    assert types(refined) == [A.APPLY_LABELS, A.STAR, A.NOTIFY_MANAGER, A.SEND_DRAFTED_REPLY]


def test_a_plan_without_meeting_actions_is_unchanged() -> None:
    urgent_ack = build_plan(
        decision(primary_label="TASK", urgent=True),
        signals(sender_is_internal=True),
        PolicyConfig(),
    )

    for proposal in (FREE, COUNTER, NO_TIME):
        assert refine_meeting_plan(urgent_ack, proposal) == urgent_ack
    assert drafted_purpose(urgent_ack) is DraftPurpose.URGENT_ACK


def test_the_input_plan_is_not_modified() -> None:
    plan = meeting_plan()
    before = plan.model_copy(deep=True)

    refine_meeting_plan(plan, NO_TIME)

    assert plan == before
