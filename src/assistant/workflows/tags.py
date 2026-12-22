"""The outcome of a run as Temporal search attributes, to find and count runs by.

Every agent that shares a Temporal server can use the same four names. Search attributes are stored
unencrypted, so a value is a member of a fixed enum or a bool, never text from an email.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from temporalio.common import (
    SearchAttributeKey,
    SearchAttributePair,
    SearchAttributeUpdate,
    TypedSearchAttributes,
)

from assistant.domain.models import ApprovalStatus, Outcome, PrimaryLabel

CATEGORY = SearchAttributeKey.for_keyword("AgentCategory")
OUTCOME = SearchAttributeKey.for_keyword("AgentOutcome")
APPROVAL = SearchAttributeKey.for_keyword("AgentApproval")
URGENT = SearchAttributeKey.for_bool("AgentUrgent")

# The one list of names and types. ``deploy/temporal/create-namespace.sh`` registers the same ones
# (a test compares them). With PostgreSQL a namespace holds at most 10 Keyword and 3 Bool
# attributes, shared by all agents in it.
ATTRIBUTES = {
    CATEGORY.name: "Keyword",
    OUTCOME.name: "Keyword",
    APPROVAL.name: "Keyword",
    URGENT.name: "Bool",
}

NONE = "none"
IN_PROGRESS = "in_progress"


@dataclass(frozen=True)
class RunTags:
    """What is known about a run. The defaults are those of a run that begins: they are set by
    whoever starts it, so that it can be found before its first step is done."""

    category: PrimaryLabel | None = None  # None: no label (yet)
    outcome: Outcome | None = None  # None: in progress
    approval: ApprovalStatus | None = None  # None: the manager was not asked
    urgent: bool = False

    def attributes(self) -> TypedSearchAttributes:
        """All four, for the start of a run."""
        return TypedSearchAttributes(
            [
                SearchAttributePair(CATEGORY, self._category()),
                SearchAttributePair(OUTCOME, self._outcome()),
                SearchAttributePair(APPROVAL, self._approval()),
                SearchAttributePair(URGENT, self.urgent),
            ]
        )

    def changes_since(self, before: RunTags) -> list[SearchAttributeUpdate[Any]]:
        """What to set again on a run that shows ``before``."""
        changes: list[SearchAttributeUpdate[Any]] = []
        if self.category != before.category:
            changes.append(CATEGORY.value_set(self._category()))
        if self.outcome != before.outcome:
            changes.append(OUTCOME.value_set(self._outcome()))
        if self.approval != before.approval:
            changes.append(APPROVAL.value_set(self._approval()))
        if self.urgent != before.urgent:
            changes.append(URGENT.value_set(self.urgent))
        return changes

    def _category(self) -> str:
        return self.category.value if self.category else NONE

    def _outcome(self) -> str:
        return self.outcome.value if self.outcome else IN_PROGRESS

    def _approval(self) -> str:
        return self.approval.value if self.approval else NONE
