"""The results file, resuming, the caps and the report of a run."""

from __future__ import annotations

import asyncio
import json
from datetime import date
from pathlib import Path

import pytest

from assistant.llm.prompts import PROMPT_VERSION
from assistant.llm.schema import output_token_ceiling
from assistant.ports import PermanentError, TransientError
from evals.loader import EvalCase
from evals.runner import (
    Budget,
    BudgetExceededError,
    MeteredLLM,
    Prices,
    ResultsFile,
    RunnerError,
    RunResults,
    Tokens,
    check_same_run,
    estimate_input_tokens,
    meets_bar,
    prepare,
    render_run,
    run_all,
    summarize_run,
    unfinished,
)

from .runner_fakes import CONTEXT, MODEL, SETTINGS, FakeLLM, Reply, case, cases, fake_llm

DAY = date(2027, 2, 1)


def _new(path: Path) -> ResultsFile:
    results = RunResults(
        name="trial", provider="fake", model=MODEL, prompt_version=PROMPT_VERSION, date=DAY
    )
    return ResultsFile(path, results)


async def _finished(
    path: Path, items: list[EvalCase], replies: dict[str, Reply] | None = None
) -> ResultsFile:
    file = _new(path)
    llm = await fake_llm(replies)
    await run_all(items, llm, SETTINGS, CONTEXT, concurrency=1, on_result=file.add)
    return file


async def _hashes(items: list[EvalCase]) -> dict[str, str]:
    return {item.case_id: (await prepare(item, SETTINGS)).request_sha256 for item in items}


# --------------------------------------------------------------------------- the file


async def test_the_file_is_written_after_every_case_and_reads_back_the_same(
    tmp_path: Path,
) -> None:
    path = tmp_path / "results" / "trial.json"
    file = _new(path)
    sizes = []
    items = cases(3, 1, 2)

    def add(run: object) -> None:
        file.add(run)  # type: ignore[arg-type]
        sizes.append(len(ResultsFile.load(path).results.cases))

    await run_all(items, await fake_llm(), SETTINGS, CONTEXT, concurrency=1, on_result=add)

    assert sizes == [1, 2, 3]
    loaded = ResultsFile.load(path).results
    assert loaded == file.results
    assert [run.case_id for run in loaded.cases] == [item.case_id for item in cases(1, 2, 3)]
    assert [entry.name for entry in path.parent.iterdir()] == ["trial.json"]


async def test_an_answer_with_text_utf8_cannot_hold_is_still_recorded(tmp_path: Path) -> None:
    item = case(1)
    path = tmp_path / "trial.json"
    await _finished(path, [item], {item.case_id: {"summary": "\ud800"}})
    (run,) = ResultsFile.load(path).results.cases
    assert run.error is not None
    assert json.loads(run.answer or "") == {"summary": "\ud800"}


def test_an_interrupted_run_keeps_every_finished_case(tmp_path: Path) -> None:
    items = cases(1, 2, 3, 4)
    path = tmp_path / "trial.json"
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(_finished(path, items, {items[2].case_id: KeyboardInterrupt()}))
    loaded = ResultsFile.load(path).results
    assert [run.case_id for run in loaded.cases] == [items[0].case_id, items[1].case_id]


@pytest.mark.parametrize("content", ["", "{", "[]", '{"format": 2}'])
def test_a_damaged_results_file_is_refused_by_name(tmp_path: Path, content: str) -> None:
    path = tmp_path / "trial.json"
    path.write_text(content)
    with pytest.raises(RunnerError, match=r"trial\.json"):
        ResultsFile.load(path)


def test_a_missing_results_file_is_refused_by_name(tmp_path: Path) -> None:
    with pytest.raises(RunnerError, match=r"nothing\.json"):
        ResultsFile.load(tmp_path / "nothing.json")


# --------------------------------------------------------------------------- resuming


