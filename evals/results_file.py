"""The results of one run on disk: saved after every case, and what a resumed run may add."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from datetime import date as Date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from assistant.llm.prompts import PROMPT_VERSION
from evals.budget import Tokens
from evals.errors import RunnerError
from evals.loader import EvalCase
from evals.runner import CaseRun

_NAMES_SHOWN = 5


class RunResults(BaseModel):
    """Everything one run produced. ``spent`` is what counts against the caps."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    format: Literal[1] = 1
    name: str
    provider: str
    model: str
    prompt_version: str
    date: Date
    spent: Tokens = Tokens()
    cases: tuple[CaseRun, ...] = Field(default=())


class ResultsFile:
    """A run's results on disk, rewritten as a whole (atomically) after every case."""

    def __init__(self, path: Path, results: RunResults) -> None:
        self._path = path
        self.results = results

    @classmethod
    def load(cls, path: Path) -> ResultsFile:
        """The results stored at ``path``; RunnerError when there are none that can be read."""
        try:
            return cls(path, RunResults.model_validate_json(path.read_bytes()))
        except OSError as error:
            raise RunnerError(f"cannot read {path}: {error.strerror or error}") from error
        except ValidationError as error:
            raise RunnerError(f"{path} is not a results file of this version") from error

    def add(self, run: CaseRun, *, spent: Tokens | None = None) -> None:
        """Record one finished case, replacing an earlier result for it, and save."""
        runs = {item.case_id: item for item in self.results.cases} | {run.case_id: run}
        self.results = self.results.model_copy(
            update={
                "cases": tuple(runs[case_id] for case_id in sorted(runs)),
                "spent": self.results.spent if spent is None else spent,
            }
        )
        self.save()

    def save(self) -> None:
        """Write to a file next to the target, then swap: a cut-off leaves the old version."""
        partial = self._path.with_name(self._path.name + ".partial")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with partial.open("w", encoding="utf-8") as file:
                file.write(self.results.model_dump_json(indent=1) + "\n")
                file.flush()
                os.fsync(file.fileno())
            partial.replace(self._path)
        except OSError as error:
            raise RunnerError(f"cannot write {self._path}: {error.strerror or error}") from error


def unfinished(results: RunResults, cases: Sequence[EvalCase]) -> list[EvalCase]:
    """The cases still to run: those without a result and those a passing error stopped.

    A wrong or refused answer is the model's result; asking again would flatter it.
    """
    done = {run.case_id for run in results.cases if not run.retry}
    return [case for case in cases if case.case_id not in done]


def check_same_run(
    results: RunResults, *, provider: str, model: str, hashes: Mapping[str, str]
) -> None:
    """RunnerError unless new answers may join ``results``: same prompts, same model.

    ``hashes`` maps every case of the set to the hash of its request.
    """
    if results.prompt_version != PROMPT_VERSION:
        raise RunnerError(
            f"run {results.name} used prompt version {results.prompt_version}, the code has "
            f"{PROMPT_VERSION}: start a run with another name"
        )
    if (results.provider, results.model) != (provider, model):
        raise RunnerError(
            f"run {results.name} used {results.model} ({results.provider}), not {model} "
            f"({provider}): start a run with another name"
        )
    check_known(results, hashes)
    changed = [r.case_id for r in results.cases if r.request_sha256 != hashes[r.case_id]]
    if changed:
        raise RunnerError(
            f"the prompt of {_some(changed)} changed since run {results.name}, although the "
            "prompt version did not: start a run with another name"
        )


def check_known(results: RunResults, case_ids: Mapping[str, object]) -> None:
    """RunnerError when ``results`` holds a case that is not among ``case_ids``."""
    unknown = [run.case_id for run in results.cases if run.case_id not in case_ids]
    if unknown:
        raise RunnerError(
            f"run {results.name} holds cases that are not in this set: {_some(unknown)}"
        )


def _some(names: Sequence[str]) -> str:
    """The first few names; the rest as a count."""
    shown = ", ".join(names[:_NAMES_SHOWN])
    more = len(names) - _NAMES_SHOWN
    return f"{shown} and {more} more" if more > 0 else shown
