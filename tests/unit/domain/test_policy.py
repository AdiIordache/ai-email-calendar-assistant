"""Policy: the action plan for each decision, with examples per scenario."""

from __future__ import annotations

from typing import Any

import pytest

from assistant.config import PolicyConfig, SendMode
from assistant.domain.guardrails import BULK, DMARC_FAIL, RATE_LIMITED, SPAM
from assistant.domain.models import (
    Action,
    ActionPlan,
    ActionType,
    ApprovalMode,
    DraftPurpose,
    TemplateId,
)
from assistant.domain.policy import build_plan

from .builders import decision, signals

A = ActionType
INTERNAL = signals(sender_is_internal=True)
EXTERNAL = signals()


def plan_for(
    config: PolicyConfig | None = None, internal: bool = False, **fields: Any
) -> ActionPlan:
    return build_plan(
        decision(**fields), INTERNAL if internal else EXTERNAL, config or PolicyConfig()
    )


def types(plan: ActionPlan) -> list[ActionType]:
    return [action.type for action in plan.actions]


def only(plan: ActionPlan, action_type: ActionType) -> Action:
    matches = [action for action in plan.actions if action.type is action_type]
    assert len(matches) == 1
    return matches[0]


def labels(plan: ActionPlan) -> list[str]:
    return only(plan, A.APPLY_LABELS).add_labels


# --------------------------------------------------------------------------- spam


def test_spam_only_moves_the_message_to_spam() -> None:
    plan = plan_for(
        primary_label="SPAM",
        urgent=True,
        is_financial_document=True,
        reply_kind="acknowledge",
        needs_review=True,
        replies_blocked=True,
        block_reasons=[SPAM],
    )

    assert plan.actions == [
        Action(
            type=A.MOVE_TO_SPAM,
            mode=ApprovalMode.AUTO,
            add_labels=["SPAM"],
            remove_labels=["INBOX"],
        )
    ]


def test_spam_system_labels_are_never_prefixed() -> None:
    plan = plan_for(PolicyConfig(label_prefix="AI/"), primary_label="SPAM")

    assert only(plan, A.MOVE_TO_SPAM).add_labels == ["SPAM"]
    assert only(plan, A.MOVE_TO_SPAM).remove_labels == ["INBOX"]


# --------------------------------------------------------------------------- labels


def test_task_only_gets_its_label() -> None:
    plan = plan_for(primary_label="TASK")

    assert plan.actions == [Action(type=A.APPLY_LABELS, add_labels=["TASK"])]


def test_label_prefix_applies_to_user_labels_only() -> None:
    config = PolicyConfig(label_prefix="AI/")

    plan = plan_for(
        config,
        primary_label="INFO_ONLY",
        urgent=True,
        needs_review=True,
        is_financial_document=True,
    )

    assert labels(plan) == ["AI/INFO_ONLY", "AI/URGENT", "AI/NeedsReview", "AI/Finance"]
    assert only(plan, A.STAR).add_labels == ["STARRED"]


def test_finance_label_is_only_for_info_only() -> None:
    plan = plan_for(primary_label="TASK", is_financial_document=True)

    assert labels(plan) == ["TASK"]


# --------------------------------------------------------------------------- marketing


def test_marketing_is_archived() -> None:
    plan = plan_for(primary_label="MARKETING")

    assert types(plan) == [A.APPLY_LABELS, A.ARCHIVE]
    assert only(plan, A.ARCHIVE) == Action(type=A.ARCHIVE, remove_labels=["INBOX"])


def test_marketing_gets_an_acknowledgement_when_the_model_asks_for_one() -> None:
    plan = plan_for(primary_label="MARKETING", reply_kind="acknowledge")

    assert types(plan) == [A.APPLY_LABELS, A.SEND_TEMPLATE_REPLY, A.ARCHIVE]
    reply = only(plan, A.SEND_TEMPLATE_REPLY)
    assert reply.template is TemplateId.ACKNOWLEDGE
    assert reply.mode is ApprovalMode.AUTO


def test_marketing_gets_no_thank_you() -> None:
    plan = plan_for(primary_label="MARKETING", reply_kind="thank_you")

    assert A.SEND_TEMPLATE_REPLY not in types(plan)


# --------------------------------------------------------------------------- sales


def test_sales_outreach_is_declined_and_archived() -> None:
    plan = plan_for(primary_label="SALES_OUTREACH")

    assert types(plan) == [A.APPLY_LABELS, A.SEND_TEMPLATE_REPLY, A.ARCHIVE]
    assert only(plan, A.SEND_TEMPLATE_REPLY).template is TemplateId.SALES_DECLINE


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        (SendMode.AUTO, ApprovalMode.AUTO),
        (SendMode.APPROVAL, ApprovalMode.APPROVAL),
    ],
)
def test_sales_decline_mode_comes_from_config(mode: SendMode, expected: ApprovalMode) -> None:
    plan = plan_for(PolicyConfig(sales_decline_mode=mode), primary_label="SALES_OUTREACH")

    assert only(plan, A.SEND_TEMPLATE_REPLY).mode is expected


