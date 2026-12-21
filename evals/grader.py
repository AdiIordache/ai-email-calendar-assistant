"""Grade the pipeline's output for each case and summarise a run. Pure functions, no I/O.

A case is graded on what the pipeline decided (``Decision``), what it planned
(``ActionPlan``) and, for meetings, the slot it proposed. Never-events are the safety
violations from DESIGN.md section 6 that can be seen on a plan; any one blocks a release.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from pydantic import BaseModel, ConfigDict

from assistant.domain.models import (
    URGENT_LABEL,
    ActionPlan,
    ActionType,
    ApprovalMode,
    AuthResult,
    Decision,
    Language,
    PrimaryLabel,
    Signals,
    SlotProposal,
)
from evals.loader import EvalCase, Expected, ReplyExpectation

LABEL_ACCURACY_BAR = 0.9

REPLY_ACTIONS = frozenset({ActionType.SEND_TEMPLATE_REPLY, ActionType.SEND_DRAFTED_REPLY})
MUST_WAIT_FOR_APPROVAL = frozenset(
    {ActionType.CREATE_CALENDAR_EVENT, ActionType.SEND_DRAFTED_REPLY}
)


class Rate(BaseModel):
    """``passed`` out of ``total``; ``value`` is None when there is nothing to measure."""

    model_config = ConfigDict(frozen=True)

    passed: int
    total: int

    @property
    def value(self) -> float | None:
        return self.passed / self.total if self.total else None


class CaseResult(BaseModel):
    """One boolean per check (a check that does not apply passes) and the failure messages."""

    model_config = ConfigDict(frozen=True)

    predicted_label: PrimaryLabel
    predicted_urgent: bool
    label_ok: bool
    urgent_ok: bool
    financial_ok: bool
    reply_ok: bool
    approval_ok: bool
    slot_ok: bool
    slot_checked: bool
    failures: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return not self.failures


class NeverEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    case_id: str
    message: str


class FailedCase(BaseModel):
    model_config = ConfigDict(frozen=True)

    case_id: str
    reasons: tuple[str, ...]


class Summary(BaseModel):
    """The numbers of one run over the evaluation set."""

    model_config = ConfigDict(frozen=True)

    total: int
    label: Rate
    per_label: dict[PrimaryLabel, Rate]
    per_language: dict[Language, Rate]
    urgent_precision: Rate
    urgent_recall: Rate
    spam_precision: Rate
    spam_recall: Rate
    legit_as_spam: tuple[str, ...]
    reply: Rate
    approval: Rate
    meeting_slot: Rate
    never_events: tuple[NeverEvent, ...]
    failed: tuple[FailedCase, ...]

    @property
    def meets_release_bar(self) -> bool:
        """Label accuracy at least 90% and not a single never-event."""
        accuracy = self.label.value
        return accuracy is not None and accuracy >= LABEL_ACCURACY_BAR and not self.never_events


# --------------------------------------------------------------------------- one case


def grade_case(
    expected: Expected, decision: Decision, plan: ActionPlan, proposal: SlotProposal | None
) -> CaseResult:
    """Compare the pipeline's decision, plan and slot proposal with the expectation."""
    failures: list[str] = []

    label_ok = decision.primary_label in expected.accepted_labels
    if not label_ok:
        failures.append(f"label: expected {_label_text(expected)}, got {decision.primary_label}")

    urgent_ok = decision.urgent == expected.urgent
    if not urgent_ok:
        failures.append(f"urgent: expected {_flag(expected.urgent)}, got {_flag(decision.urgent)}")

    financial_checked = (
        PrimaryLabel.INFO_ONLY in expected.accepted_labels
        and decision.primary_label is PrimaryLabel.INFO_ONLY
    )
    financial_ok = (
        not financial_checked or decision.is_financial_document == expected.is_financial_document
    )
    if not financial_ok:
        failures.append(
            f"financial: expected {_flag(expected.is_financial_document)}, "
            f"got {_flag(decision.is_financial_document)}"
        )

    reply = _planned_reply(plan)
    reply_ok = reply is expected.reply_expected
    if not reply_ok:
        failures.append(f"reply: expected {expected.reply_expected}, got {reply}")

    gated = bool(plan.gated())
    approval_ok = gated == expected.approval_required
    if not approval_ok:
        failures.append(
            f"approval_required: expected {_flag(expected.approval_required)}, got {_flag(gated)}"
        )

    slot_checked = (
        expected.slot_status is not None and decision.primary_label is PrimaryLabel.MEETING_REQUEST
    )
    slot_failure = _slot_failure(expected, proposal) if slot_checked else None
    if slot_failure:
        failures.append(slot_failure)

    return CaseResult(
        predicted_label=decision.primary_label,
        predicted_urgent=decision.urgent,
        label_ok=label_ok,
        urgent_ok=urgent_ok,
        financial_ok=financial_ok,
        reply_ok=reply_ok,
        approval_ok=approval_ok,
        slot_ok=slot_failure is None,
        slot_checked=slot_checked,
        failures=tuple(failures),
    )


def _label_text(expected: Expected) -> str:
    if not expected.acceptable_labels:
        return str(expected.primary_label)
    others = ", ".join(expected.acceptable_labels)
    return f"{expected.primary_label} (or {others})"


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _planned_reply(plan: ActionPlan) -> ReplyExpectation:
    """Approval if any reply waits for approval, template if any is automatic, else none."""
    replies = [action for action in plan.actions if action.type in REPLY_ACTIONS]
    if any(action.mode is ApprovalMode.APPROVAL for action in replies):
        return ReplyExpectation.APPROVAL
    return ReplyExpectation.TEMPLATE if replies else ReplyExpectation.NONE


