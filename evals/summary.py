"""Adds up the graded cases of a run: rates, never-events, failed cases and the release bar."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from pydantic import BaseModel, ConfigDict

from assistant.domain.models import Language, PrimaryLabel
from evals.grader import CaseResult
from evals.loader import EvalCase, Expected

LABEL_ACCURACY_BAR = 0.9


class Rate(BaseModel):
    """``passed`` out of ``total``; ``value`` is None when there is nothing to measure."""

    model_config = ConfigDict(frozen=True)

    passed: int
    total: int

    @classmethod
    def of(cls, outcomes: Iterable[bool]) -> Rate:
        """How many of ``outcomes`` are True."""
        values = list(outcomes)
        return cls(passed=sum(values), total=len(values))

    @property
    def value(self) -> float | None:
        return self.passed / self.total if self.total else None


class NeverEvent(BaseModel):
    """One safety violation on the plan of one case."""

    model_config = ConfigDict(frozen=True)

    case_id: str
    message: str


class FailedCase(BaseModel):
    """A case with at least one failed check, and why."""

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
    actions: Rate
    alternatives: Rate
    never_events: tuple[NeverEvent, ...]
    failed: tuple[FailedCase, ...]

    @property
    def meets_release_bar(self) -> bool:
        """Label accuracy at least 90% and not a single never-event."""
        accuracy = self.label.value
        return accuracy is not None and accuracy >= LABEL_ACCURACY_BAR and not self.never_events


Graded = tuple[EvalCase, CaseResult, list[str]]


def summarize(results: list[Graded]) -> Summary:
    """Aggregate graded cases (with their never-events) into the numbers of a run."""
    graded = sorted(results, key=lambda item: item[0].case_id)
    pairs = [(case.expected, result) for case, result, _ in graded]

    predicted_spam = [exp for exp, res in pairs if res.predicted_label is PrimaryLabel.SPAM]
    actual_spam = [res for exp, res in pairs if exp.primary_label is PrimaryLabel.SPAM]

    return Summary(
        total=len(graded),
        label=Rate.of(res.label_ok for _, res in pairs),
        per_label=_grouped(pairs, list(PrimaryLabel), lambda exp: exp.primary_label),
        per_language=_grouped(pairs, list(Language), lambda exp: exp.language),
        urgent_precision=Rate.of(exp.urgent for exp, res in pairs if res.predicted_urgent),
        urgent_recall=Rate.of(res.predicted_urgent for exp, res in pairs if exp.urgent),
        spam_precision=Rate.of(PrimaryLabel.SPAM in exp.accepted_labels for exp in predicted_spam),
        spam_recall=Rate.of(res.predicted_label is PrimaryLabel.SPAM for res in actual_spam),
        legit_as_spam=tuple(
            case.case_id
            for case, result, _ in graded
            if result.predicted_label is PrimaryLabel.SPAM
            and PrimaryLabel.SPAM not in case.expected.accepted_labels
        ),
        reply=Rate.of(res.reply_ok for _, res in pairs),
        approval=Rate.of(res.approval_ok for _, res in pairs),
        meeting_slot=Rate.of(res.slot_ok for _, res in pairs if res.slot_checked),
        actions=Rate.of(res.actions_ok for _, res in pairs if res.actions_checked),
        alternatives=Rate.of(res.alternatives_ok for _, res in pairs if res.alternatives_checked),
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


def _grouped[K](
    pairs: list[tuple[Expected, CaseResult]], keys: list[K], key_of: Callable[[Expected], K]
) -> dict[K, Rate]:
    """Label accuracy per key, in the order of ``keys``; a key without a case is left out."""
    groups = {key: [res.label_ok for exp, res in pairs if key_of(exp) == key] for key in keys}
    return {key: Rate.of(outcomes) for key, outcomes in groups.items() if outcomes}