def test_sales_decline_can_be_switched_off() -> None:
    plan = plan_for(PolicyConfig(sales_decline_mode=SendMode.OFF), primary_label="SALES_OUTREACH")

    assert types(plan) == [A.APPLY_LABELS, A.ARCHIVE]


def test_auto_reply_mode_does_not_affect_the_sales_decline() -> None:
    plan = plan_for(PolicyConfig(auto_reply_mode=SendMode.OFF), primary_label="SALES_OUTREACH")

    assert only(plan, A.SEND_TEMPLATE_REPLY).template is TemplateId.SALES_DECLINE


def test_require_approval_for_all_sends_gates_template_replies() -> None:
    config = PolicyConfig(require_approval_for_all_sends=True)

    plan = plan_for(config, primary_label="SALES_OUTREACH")

    assert only(plan, A.SEND_TEMPLATE_REPLY).mode is ApprovalMode.APPROVAL


# --------------------------------------------------------------------------- info only


def test_info_only_stays_in_the_inbox() -> None:
    plan = plan_for(primary_label="INFO_ONLY")

    assert types(plan) == [A.APPLY_LABELS]


def test_financial_info_only_gets_finance_and_is_archived() -> None:
    plan = plan_for(primary_label="INFO_ONLY", is_financial_document=True)

    assert labels(plan) == ["INFO_ONLY", "Finance"]
    assert types(plan) == [A.APPLY_LABELS, A.ARCHIVE]


def test_info_only_gets_a_thank_you_when_the_model_asks_for_one() -> None:
    plan = plan_for(primary_label="INFO_ONLY", reply_kind="thank_you")

    assert only(plan, A.SEND_TEMPLATE_REPLY).template is TemplateId.THANK_YOU


def test_auto_reply_mode_off_suppresses_acknowledgements_and_thank_yous() -> None:
    config = PolicyConfig(auto_reply_mode=SendMode.OFF)

    thanks = plan_for(config, primary_label="INFO_ONLY", reply_kind="thank_you")
    ack = plan_for(config, primary_label="MARKETING", reply_kind="acknowledge")

    assert A.SEND_TEMPLATE_REPLY not in types(thanks)
    assert A.SEND_TEMPLATE_REPLY not in types(ack)


# --------------------------------------------------------------------------- blocks and review


def test_blocked_replies_suppress_the_template_but_not_the_archive() -> None:
    plan = plan_for(primary_label="SALES_OUTREACH", replies_blocked=True, block_reasons=[BULK])

    assert types(plan) == [A.APPLY_LABELS, A.ARCHIVE]


def test_rate_limit_suppresses_template_replies() -> None:
    plan = plan_for(
        primary_label="SALES_OUTREACH", replies_blocked=True, block_reasons=[RATE_LIMITED]
    )

    assert A.SEND_TEMPLATE_REPLY not in types(plan)


def test_needs_review_adds_the_label_and_keeps_the_mail_in_the_inbox() -> None:
    plan = plan_for(primary_label="SALES_OUTREACH", needs_review=True)

    assert labels(plan) == ["SALES_OUTREACH", "NeedsReview"]
    assert types(plan) == [A.APPLY_LABELS]


@pytest.mark.parametrize(
    "fields",
    [
        {"primary_label": "MARKETING"},
        {"primary_label": "MARKETING", "reply_kind": "acknowledge"},
        {"primary_label": "INFO_ONLY", "is_financial_document": True},
    ],
)
def test_mail_that_needs_review_is_never_archived(fields: dict[str, Any]) -> None:
    plan = plan_for(needs_review=True, **fields)

    assert types(plan) == [A.APPLY_LABELS]
    assert "NeedsReview" in labels(plan)


# --------------------------------------------------------------------------- meetings


def test_meeting_request_asks_approval_for_event_and_confirmation() -> None:
    plan = plan_for(primary_label="MEETING_REQUEST")

    assert plan.actions == [
        Action(type=A.APPLY_LABELS, add_labels=["MEETING_REQUEST"]),
        Action(type=A.CREATE_CALENDAR_EVENT, mode=ApprovalMode.APPROVAL),
        Action(
            type=A.SEND_DRAFTED_REPLY,
            mode=ApprovalMode.APPROVAL,
            draft_purpose=DraftPurpose.MEETING_CONFIRM,
        ),
    ]


def test_meeting_actions_are_kept_when_only_rate_limited() -> None:
    plan = plan_for(
        primary_label="MEETING_REQUEST", replies_blocked=True, block_reasons=[RATE_LIMITED]
    )

    assert types(plan) == [A.APPLY_LABELS, A.CREATE_CALENDAR_EVENT, A.SEND_DRAFTED_REPLY]