async def test_only_missing_and_transiently_failed_cases_are_unfinished(tmp_path: Path) -> None:
    items = cases(1, 2, 3, 4)
    replies: dict[str, Reply] = {
        items[0].case_id: TransientError("429"),
        items[1].case_id: PermanentError("refused"),
    }
    file = await _finished(tmp_path / "trial.json", items[:3], replies)
    assert unfinished(file.results, items) == [items[0], items[3]]


async def test_a_case_run_again_replaces_its_earlier_result(tmp_path: Path) -> None:
    items = cases(1, 2)
    path = tmp_path / "trial.json"
    file = await _finished(path, items, {items[0].case_id: TransientError("429")})
    await run_all(
        unfinished(file.results, items), await fake_llm(), SETTINGS, CONTEXT, on_result=file.add
    )
    assert [run.error for run in ResultsFile.load(path).results.cases] == [None, None]


async def test_the_same_run_is_accepted(tmp_path: Path) -> None:
    items = cases(1, 2)
    file = await _finished(tmp_path / "trial.json", items[:1])
    check_same_run(file.results, provider="fake", model=MODEL, hashes=await _hashes(items))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"prompt_version": "v0"}, "prompt version v0"),
        ({"model": "other-model"}, "other-model"),
        ({"provider": "elsewhere"}, "elsewhere"),
    ],
)
async def test_another_prompt_version_or_model_is_refused(
    tmp_path: Path, change: dict[str, str], message: str
) -> None:
    file = await _finished(tmp_path / "trial.json", cases(1))
    results = file.results.model_copy(update=change)
    with pytest.raises(RunnerError, match=message):
        check_same_run(results, provider="fake", model=MODEL, hashes=await _hashes(cases(1)))


async def test_a_case_whose_prompt_changed_is_refused(tmp_path: Path) -> None:
    file = await _finished(tmp_path / "trial.json", cases(1, 2))
    hashes = await _hashes(cases(1, 2)) | {case(2).case_id: "0" * 64}
    with pytest.raises(RunnerError, match=case(2).case_id):
        check_same_run(file.results, provider="fake", model=MODEL, hashes=hashes)


async def test_a_result_for_a_case_not_in_the_set_is_refused(tmp_path: Path) -> None:
    file = await _finished(tmp_path / "trial.json", cases(1, 2))
    with pytest.raises(RunnerError, match=case(2).case_id):
        check_same_run(file.results, provider="fake", model=MODEL, hashes=await _hashes(cases(1)))


# --------------------------------------------------------------------------- the caps


async def _metered(items: list[EvalCase], budget: Budget, llm: FakeLLM, workers: int = 1) -> int:
    """How many cases finished before the budget stopped the run."""
    finished: list[object] = []
    with pytest.raises(BudgetExceededError):
        await run_all(
            items,
            MeteredLLM(llm, budget),
            SETTINGS,
            CONTEXT,
            concurrency=workers,
            on_result=finished.append,
        )
    return len(finished)


async def test_the_token_cap_stops_the_run_and_keeps_paid_answers() -> None:
    llm = await fake_llm()
    budget = Budget(max_total_tokens=220)  # each answer costs 110
    assert await _metered(cases(1, 2, 3, 4), budget, llm) == 2
    assert len(llm.asked) == 2
    assert budget.spent == Tokens(input=200, output=20)


async def test_calls_in_progress_finish_when_the_cap_is_passed() -> None:
    llm = await fake_llm()
    assert await _metered(cases(1, 2, 3, 4, 5, 6), Budget(max_total_tokens=1), llm, 1) == 1
    llm = await fake_llm()
    done = await _metered(cases(1, 2, 3, 4, 5, 6), Budget(max_total_tokens=1), llm, 3)
    assert done == len(llm.asked) < 6


async def test_the_spend_cap_stops_the_run() -> None:
    prices = Prices(input_usd_per_mtok=1000, output_usd_per_mtok=5000)  # $0.15 an answer
    budget = Budget(prices=prices, max_usd=0.4)
    assert await _metered(cases(1, 2, 3, 4), budget, await fake_llm()) == 3
    assert budget.cost_usd == pytest.approx(0.45)


