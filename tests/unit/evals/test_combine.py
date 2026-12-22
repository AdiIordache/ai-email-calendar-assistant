"""Repeated runs taken together: which cases pass every time."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from assistant.llm.prompts import PROMPT_VERSION
from evals.combine import combine, render_combined
from evals.errors import RunnerError
from evals.results_file import RunResults
from evals.runner import run_all
from evals.summary import Rate

from .runner_fakes import (
    CONTEXT,
    DAY,
    MODEL,
    SETTINGS,
    Reply,
    case,
    cases,
    fake_llm,
    perfect_answer,
)
from .test_run_cli import IDS, Cli
from .test_run_cli import cli as cli  # the fixture

ITEMS = cases(1, 2, 3, 4)
WRONG: Reply = perfect_answer(case(1)) | {"primary_label": "TASK", "meeting": None}


async def _run(run_name: str, *wrong: int, **overrides: Any) -> RunResults:
    """A run over four cases in which the cases with these positions get a wrong label."""
    llm = await fake_llm({ITEMS[index].case_id: WRONG for index in wrong})
    values: dict[str, Any] = {
        "name": run_name,
        "provider": "fake",
        "model": MODEL,
        "prompt_version": PROMPT_VERSION,
        "date": date(2027, 1, 30),
        "cases": tuple(await run_all(ITEMS, llm, SETTINGS, CONTEXT)),
    }
    return RunResults.model_validate(values | overrides)


async def test_a_case_passes_only_when_it_passes_in_every_run() -> None:
    combined = combine([await _run("a"), await _run("b", 1), await _run("c", 1, 2)], ITEMS)

    assert [run.passed for run in combined.runs] == [
        Rate(passed=4, total=4),
        Rate(passed=3, total=4),
        Rate(passed=2, total=4),
    ]
    assert combined.every_run == Rate(passed=2, total=4)
    assert combined.label_every_run == Rate(passed=2, total=4)
    assert {item.case_id: item.passed for item in combined.cases} == {
        IDS[0]: (True, True, True),
        IDS[1]: (True, False, False),
        IDS[2]: (True, True, False),
        IDS[3]: (True, True, True),
    }
    assert [item.case_id for item in combined.cases if item.flips] == IDS[1:3]


async def test_a_case_that_always_fails_does_not_flip() -> None:
    combined = combine([await _run("a", 0), await _run("b", 0)], ITEMS)
    assert [item.case_id for item in combined.cases if item.flips] == []
    assert combined.every_run == Rate(passed=3, total=4)


async def test_a_never_event_fails_the_case_and_the_bar() -> None:
    good, bad = await _run("a"), await _run("b")
    first = bad.cases[0].model_copy(update={"never_events": ("star on SPAM",)})
    bad = bad.model_copy(update={"cases": (first, *bad.cases[1:])})
    combined = combine([good, bad], ITEMS)
    assert combined.cases[0].passed == (True, False)
    assert [run.never_events for run in combined.runs] == [0, 1]
    assert not combined.every_run_meets_bar
    assert "never-event: star on SPAM" in render_combined(combined, name="x", day=DAY)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"prompt_version": "v0"}, "prompt version"),
        ({"model": "other"}, "model"),
        ({"provider": "elsewhere"}, "model"),
        ({"name": "a"}, "twice"),
    ],
)
async def test_runs_that_cannot_be_compared_are_refused(
    change: dict[str, str], message: str
) -> None:
    with pytest.raises(RunnerError, match=message):
        combine([await _run("a"), await _run("b", **change)], ITEMS)


async def test_runs_over_other_cases_or_other_prompts_are_refused() -> None:
    first, second = await _run("a"), await _run("b")
    fewer = second.model_copy(update={"cases": second.cases[1:]})
    with pytest.raises(RunnerError, match=IDS[0]):
        combine([first, fewer], ITEMS)
    edited = second.cases[0].model_copy(update={"request_sha256": "0" * 64})
    changed = second.model_copy(update={"cases": (edited, *second.cases[1:])})
    with pytest.raises(RunnerError, match=IDS[0]):
        combine([first, changed], ITEMS)


async def test_an_unfinished_run_is_refused() -> None:
    run = await _run("a")
    short = [item.model_copy(update={"cases": item.cases[1:]}) for item in (run, await _run("b"))]
    with pytest.raises(RunnerError, match="not finished"):
        combine(short, ITEMS)
    waiting = run.cases[0].model_copy(update={"error": "TransientError: 429", "retry": True})
    paused = run.model_copy(update={"cases": (waiting, *run.cases[1:])})
    with pytest.raises(RunnerError, match="not finished"):
        combine([await _run("b"), paused], ITEMS)


async def test_one_run_is_not_enough() -> None:
    with pytest.raises(RunnerError, match="at least two"):
        combine([await _run("a")], ITEMS)


async def test_the_report_shows_the_rates_the_flips_and_every_case() -> None:
    combined = combine([await _run("a"), await _run("b", 1)], ITEMS)
    text = render_combined(combined, name="both", day=DAY)
    for part in (
        "# Eval runs combined: both",
        f"- Model: `{MODEL}`",
        f"- Prompt version: {PROMPT_VERSION}",
        "- Date: 2027-02-01",
        "| a | 100.0% (4/4) | 100.0% (4/4) | 0 | met |",
        "| b | 75.0% (3/4) | 75.0% (3/4) | 0 | not met |",
        "| **pass^2** (every run) | 75.0% (3/4) | 75.0% (3/4) | | |",
        f"- `{IDS[1]}`: passes in a; fails in b (label: expected MEETING_REQUEST, got TASK",
        f"| `{IDS[0]}` | pass | pass | yes |",
        f"| `{IDS[1]}` | pass | FAIL | no |",
    ):
        assert part in text, part
    assert text == render_combined(combined, name="both", day=DAY)


def test_a_rate_over_no_cases_reads_as_in_the_report_of_a_run() -> None:
    runs = [
        RunResults(name=name, provider="fake", model=MODEL, prompt_version=PROMPT_VERSION, date=DAY)
        for name in ("a", "b")
    ]
    text = render_combined(combine(runs, []), name="none", day=DAY)
    assert "| a | n/a (0/0) | n/a (0/0) | 0 | not met |" in text
    assert "| **pass^2** (every run) | n/a (0/0) | n/a (0/0) | | |" in text


# --------------------------------------------------------------------------- command line


def _three_runs(cli: Cli) -> None:
    for name, replies in (("a", None), ("b", None), ("c", {IDS[1]: WRONG})):
        cli.model(replies)
        cli("run", "--name", name, "--yes")


def test_combine_writes_the_report_and_the_numbers(
    cli: Cli, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _three_runs(cli)
    report = tmp_path / "combined.md"
    capsys.readouterr()
    options = ("--names", "a", "b", "c", "--name", "all")
    assert cli("combine", *options, "--report", report) == 1  # run c is below the bar
    assert "pass^3" in report.read_text("utf-8")
    assert '"flips"' not in capsys.readouterr().out
    assert (cli.results / "all.combined.json").exists()
    assert cli("combine", *options) == 1  # free to repeat
    assert "pass^3" in capsys.readouterr().out


def test_combine_succeeds_when_every_run_meets_the_bar(cli: Cli) -> None:
    _three_runs(cli)
    assert cli("combine", "--names", "a", "b", "--name", "all") == 0


def test_combining_an_unknown_run_or_one_twice_is_a_usage_error(cli: Cli) -> None:
    _three_runs(cli)
    assert cli("combine", "--names", "a", "nothing", "--name", "all") == 2
    assert cli("combine", "--names", "a", "a", "--name", "all") == 2
    assert cli("combine", "--names", "a", "--name", "all") == 2


def test_a_run_cannot_take_the_name_of_a_combined_file(cli: Cli) -> None:
    with pytest.raises(SystemExit) as stop:
        cli("run", "--name", "all.combined")
    assert stop.value.code == 2
