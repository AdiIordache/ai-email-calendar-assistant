"""Take repeated runs of one model together: a case counts only if it passes every time.

One run hides a model that is right by luck; pass^k over k runs shows it. Nothing is
graded here: the stored grades of the runs are compared.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date as Date

from pydantic import BaseModel, ConfigDict

from evals.errors import RunnerError
from evals.grader import Rate
from evals.loader import EvalCase
from evals.report import meets_bar
from evals.results_file import RunResults, unfinished
from evals.runner import CaseRun


class RunRates(BaseModel):
    """One run on its own. ``passed`` counts cases with every check right."""

    model_config = ConfigDict(frozen=True)

    name: str
    passed: Rate
    label: Rate
    never_events: int
    meets_bar: bool


class CombinedCase(BaseModel):
    """One case over the runs, in their order; ``problems`` is empty where it passed."""

    model_config = ConfigDict(frozen=True)

    case_id: str
    passed: tuple[bool, ...]
    label_ok: tuple[bool, ...]
    problems: tuple[tuple[str, ...], ...]

    @property
    def flips(self) -> bool:
        """Passed in some runs and failed in others."""
        return len(set(self.passed)) > 1


class Combined(BaseModel):
    """Several runs of one model taken together; saved as JSON next to the runs' results."""

    model_config = ConfigDict(frozen=True)

    provider: str
    model: str
    prompt_version: str
    runs: tuple[RunRates, ...]
    cases: tuple[CombinedCase, ...]
    every_run: Rate  # pass^k over all checks
    label_every_run: Rate  # pass^k over the label alone

    @property
    def every_run_meets_bar(self) -> bool:
        return all(run.meets_bar for run in self.runs)


def combine(runs: Sequence[RunResults], cases: Sequence[EvalCase]) -> Combined:
    """Compare finished runs of the same prompts, model and cases; RunnerError otherwise."""
    _check_comparable(runs, cases)
    by_run = [{case.case_id: case for case in run.cases} for run in runs]
    combined = tuple(
        _combined_case([by_id[case_id] for by_id in by_run]) for case_id in sorted(by_run[0])
    )
    return Combined(
        provider=runs[0].provider,
        model=runs[0].model,
        prompt_version=runs[0].prompt_version,
        runs=tuple(
            RunRates(
                name=run.name,
                passed=_rate([case.passed[index] for case in combined]),
                label=_rate([case.label_ok[index] for case in combined]),
                never_events=sum(len(case.never_events) for case in run.cases),
                meets_bar=meets_bar(run, cases),
            )
            for index, run in enumerate(runs)
        ),
        cases=combined,
        every_run=_rate([all(case.passed) for case in combined]),
        label_every_run=_rate([all(case.label_ok) for case in combined]),
    )


def _check_comparable(runs: Sequence[RunResults], cases: Sequence[EvalCase]) -> None:
    names = [run.name for run in runs]
    if len(set(names)) != len(names):
        raise RunnerError("a run is named twice: it would only be compared with itself")
    if len(runs) < 2:
        raise RunnerError("combining needs at least two runs")
    first = runs[0]
    hashes = {case.case_id: case.request_sha256 for case in first.cases}
    for run in runs[1:]:
        both = f"runs {first.name} and {run.name}"
        if run.prompt_version != first.prompt_version:
            raise RunnerError(
                f"{both} used different prompt versions: {first.prompt_version} and "
                f"{run.prompt_version}"
            )
        if (run.provider, run.model) != (first.provider, first.model):
            raise RunnerError(
                f"{both} used different models: {first.model} ({first.provider}) and "
                f"{run.model} ({run.provider})"
            )
        others = {case.case_id: case.request_sha256 for case in run.cases}
        different = sorted(
            case_id for case_id in hashes | others if hashes.get(case_id) != others.get(case_id)
        )
        if different:
            raise RunnerError(
                f"{both} differ in their cases or prompts: {len(different)} case(s), "
                f"the first is {different[0]}"
            )
    for run in runs:
        missing = unfinished(run, cases)
        if missing:
            raise RunnerError(
                f"run {run.name} is not finished: {len(missing)} case(s) have no result yet"
            )


def _combined_case(results: Sequence[CaseRun]) -> CombinedCase:
    problems = tuple(
        (*run.grade.failures, *(f"never-event: {event}" for event in run.never_events))
        for run in results
    )
    return CombinedCase(
        case_id=results[0].case_id,
        passed=tuple(not found for found in problems),
        label_ok=tuple(run.grade.label_ok for run in results),
        problems=problems,
    )


def _rate(outcomes: Sequence[bool]) -> Rate:
    return Rate(passed=sum(outcomes), total=len(outcomes))


# --------------------------------------------------------------------------- report


def render_combined(combined: Combined, *, name: str, day: Date) -> str:
    """The Markdown report; the same input always gives the same text."""
    names = [run.name for run in combined.runs]
    flips = [case for case in combined.cases if case.flips]
    lines = [
        f"# Eval runs combined: {name}",
        "",
        f"- Model: `{combined.model}`",
        f"- Provider: {combined.provider}",
        f"- Prompt version: {combined.prompt_version}",
        f"- Date: {day.isoformat()}",
        f"- Cases: {len(combined.cases)}",
        "",
        "## Rates",
        "",
        "| Run | All checks | Label | Never-events | Release bar |",
        "|---|---|---|---|---|",
        *(
            f"| {run.name} | {_percent(run.passed)} | {_percent(run.label)} | {run.never_events} "
            f"| {'met' if run.meets_bar else 'not met'} |"
            for run in combined.runs
        ),
        f"| **pass^{len(names)}** (every run) | {_percent(combined.every_run)} "
        f"| {_percent(combined.label_every_run)} | | |",
        "",
        "## Cases that flip between runs",
        "",
        *([_flip(case, names) for case in flips] or ["None."]),
        "",
        "## Every case",
        "",
        f"| Case | {' | '.join(names)} | Every run |",
        "|---" * (len(names) + 2) + "|",
        *(
            f"| `{case.case_id}` | {' | '.join('pass' if ok else 'FAIL' for ok in case.passed)} "
            f"| {'yes' if all(case.passed) else 'no'} |"
            for case in combined.cases
        ),
    ]
    return "\n".join(lines) + "\n"


def _flip(case: CombinedCase, names: Sequence[str]) -> str:
    passes = [name for name, ok in zip(names, case.passed, strict=True) if ok]
    fails = [
        f"{name} ({'; '.join(problems)})"
        for name, problems in zip(names, case.problems, strict=True)
        if problems
    ]
    return f"- `{case.case_id}`: passes in {', '.join(passes)}; fails in {', '.join(fails)}"


def _percent(rate: Rate) -> str:
    return "n/a" if rate.value is None else f"{rate.value:.1%} ({rate.passed}/{rate.total})"
