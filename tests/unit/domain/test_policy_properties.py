"""Policy invariants over every combination of label, urgency, flags, block reasons and config."""

from __future__ import annotations

from hypothesis import given, settings

from assistant.config import PolicyConfig
from assistant.domain.guardrails import RATE_LIMITED
from assistant.domain.models import (
    NEEDS_REVIEW_LABEL,
    SYS_INBOX,
    SYS_SPAM,
    SYS_STARRED,
    ActionPlan,
    ActionType,
    ApprovalMode,
    Decision,
    PrimaryLabel,
    Signals,
)
from assistant.domain.policy import build_plan

from .strategies import decisions, policy_configs, signal_sets

A = ActionType
SYSTEM_LABELS = {SYS_INBOX, SYS_SPAM, SYS_STARRED}
GATED = {A.CREATE_CALENDAR_EVENT, A.SEND_DRAFTED_REPLY}
REPLIES = {A.SEND_TEMPLATE_REPLY, A.SEND_DRAFTED_REPLY}
ORDER = [
    A.APPLY_LABELS,
    A.STAR,
    A.NOTIFY_MANAGER,
    A.SEND_TEMPLATE_REPLY,
    A.ARCHIVE,
    A.CREATE_CALENDAR_EVENT,
    A.SEND_DRAFTED_REPLY,
]

every_case = settings(max_examples=600, deadline=None)


def types(plan: ActionPlan) -> list[ActionType]:
    return [action.type for action in plan.actions]


@every_case
@given(decisions(), signal_sets(), policy_configs())
def test_spam_plans_only_move_to_spam(
    decision: Decision, signals: Signals, config: PolicyConfig
) -> None:
    plan = build_plan(decision, signals, config)

    if decision.primary_label is PrimaryLabel.SPAM:
        assert types(plan) == [A.MOVE_TO_SPAM]
        assert plan.actions[0].mode is ApprovalMode.AUTO
    else:
        assert A.MOVE_TO_SPAM not in types(plan)


@every_case
@given(decisions(), signal_sets(), policy_configs())
def test_no_template_reply_when_blocked_or_needing_review(
    decision: Decision, signals: Signals, config: PolicyConfig
) -> None:
    plan = build_plan(decision, signals, config)

    if decision.replies_blocked or decision.needs_review:
        assert A.SEND_TEMPLATE_REPLY not in types(plan)


@every_case
@given(decisions(), signal_sets(), policy_configs())
def test_gated_actions_always_need_approval_and_respect_blocks(
    decision: Decision, signals: Signals, config: PolicyConfig
) -> None:
    plan = build_plan(decision, signals, config)
    gated = [action for action in plan.actions if action.type in GATED]

    assert all(action.mode is ApprovalMode.APPROVAL for action in gated)
    if any(reason != RATE_LIMITED for reason in decision.block_reasons):
        assert gated == []


@every_case
@given(decisions(), signal_sets(), policy_configs())
def test_require_approval_for_all_sends_means_no_automatic_reply(
    decision: Decision, signals: Signals, config: PolicyConfig
) -> None:
    plan = build_plan(decision, signals, config)

    if config.require_approval_for_all_sends:
        replies = [action for action in plan.actions if action.type in REPLIES]
        assert all(action.mode is ApprovalMode.APPROVAL for action in replies)


@every_case
@given(decisions(), signal_sets(), policy_configs())
def test_urgent_label_never_appears_with_spam(
    decision: Decision, signals: Signals, config: PolicyConfig
) -> None:
    plan = build_plan(decision, signals, config)
    applied = [label for action in plan.actions for label in action.add_labels]

    if decision.primary_label is PrimaryLabel.SPAM:
        assert all("URGENT" not in label for label in applied)


@every_case
@given(decisions(), signal_sets(), policy_configs())
def test_urgent_plans_never_archive(
    decision: Decision, signals: Signals, config: PolicyConfig
) -> None:
    plan = build_plan(decision, signals, config)

    if decision.urgent:
        assert A.ARCHIVE not in types(plan)


@every_case
@given(decisions(), signal_sets(), policy_configs())
def test_mail_that_needs_review_stays_in_the_inbox(
    decision: Decision, signals: Signals, config: PolicyConfig
) -> None:
    plan = build_plan(decision, signals, config)
    review_label = config.label_prefix + NEEDS_REVIEW_LABEL
    flagged = any(review_label in action.add_labels for action in plan.actions)

    if decision.needs_review or flagged:
        assert A.ARCHIVE not in types(plan)
        assert A.MOVE_TO_SPAM in types(plan) or flagged


@every_case
@given(decisions(), signal_sets(), policy_configs())
def test_at_most_one_reply_to_the_sender(
    decision: Decision, signals: Signals, config: PolicyConfig
) -> None:
    plan = build_plan(decision, signals, config)

    assert sum(action.type in REPLIES for action in plan.actions) <= 1


@every_case
@given(decisions(), signal_sets(), policy_configs())
def test_actions_follow_the_fixed_order_without_duplicates(
    decision: Decision, signals: Signals, config: PolicyConfig
) -> None:
    plan = build_plan(decision, signals, config)

    if decision.primary_label is not PrimaryLabel.SPAM:
        planned = types(plan)
        assert planned == [action for action in ORDER if action in planned]
        assert planned[0] is A.APPLY_LABELS


@every_case
@given(decisions(), signal_sets(), policy_configs())
def test_user_labels_are_prefixed_and_system_labels_are_not(
    decision: Decision, signals: Signals, config: PolicyConfig
) -> None:
    plan = build_plan(decision, signals, config)

    for action in plan.actions:
        for label in action.add_labels + action.remove_labels:
            if action.type is A.APPLY_LABELS:
                assert label.startswith(config.label_prefix)
                assert label.removeprefix(config.label_prefix) not in SYSTEM_LABELS
            else:
                assert label in SYSTEM_LABELS