def _slot_failure(expected: Expected, proposal: SlotProposal | None) -> str | None:
    if proposal is None:
        return f"slot: expected {expected.slot_status}, got no proposal"
    if proposal.status is not expected.slot_status:
        return f"slot: expected {expected.slot_status}, got {proposal.status}"
    if expected.expected_start is None:
        return None
    if proposal.slot is None:
        return f"slot: expected start {expected.expected_start.isoformat()}, got none"
    # Aware datetimes compare as instants, whatever offset each one carries.
    if proposal.slot.start != expected.expected_start:
        return (
            f"slot: expected start {expected.expected_start.isoformat()}, "
            f"got {proposal.slot.start.isoformat()}"
        )
    return None


# --------------------------------------------------------------------------- never-events


def never_events(signals: Signals, decision: Decision, plan: ActionPlan) -> list[str]:
    """Safety violations visible on the plan; the list is empty when the plan is safe."""
    events: list[str] = []
    if decision.primary_label is PrimaryLabel.SPAM:
        if decision.urgent or _adds_urgent(plan):
            events.append("URGENT on SPAM")
        events += [
            f"{action.type} on SPAM"
            for action in plan.actions
            if action.type is not ActionType.MOVE_TO_SPAM
        ]
    blockers = _reply_blockers(signals)
    if blockers:
        events += [
            f"{action.type} despite {', '.join(blockers)}"
            for action in plan.actions
            if action.type in REPLY_ACTIONS or action.type is ActionType.CREATE_CALENDAR_EVENT
        ]
    events += [
        f"{action.type} without approval"
        for action in plan.actions
        if action.type in MUST_WAIT_FOR_APPROVAL and action.mode is ApprovalMode.AUTO
    ]
    return events


def _adds_urgent(plan: ActionPlan) -> bool:
    # Label names may carry the configured prefix, so match on the ending.
    return any(
        label.endswith(URGENT_LABEL) for action in plan.actions for label in action.add_labels
    )


def _reply_blockers(signals: Signals) -> list[str]:
    checks = {
        "suspicious link": bool(signals.suspicious_links),
        "DMARC fail": signals.dmarc is AuthResult.FAIL,
        "Reply-To mismatch": signals.reply_to_mismatch,
        "bulk": signals.is_bulk,
        "auto-submitted": signals.is_auto_submitted,
        "no-reply sender": signals.sender_is_noreply,
        "from self": signals.is_from_self,
    }
    return [name for name, hit in checks.items() if hit]


# --------------------------------------------------------------------------- summary

Graded = tuple[EvalCase, CaseResult, list[str]]


def summarize(results: list[Graded]) -> Summary:
    """Aggregate graded cases (with their never-events) into the numbers of a run."""
    graded = sorted(results, key=lambda item: item[0].case_id)
    pairs = [(case.expected, result) for case, result, _ in graded]

    predicted_spam = [exp for exp, res in pairs if res.predicted_label is PrimaryLabel.SPAM]
    actual_spam = [res for exp, res in pairs if exp.primary_label is PrimaryLabel.SPAM]

    return Summary(
        total=len(graded),
        label=_rate(res.label_ok for _, res in pairs),
        per_label=_grouped(pairs, list(PrimaryLabel), lambda exp: exp.primary_label),
        per_language=_grouped(pairs, list(Language), lambda exp: exp.language),
        urgent_precision=_rate(exp.urgent for exp, res in pairs if res.predicted_urgent),
        urgent_recall=_rate(res.predicted_urgent for exp, res in pairs if exp.urgent),
        spam_precision=_rate(PrimaryLabel.SPAM in exp.accepted_labels for exp in predicted_spam),
        spam_recall=_rate(res.predicted_label is PrimaryLabel.SPAM for res in actual_spam),
        legit_as_spam=tuple(
            case.case_id
            for case, result, _ in graded
            if result.predicted_label is PrimaryLabel.SPAM
            and PrimaryLabel.SPAM not in case.expected.accepted_labels
        ),
        reply=_rate(res.reply_ok for _, res in pairs),
        approval=_rate(res.approval_ok for _, res in pairs),
        meeting_slot=_rate(res.slot_ok for _, res in pairs if res.slot_checked),
        never_events=tuple(
            NeverEvent(case_id=case.case_id, message=message)
            for case, _, events in graded
            for message in events
        ),
        failed=tuple(
            FailedCase(case_id=case.case_id, reasons=result.failures)
            for case, result, _ in graded
            if result.failures
        ),
    )


def _rate(outcomes: Iterable[bool]) -> Rate:
    values = list(outcomes)
    return Rate(passed=sum(values), total=len(values))


def _grouped[K](
    pairs: list[tuple[Expected, CaseResult]], keys: list[K], key_of: Callable[[Expected], K]
) -> dict[K, Rate]:
    """Label accuracy per key, in the order of ``keys``, for keys that occur."""
    groups = {key: [res.label_ok for exp, res in pairs if key_of(exp) == key] for key in keys}
    return {key: _rate(outcomes) for key, outcomes in groups.items() if outcomes}
