"""The email list's query parameters: page and filters, validated against the enums."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlsplit

import pytest

from assistant.dashboard.query import (
    MAX_PAGE,
    URGENT_FILTER,
    InvalidQuery,
    ListQuery,
    parse_list_query,
)
from assistant.domain.models import URGENT_LABEL, Outcome, PrimaryLabel
from tests.unit.monitoring.builders import audit_entry


def test_no_parameters_mean_the_first_page_without_filters() -> None:
    assert parse_list_query({}) == ListQuery(page=1, outcome=None, label=None)


def test_empty_values_are_the_same_as_absent_ones() -> None:
    assert parse_list_query({"page": "", "outcome": "", "label": ""}) == ListQuery()


def test_page_outcome_and_label_are_read() -> None:
    query = parse_list_query({"page": "3", "outcome": "failed", "label": "MEETING_REQUEST"})
    assert query == ListQuery(page=3, outcome=Outcome.FAILED, label="MEETING_REQUEST")


def test_urgent_is_accepted_as_a_label_filter() -> None:
    assert parse_list_query({"label": URGENT_FILTER}).label == URGENT_FILTER


def test_unknown_parameters_are_ignored() -> None:
    assert parse_list_query({"sort": "x", "debug": "1"}) == ListQuery()


@pytest.mark.parametrize(
    "raw", ["0", "-1", "abc", "1.5", " 2", "+2", "\u0662", "1e3", str(MAX_PAGE + 1), "9" * 5000]
)
def test_a_page_that_is_not_a_whole_number_in_range_is_refused(raw: str) -> None:
    with pytest.raises(InvalidQuery) as caught:
        parse_list_query({"page": raw})
    assert caught.value.parameter == "page"
    assert str(caught.value) == _refusal({"page": "x"})  # the value is never echoed


def test_the_last_allowed_page_is_accepted() -> None:
    assert parse_list_query({"page": str(MAX_PAGE)}).page == MAX_PAGE


@pytest.mark.parametrize("raw", ["FAILED", "done", "<script>", "failed "])
def test_an_outcome_outside_the_enum_is_refused(raw: str) -> None:
    with pytest.raises(InvalidQuery) as caught:
        parse_list_query({"outcome": raw})
    assert caught.value.parameter == "outcome"
    assert str(caught.value) == _refusal({"outcome": "x"})


@pytest.mark.parametrize("raw", ["meeting_request", "Finance", "NeedsReview", "urgent", "\u202e"])
def test_a_label_outside_the_enum_is_refused(raw: str) -> None:
    with pytest.raises(InvalidQuery) as caught:
        parse_list_query({"label": raw})
    assert caught.value.parameter == "label"
    assert str(caught.value) == _refusal({"label": "x"})


def test_the_refusal_names_the_allowed_values() -> None:
    with pytest.raises(InvalidQuery) as caught:
        parse_list_query({"outcome": "x"})
    assert all(outcome.value in str(caught.value) for outcome in Outcome)


def test_matches_by_outcome() -> None:
    query = ListQuery(outcome=Outcome.FAILED)
    assert query.matches(audit_entry(outcome=Outcome.FAILED))
    assert not query.matches(audit_entry(outcome=Outcome.COMPLETED))


def test_matches_by_primary_label() -> None:
    query = ListQuery(label=PrimaryLabel.SPAM.value)
    assert query.matches(audit_entry(labels=["SPAM"]))
    assert not query.matches(audit_entry(labels=["TASK"]))


def test_matches_urgent_by_flag_or_label() -> None:
    query = ListQuery(label=URGENT_FILTER)
    assert query.matches(audit_entry(labels=["TASK"], urgent=True))
    assert query.matches(audit_entry(labels=["TASK", URGENT_LABEL]))
    assert not query.matches(audit_entry(labels=["TASK"]))


def test_both_filters_must_match() -> None:
    query = ListQuery(outcome=Outcome.COMPLETED, label="TASK")
    assert query.matches(audit_entry(labels=["TASK"], outcome=Outcome.COMPLETED))
    assert not query.matches(audit_entry(labels=["TASK"], outcome=Outcome.FAILED))
    assert not query.matches(audit_entry(labels=["SPAM"], outcome=Outcome.COMPLETED))


def test_without_filters_everything_matches() -> None:
    assert ListQuery().matches(audit_entry(labels=[]))
    assert ListQuery().unfiltered
    assert not ListQuery(label="TASK").unfiltered


def test_href_of_the_first_unfiltered_page_is_the_bare_list() -> None:
    assert ListQuery().href() == "/emails"


def test_href_keeps_the_filters_and_moves_to_another_page() -> None:
    query = ListQuery(page=2, outcome=Outcome.NEEDS_REVIEW, label=URGENT_FILTER)
    assert query.href() == "/emails?page=2&outcome=needs_review&label=URGENT"
    assert query.href(page=3) == "/emails?page=3&outcome=needs_review&label=URGENT"
    assert query.href(page=1) == "/emails?outcome=needs_review&label=URGENT"


def test_changing_one_filter_keeps_the_other_and_goes_back_to_the_first_page() -> None:
    query = ListQuery(page=4, outcome=Outcome.FAILED, label="TASK")
    assert query.with_outcome(None).href() == "/emails?label=TASK"
    assert query.with_label("SPAM").href() == "/emails?outcome=failed&label=SPAM"


@pytest.mark.parametrize(
    "query",
    [
        ListQuery(),
        ListQuery(page=7),
        ListQuery(outcome=Outcome.AWAITING_APPROVAL),
        ListQuery(page=2, label="SALES_OUTREACH"),
    ],
)
def test_href_reads_back_as_the_same_query(query: ListQuery) -> None:
    parts = urlsplit(query.href())
    assert parts.path == "/emails"
    assert parse_list_query(dict(parse_qsl(parts.query))) == query


def _refusal(params: dict[str, str]) -> str:
    with pytest.raises(InvalidQuery) as caught:
        parse_list_query(params)
    return str(caught.value)
