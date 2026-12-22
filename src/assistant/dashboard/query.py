"""The email list's query parameters: a page number and two filters.

Values are checked against the enums and refused otherwise; a refusal never echoes the
value it refused. Links back to the list are built here, so a page link always reads
back as the query it came from.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from urllib.parse import urlencode

from assistant.domain.models import URGENT_LABEL, AuditEntry, Outcome, PrimaryLabel
from assistant.monitoring.totals import is_urgent, primary_label

PAGE_SIZE = 50
# The deepest page: keeps the store offset and a filtered scan bounded.
MAX_PAGE = 10_000

URGENT_FILTER = URGENT_LABEL
LABEL_FILTERS: tuple[str, ...] = (*(label.value for label in PrimaryLabel), URGENT_FILTER)

_WHOLE_NUMBER = re.compile(r"[0-9]{1,6}")
_OUTCOMES = {outcome.value: outcome for outcome in Outcome}


class InvalidQuery(ValueError):
    """A query parameter outside its allowed values. The message names the allowed ones."""

    def __init__(self, parameter: str, message: str) -> None:
        super().__init__(message)
        self.parameter = parameter


@dataclass(frozen=True)
class ListQuery:
    """One page of the email list; both filters apply together."""

    page: int = 1
    outcome: Outcome | None = None
    label: str | None = None  # one of LABEL_FILTERS

    @property
    def unfiltered(self) -> bool:
        return self.outcome is None and self.label is None

    def matches(self, entry: AuditEntry) -> bool:
        if self.outcome is not None and entry.outcome is not self.outcome:
            return False
        if self.label is None:
            return True
        if self.label == URGENT_FILTER:
            return is_urgent(entry)
        label = primary_label(entry)
        return label is not None and label.value == self.label

    def with_outcome(self, outcome: Outcome | None) -> ListQuery:
        """The first page of the list with this outcome filter and the same label filter."""
        return replace(self, page=1, outcome=outcome)

    def with_label(self, label: str | None) -> ListQuery:
        """The first page of the list with this label filter and the same outcome filter."""
        return replace(self, page=1, label=label)

    def href(self, *, page: int | None = None) -> str:
        """The list's path for this query, on ``page`` if given."""
        number = self.page if page is None else page
        params: list[tuple[str, str]] = []
        if number != 1:
            params.append(("page", str(number)))
        if self.outcome is not None:
            params.append(("outcome", self.outcome.value))
        if self.label is not None:
            params.append(("label", self.label))
        return "/emails" + (f"?{urlencode(params)}" if params else "")


def parse_list_query(params: Mapping[str, str]) -> ListQuery:
    """Read ``page``, ``outcome`` and ``label``; an empty value counts as absent."""
    return ListQuery(
        page=_page(params.get("page") or None),
        outcome=_outcome(params.get("outcome") or None),
        label=_label(params.get("label") or None),
    )


def _page(raw: str | None) -> int:
    if raw is None:
        return 1
    if _WHOLE_NUMBER.fullmatch(raw) is None or not 1 <= int(raw) <= MAX_PAGE:
        raise InvalidQuery("page", f"page must be a whole number from 1 to {MAX_PAGE}.")
    return int(raw)


def _outcome(raw: str | None) -> Outcome | None:
    if raw is None:
        return None
    if raw not in _OUTCOMES:
        raise InvalidQuery("outcome", "outcome must be one of: " + ", ".join(_OUTCOMES) + ".")
    return _OUTCOMES[raw]


def _label(raw: str | None) -> str | None:
    if raw is None:
        return None
    if raw not in LABEL_FILTERS:
        raise InvalidQuery("label", "label must be one of: " + ", ".join(LABEL_FILTERS) + ".")
    return raw
