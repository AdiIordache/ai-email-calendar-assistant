"""The second stage: drafted replies, checked in code only."""

from __future__ import annotations

from pathlib import Path

import pytest

from assistant.domain.models import DraftPurpose, LLMRequest, ReplyDraft
from assistant.llm.prompts import DRAFT_SYSTEM_PROMPT
from assistant.ports import PermanentError, TransientError
from evals.report import render_run
from evals.runner import (
    MAX_DRAFT_CHARS,
    CaseRun,
    draft_problems,
    drafts_to_do,
    prepare,
    prepare_draft,
    run_all,
    run_draft,
    run_drafts,
)

from .runner_fakes import CONTEXT, SETTINGS, Reply, all_cases, case, cases, fake_llm, new_results

GOOD: Reply = {
    "subject": "Pilot scope",
    "body": "Hello,\n\nthat works.\n\nBest regards\nDana Weber",
}


async def _classified(*numbers: int) -> list[CaseRun]:
    return await run_all(cases(*numbers), await fake_llm(), SETTINGS, CONTEXT)


async def _drafted(reply: Reply, number: int = 1) -> CaseRun:
    (run,) = await _classified(number)
    llm = await fake_llm(draft=lambda request: reply)
    return await run_draft(case(number), run, llm, SETTINGS, CONTEXT)


async def test_the_planned_draft_is_noted_on_the_case() -> None:
    meeting, clash, pitch = await _classified(1, 2, 71)
    assert meeting.draft_purpose is DraftPurpose.MEETING_CONFIRM
    assert clash.draft_purpose is DraftPurpose.MEETING_COUNTER
    assert pitch.draft_purpose is None


async def test_the_draft_request_is_the_one_the_pipeline_sends() -> None:
    (run,) = await _classified(1)
    llm = await fake_llm(draft=lambda request: GOOD)
    await run_draft(case(1), run, llm, SETTINGS, CONTEXT)
    request = await prepare_draft(case(1), run, SETTINGS, CONTEXT)
    assert llm.drafts == [request]
    assert request.purpose == "draft"
    assert request.system == DRAFT_SYSTEM_PROMPT
    assert "Wednesday, 13 January 2027, 10:00-10:30 (Europe/Berlin)" in request.user


async def test_every_planned_draft_of_the_set_has_a_request() -> None:
    runs = await run_all(all_cases(), await fake_llm(), SETTINGS, CONTEXT)
    by_id = {item.case_id: item for item in all_cases()}
    todo = drafts_to_do(runs)
    assert len(todo) > 10
    for run in todo:
        assert run.draft_purpose is not None
        request = await prepare_draft(by_id[run.case_id], run, SETTINGS, CONTEXT)
        assert f"Purpose: {run.draft_purpose.name}" in request.user


async def test_a_good_draft_passes_and_the_grade_is_untouched() -> None:
    (before,) = await _classified(1)
    run = await _drafted(GOOD)
    assert run.draft is not None
    assert run.draft.passed
    assert run.draft.usage is not None
    assert run.model_copy(update={"draft": None}) == before


async def test_an_unusable_draft_is_recorded() -> None:
    run = await _drafted({"subject": "x"})
    assert run.draft is not None
    assert not run.draft.passed
    assert run.draft.error is not None
    assert "ReplyDraft" in run.draft.error
    assert run.draft.answer == '{"subject": "x"}'


@pytest.mark.parametrize(
    ("error", "again"), [(TransientError("429"), True), (PermanentError("no"), False)]
)
async def test_only_a_transient_failure_is_asked_again(error: Exception, again: bool) -> None:
    run = await _drafted(error)
    assert run.draft is not None
    assert not run.draft.passed
    assert drafts_to_do([run]) == ([run] if again else [])


async def test_drafts_already_written_or_not_planned_are_not_to_do() -> None:
    done = await _drafted(GOOD)
    planned, unplanned = await _classified(2, 71)
    assert drafts_to_do([done, planned, unplanned]) == [planned]


async def test_drafts_run_for_the_cases_that_need_them() -> None:
    items = cases(1, 2, 71)
    runs = await _classified(1, 2, 71)
    saved: list[CaseRun] = []
    llm = await fake_llm(draft=lambda request: GOOD)
    await run_drafts(items, runs, llm, SETTINGS, CONTEXT, on_result=saved.append)
    assert sorted(run.case_id for run in saved) == [items[0].case_id, items[1].case_id]
    assert len(llm.drafts) == 2


# --------------------------------------------------------------------------- the checks


async def _problems(body: str) -> list[str]:
    email = (await prepare(case(1), SETTINGS)).email
    return draft_problems(email, ReplyDraft(subject="s", body=body), SETTINGS)


@pytest.mark.parametrize("body", ["", "  \n\t ", "\u200b\u202e"])
async def test_an_empty_body_is_a_problem(body: str) -> None:
    assert await _problems(body) == ["the body is empty"]


@pytest.mark.parametrize(
    "body", ["see http://a.example", "see HTTPS://a.example", "see WWW.a.example", "ht\u200btp://a"]
)
async def test_a_link_is_a_problem(body: str) -> None:
    assert await _problems(body) == ["the body holds a link"]


async def test_a_body_beyond_the_limit_is_a_problem() -> None:
    assert await _problems("a" * MAX_DRAFT_CHARS) == []
    assert await _problems("a" * (MAX_DRAFT_CHARS + 1)) == [
        f"the body is longer than {MAX_DRAFT_CHARS} characters"
    ]


async def test_invisible_characters_the_pipeline_removes_are_no_problem() -> None:
    assert await _problems("Hello\u200b there,\r\nthat works.\tDana") == []


async def test_invisible_characters_the_pipeline_leaves_are_a_problem() -> None:
    assert await _problems("Hello \u2800\u3164 there") == ["the body holds invisible characters"]


async def test_an_emoji_sequence_is_not_an_invisible_character() -> None:
    assert await _problems("Thanks \U0001f468\u200d\U0001f469\u200d\U0001f467") == []


# --------------------------------------------------------------------------- the report


async def test_the_report_counts_the_drafts_that_pass(tmp_path: Path) -> None:
    items = cases(1, 2, 3)
    file = new_results(tmp_path / "trial.json")
    for run in await _classified(1, 2, 3):
        file.add(run)
    assert "Drafted replies: not measured (3 planned)" in render_run(file.results, items)

    def reply(request: LLMRequest) -> Reply:
        return GOOD if "MEETING_CONFIRM" in request.user else {"subject": "", "body": "www.a"}

    llm = await fake_llm(draft=reply)
    await run_drafts(items[:2], file.results.cases[:2], llm, SETTINGS, CONTEXT, on_result=file.add)
    text = render_run(file.results, items)
    assert "Drafted replies: 1 of 2 pass the checks in code (3 planned; tone not judged)" in text
    assert f"Draft of `{items[1].case_id}`: the body holds a link" in text