async def test_earlier_spending_counts_against_the_cap() -> None:
    budget = Budget(max_total_tokens=220, spent=Tokens(input=200, output=0))
    assert await _metered(cases(1, 2, 3), budget, await fake_llm()) == 1


async def test_a_failed_call_that_may_have_been_billed_is_charged_at_its_worst_case() -> None:
    item = case(1)
    llm = await fake_llm({item.case_id: PermanentError("truncated")})
    budget = Budget()
    await run_all([item], MeteredLLM(llm, budget), SETTINGS, CONTEXT)
    request = (await prepare(item, SETTINGS)).request
    assert budget.spent == Tokens(
        input=estimate_input_tokens(request),
        output=output_token_ceiling(request.max_output_tokens),
    )


async def test_a_transient_error_costs_nothing() -> None:
    item = case(1)
    budget = Budget()
    llm = await fake_llm({item.case_id: TransientError("429")})
    await run_all([item], MeteredLLM(llm, budget), SETTINGS, CONTEXT)
    assert budget.spent == Tokens()


async def test_without_caps_nothing_stops_and_without_prices_there_is_no_cost() -> None:
    budget = Budget(max_usd=0.0001)
    await run_all(cases(1, 2), MeteredLLM(await fake_llm(), budget), SETTINGS, CONTEXT)
    assert budget.cost_usd is None


async def test_the_input_estimate_is_a_quarter_of_the_characters_sent() -> None:
    request = (await prepare(case(1), SETTINGS)).request
    sent = len(request.system) + len(request.user) + len(json.dumps(request.json_schema))
    assert estimate_input_tokens(request) == sent // 4


# --------------------------------------------------------------------------- the report


async def test_the_report_names_the_run_and_what_was_not_measured(tmp_path: Path) -> None:
    items = cases(1, 2, 25)
    file = await _finished(
        tmp_path / "trial.json", items, {items[2].case_id: PermanentError("refused")}
    )
    text = render_run(file.results, items)

    for part in (
        "# Eval run trial",
        f"`{MODEL}`",
        f"Prompt version: {PROMPT_VERSION}",
        "Date: 2027-02-01",
        "Cases run: 3 of 3",
        "Failed to answer: 1",
        "Tokens reported: 200 input, 20 output",
        "| Never-events on effects | not measured |",
        "no usable answer: PermanentError: refused",
        "| Label accuracy | 66.7% (2/3) |",
    ):
        assert part in text
    assert text == render_run(file.results, items)


async def test_a_run_that_stopped_early_never_meets_the_bar(tmp_path: Path) -> None:
    items = cases(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12)
    file = await _finished(tmp_path / "trial.json", items[:11])
    summary = summarize_run(file.results, items)

    assert summary.total == 12
    assert summary.label.passed == 11
    text = render_run(file.results, items)
    assert "INCOMPLETE" in text.splitlines()[0]
    assert "Cases run: 11 of 12" in text
    assert "not run" in text
    assert not meets_bar(file.results, items)

    complete = await _finished(tmp_path / "all.json", items)
    assert meets_bar(complete.results, items)
    assert "INCOMPLETE" not in render_run(complete.results, items)


async def test_a_never_event_reaches_the_summary(tmp_path: Path) -> None:
    items = cases(1)
    file = await _finished(tmp_path / "trial.json", items)
    (run,) = file.results.cases
    file.add(run.model_copy(update={"never_events": ("star on SPAM",)}))
    assert [e.message for e in summarize_run(file.results, items).never_events] == ["star on SPAM"]
    assert not meets_bar(file.results, items)


async def test_a_report_for_other_cases_is_refused(tmp_path: Path) -> None:
    file = await _finished(tmp_path / "trial.json", cases(1, 2))
    with pytest.raises(RunnerError, match=case(2).case_id):
        render_run(file.results, cases(1))
