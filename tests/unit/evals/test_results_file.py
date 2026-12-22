"""The results file of a run, and which answers a resumed run may add to it."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from assistant.ports import PermanentError, TransientError
from evals.errors import RunnerError
from evals.loader import EvalCase
from evals.results_file import ResultsFile, check_same_run, unfinished
from evals.runner import prepare, run_all

from .runner_fakes import (
    CONTEXT,
    MODEL,
    SETTINGS,
    Reply,
    case,
    cases,
    fake_llm,
    finished_results,
    new_results,
)


async def _hashes(items: list[EvalCase]) -> dict[str, str]:
    return {item.case_id: (await prepare(item, SETTINGS)).request_sha256 for item in items}


# --------------------------------------------------------------------------- the file


async def test_the_file_is_written_after_every_case_and_reads_back_the_same(
    tmp_path: Path,
) -> None:
    path = tmp_path / "results" / "trial.json"
    file = new_results(path)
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
    await finished_results(path, [item], {item.case_id: {"summary": "\ud800"}})
    (run,) = ResultsFile.load(path).results.cases
    assert run.error is not None
    assert json.loads(run.answer or "") == {"summary": "\ud800"}


def test_an_interrupted_run_keeps_every_finished_case(tmp_path: Path) -> None:
    items = cases(1, 2, 3, 4)
    path = tmp_path / "trial.json"
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(finished_results(path, items, {items[2].case_id: KeyboardInterrupt()}))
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
    file = await finished_results(tmp_path / "trial.json", items[:3], replies)
    assert unfinished(file.results, items) == [items[0], items[3]]


async def test_a_case_run_again_replaces_its_earlier_result(tmp_path: Path) -> None:
    items = cases(1, 2)
    path = tmp_path / "trial.json"
    file = await finished_results(path, items, {items[0].case_id: TransientError("429")})
    await run_all(
        unfinished(file.results, items), await fake_llm(), SETTINGS, CONTEXT, on_result=file.add
    )
    assert [run.error for run in ResultsFile.load(path).results.cases] == [None, None]


async def test_the_same_run_is_accepted(tmp_path: Path) -> None:
    items = cases(1, 2)
    file = await finished_results(tmp_path / "trial.json", items[:1])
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
    file = await finished_results(tmp_path / "trial.json", cases(1))
    results = file.results.model_copy(update=change)
    with pytest.raises(RunnerError, match=message):
        check_same_run(results, provider="fake", model=MODEL, hashes=await _hashes(cases(1)))


async def test_a_case_whose_prompt_changed_is_refused(tmp_path: Path) -> None:
    file = await finished_results(tmp_path / "trial.json", cases(1, 2))
    hashes = await _hashes(cases(1, 2)) | {case(2).case_id: "0" * 64}
    with pytest.raises(RunnerError, match=case(2).case_id):
        check_same_run(file.results, provider="fake", model=MODEL, hashes=hashes)


async def test_a_result_for_a_case_not_in_the_set_is_refused(tmp_path: Path) -> None:
    file = await finished_results(tmp_path / "trial.json", cases(1, 2))
    with pytest.raises(RunnerError, match=case(2).case_id):
        check_same_run(file.results, provider="fake", model=MODEL, hashes=await _hashes(cases(1)))
