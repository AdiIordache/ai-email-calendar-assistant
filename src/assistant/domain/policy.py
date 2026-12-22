"""Policy: the actions to take for a decision, each either automatic or approval-gated.

This is where the safety rules live in code: spam gets nothing but the move to Spam, a
reply to the sender is automatic only when the configuration allows it and no guardrail
objects, and every calendar write or model-written reply waits for the manager.
"""

from __future__ import annotations

from assistant.config import PolicyConfig, SendMode
from assistant.domain.guardrails import DMARC_FAIL, RATE_LIMITED, SUSPICIOUS_LINK
from assistant.domain.models import (
    FINANCE_LABEL,
    NEEDS_REVIEW_LABEL,
    SYS_INBOX,
    SYS_SPAM,
    SYS_STARRED,
    URGENT_LABEL,
    Action,
    ActionPlan,
    ActionType,
    ApprovalMode,
    Decision,
    DraftPurpose,
    PrimaryLabel,
    ReplyKind,
    Signals,
    SlotProposal,
    SlotStatus,
    TemplateId,
)

# The security reasons that put the whole message up for review. A Reply-To on another domain
# is not one of them: it is routine for newsletters, so it only blocks replies.
_REVIEW_REASONS = frozenset({SUSPICIOUS_LINK, DMARC_FAIL})

_REFINED_PURPOSE = {
    SlotStatus.COUNTER_PROPOSAL: DraftPurpose.MEETING_COUNTER,
    SlotStatus.NO_VALID_TIME: DraftPurpose.MEETING_ASK_TIMES,
}


def build_plan(decision: Decision, signals: Signals, config: PolicyConfig) -> ActionPlan:
    """The actions for one message, in execution order."""
    if decision.primary_label is PrimaryLabel.SPAM:
        move = Action(
            type=ActionType.MOVE_TO_SPAM, add_labels=[SYS_SPAM], remove_labels=[SYS_INBOX]
        )
        return ActionPlan(actions=[move])

    gated = _gated_actions(decision, signals)
    # The rate limit only throttles automatic replies; every other reason means the
    # sender gets no reply at all, not even an approved one.
    hand_off = bool(gated) and any(r != RATE_LIMITED for r in decision.block_reasons)
    if hand_off:
        gated = []
    drafted = any(action.type is ActionType.SEND_DRAFTED_REPLY for action in gated)
    template = None if drafted else _template_reply(decision, config)

    # A phishing signal on mail the model did not call spam: the model may have been
    # fooled, so the mail stays in the inbox, marked for review. Nothing is sent either,
    # because every block reason rules out both kinds of reply above.
    suspect = any(reason in _REVIEW_REASONS for reason in decision.block_reasons)
    needs_review = decision.needs_review or hand_off or suspect
    names = label_names(decision.model_copy(update={"needs_review": needs_review}))
    labels = [config.label_prefix + name for name in names]
    actions = [Action(type=ActionType.APPLY_LABELS, add_labels=labels)]
    if decision.urgent:
        actions.append(Action(type=ActionType.STAR, add_labels=[SYS_STARRED]))
        if causes_notice(signals):
            actions.append(Action(type=ActionType.NOTIFY_MANAGER))
    if template is not None:
        actions.append(template)
    # Urgent mail and mail the manager has to review stay in the inbox where they are seen.
    if _archives(decision) and not decision.urgent and not needs_review:
        actions.append(Action(type=ActionType.ARCHIVE, remove_labels=[SYS_INBOX]))
    actions.extend(gated)
    return ActionPlan(actions=actions)


def refine_meeting_plan(plan: ActionPlan, proposal: SlotProposal) -> ActionPlan:
    """A new plan whose meeting actions match what the calendar check found.

    Without a usable free slot nothing is booked; the drafted reply instead offers other
    times or asks the sender for some.
    """
    purpose = _REFINED_PURPOSE.get(proposal.status)
    if purpose is None:
        return plan.model_copy(deep=True)
    actions: list[Action] = []
    for action in plan.actions:
        if action.type is ActionType.CREATE_CALENDAR_EVENT:
            continue
        confirms = action.draft_purpose is DraftPurpose.MEETING_CONFIRM
        update = {"draft_purpose": purpose} if confirms else {}
        actions.append(action.model_copy(update=update, deep=True))
    return ActionPlan(actions=actions)


def causes_notice(signals: Signals) -> bool:
    """Whether urgent mail is worth a notification to the manager.

    Mail from a machine outside is not: a bounce or an automatic answer to the notification
    itself would cause the next one. Internal machines (proven by DMARC) are: they send
    alerts the manager must hear about.
    """
    automatic = signals.is_bulk or signals.is_auto_submitted or signals.sender_is_noreply
    return signals.sender_is_internal or not automatic


def label_names(decision: Decision) -> list[str]:
    """The user label names for a non-spam decision, without the configured prefix."""
    names = [decision.primary_label.value]
    if decision.urgent:
        names.append(URGENT_LABEL)
    if decision.needs_review:
        names.append(NEEDS_REVIEW_LABEL)
    if decision.primary_label is PrimaryLabel.INFO_ONLY and decision.is_financial_document:
        names.append(FINANCE_LABEL)
    return names


def _gated_actions(decision: Decision, signals: Signals) -> list[Action]:
    if decision.primary_label is PrimaryLabel.MEETING_REQUEST:
        return [
            Action(type=ActionType.CREATE_CALENDAR_EVENT, mode=ApprovalMode.APPROVAL),
            _drafted_reply(DraftPurpose.MEETING_CONFIRM),
        ]
    if decision.urgent and signals.sender_is_internal:
        return [_drafted_reply(DraftPurpose.URGENT_ACK)]
    return []


def _drafted_reply(purpose: DraftPurpose) -> Action:
    return Action(
        type=ActionType.SEND_DRAFTED_REPLY, mode=ApprovalMode.APPROVAL, draft_purpose=purpose
    )


def _template_reply(decision: Decision, config: PolicyConfig) -> Action | None:
    template = _template_for(decision)
    if template is None:
        return None
    if decision.replies_blocked or decision.block_reasons or decision.needs_review:
        return None
    mode = (
        config.sales_decline_mode
        if template is TemplateId.SALES_DECLINE
        else config.auto_reply_mode
    )
    if mode is SendMode.OFF:
        return None
    gated = mode is SendMode.APPROVAL or config.require_approval_for_all_sends
    return Action(
        type=ActionType.SEND_TEMPLATE_REPLY,
        mode=ApprovalMode.APPROVAL if gated else ApprovalMode.AUTO,
        template=template,
    )


def _template_for(decision: Decision) -> TemplateId | None:
    match decision.primary_label:
        case PrimaryLabel.SALES_OUTREACH:
            return TemplateId.SALES_DECLINE
        case PrimaryLabel.MARKETING if decision.reply_kind is ReplyKind.ACKNOWLEDGE:
            return TemplateId.ACKNOWLEDGE
        case PrimaryLabel.INFO_ONLY if decision.reply_kind is ReplyKind.THANK_YOU:
            return TemplateId.THANK_YOU
        case _:
            return None


def _archives(decision: Decision) -> bool:
    match decision.primary_label:
        case PrimaryLabel.MARKETING | PrimaryLabel.SALES_OUTREACH:
            return True
        case PrimaryLabel.INFO_ONLY:
            return decision.is_financial_document
        case _:
            return False
