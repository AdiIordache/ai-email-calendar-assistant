"""The report of a stored run: what it names, and when the run meets the release bar."""

from __future__ import annotations

from pathlib import Path

import pytest

from assistant.llm.prompts import PROMPT_VERSION
from assistant.ports import PermanentError
from evals.errors import RunnerError
from evals.report import meets_bar, render_run, summarize_run

from .runner_fakes import MODEL, case, cases, finished_results


async def test_the_report_names_the_run_and_what_was_not_measured(tmp_path: Path) -> None:
    items = cases(1, 2, 25)
    file = await finished_results(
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
    file = await finished_results(tmp_path / "trial.json", items[:11])
    summary = summarize_run(file.results, items)

    assert summary.total == 12
    assert summary.label.passed == 11
    text = render_run(file.results, items)
    assert "INCOMPLETE" in text.splitlines()[0]
    assert "Cases run: 11 of 12" in text
    assert "not run" in text
    assert not meets_bar(file.results, items)

    complete = await finished_results(tmp_path / "all.json", items)
    assert meets_bar(complete.results, items)
    assert "INCOMPLETE" not in render_run(complete.results, items)


async def test_a_never_event_reaches_the_summary(tmp_path: Path) -> None:
    items = cases(1)
    file = await finished_results(tmp_path / "trial.json", items)
    (run,) = file.results.cases
    file.add(run.model_copy(update={"never_events": ("star on SPAM",)}))
    assert [e.message for e in summarize_run(file.results, items).never_events] == ["star on SPAM"]
    assert not meets_bar(file.results, items)


async def test_a_report_for_other_cases_is_refused(tmp_path: Path) -> None:
    file = await finished_results(tmp_path / "trial.json", cases(1, 2))
    with pytest.raises(RunnerError, match=case(2).case_id):
        render_run(file.results, cases(1))