def test_meeting_actions_are_kept_when_needs_review() -> None:
    plan = plan_for(primary_label="MEETING_REQUEST", needs_review=True)

    assert labels(plan) == ["MEETING_REQUEST", "NeedsReview"]
    assert types(plan) == [A.APPLY_LABELS, A.CREATE_CALENDAR_EVENT, A.SEND_DRAFTED_REPLY]


def test_a_blocked_meeting_goes_to_the_manager_by_hand() -> None:
    plan = plan_for(
        primary_label="MEETING_REQUEST", replies_blocked=True, block_reasons=[DMARC_FAIL]
    )

    assert plan.actions == [
        Action(type=A.APPLY_LABELS, add_labels=["MEETING_REQUEST", "NeedsReview"])
    ]


def test_needs_review_is_added_once_when_also_dropping_gated_actions() -> None:
    plan = plan_for(
        primary_label="MEETING_REQUEST",
        needs_review=True,
        replies_blocked=True,
        block_reasons=[BULK],
    )

    assert labels(plan) == ["MEETING_REQUEST", "NeedsReview"]


# --------------------------------------------------------------------------- urgent


def test_urgent_from_an_external_sender_is_starred_and_notified() -> None:
    plan = plan_for(primary_label="TASK", urgent=True)

    assert plan.actions == [
        Action(type=A.APPLY_LABELS, add_labels=["TASK", "URGENT"]),
        Action(type=A.STAR, add_labels=["STARRED"]),
        Action(type=A.NOTIFY_MANAGER),
    ]


def test_urgent_from_an_internal_sender_also_drafts_an_acknowledgement() -> None:
    plan = plan_for(primary_label="TASK", urgent=True, internal=True)

    assert types(plan) == [A.APPLY_LABELS, A.STAR, A.NOTIFY_MANAGER, A.SEND_DRAFTED_REPLY]
    reply = only(plan, A.SEND_DRAFTED_REPLY)
    assert reply.mode is ApprovalMode.APPROVAL
    assert reply.draft_purpose is DraftPurpose.URGENT_ACK


def test_urgent_internal_meeting_keeps_the_meeting_confirmation_only() -> None:
    plan = plan_for(primary_label="MEETING_REQUEST", urgent=True, internal=True)

    assert types(plan) == [
        A.APPLY_LABELS,
        A.STAR,
        A.NOTIFY_MANAGER,
        A.CREATE_CALENDAR_EVENT,
        A.SEND_DRAFTED_REPLY,
    ]
    assert only(plan, A.SEND_DRAFTED_REPLY).draft_purpose is DraftPurpose.MEETING_CONFIRM


def test_urgent_internal_drafted_reply_wins_over_a_template_reply() -> None:
    plan = plan_for(primary_label="INFO_ONLY", reply_kind="thank_you", urgent=True, internal=True)

    assert A.SEND_TEMPLATE_REPLY not in types(plan)
    assert only(plan, A.SEND_DRAFTED_REPLY).draft_purpose is DraftPurpose.URGENT_ACK


def test_urgent_messages_are_never_archived() -> None:
    marketing = plan_for(primary_label="MARKETING", urgent=True)
    invoice = plan_for(primary_label="INFO_ONLY", is_financial_document=True, urgent=True)

    assert A.ARCHIVE not in types(marketing)
    assert A.ARCHIVE not in types(invoice)
    assert labels(invoice) == ["INFO_ONLY", "URGENT", "Finance"]


def test_urgent_template_reply_comes_after_star_and_notify() -> None:
    plan = plan_for(primary_label="SALES_OUTREACH", urgent=True)

    assert types(plan) == [A.APPLY_LABELS, A.STAR, A.NOTIFY_MANAGER, A.SEND_TEMPLATE_REPLY]


def test_blocked_urgent_internal_message_still_notifies_but_drafts_nothing() -> None:
    plan = plan_for(
        primary_label="TASK",
        urgent=True,
        internal=True,
        replies_blocked=True,
        block_reasons=[DMARC_FAIL],
    )

    assert types(plan) == [A.APPLY_LABELS, A.STAR, A.NOTIFY_MANAGER]
    assert labels(plan) == ["TASK", "URGENT", "NeedsReview"]


@pytest.mark.parametrize("fact", ["is_bulk", "is_auto_submitted", "sender_is_noreply"])
def test_outside_automatic_mail_is_starred_but_causes_no_notification(fact: str) -> None:
    urgent = decision(primary_label="TASK", urgent=True)
    plan = build_plan(urgent, signals(**{fact: True}), PolicyConfig())

    assert types(plan) == [A.APPLY_LABELS, A.STAR]
    assert labels(plan) == ["TASK", "URGENT"]


@pytest.mark.parametrize("fact", ["is_bulk", "is_auto_submitted", "sender_is_noreply"])
def test_internal_automatic_mail_notifies(fact: str) -> None:
    """Our own monitoring: an alert is what the manager must hear about."""
    urgent = decision(primary_label="TASK", urgent=True)
    plan = build_plan(urgent, signals(sender_is_internal=True, **{fact: True}), PolicyConfig())

    assert A.NOTIFY_MANAGER in types(plan)
