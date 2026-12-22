"""What each command of ``python -m evals.run`` does, up to its exit code."""

from __future__ import annotations

import sys
from datetime import date as Date
from pathlib import Path

from assistant.config import Settings
from assistant.domain.models import LLMRequest
from assistant.llm.prompts import PROMPT_VERSION
from assistant.ports import LLMClient
from evals.answer_files import (
    FILES_PROVIDER,
    AnswerFile,
    answer_path,
    check_request_files,
    index_path,
    unmatched_answers,
    write_requests,
)
from evals.budget import Budget, MeteredLLM, Prices, Tokens, estimate_input_tokens
from evals.combine import COMBINED_SUFFIX, combine, render_combined
from evals.errors import RunnerError
from evals.loader import EvalCase, EvalContext
from evals.report import meets_bar, render_run
from evals.results_file import ResultsFile, RunResults, check_same_run, unfinished
from evals.runner import (
    CaseRun,
    Prepared,
    drafts_to_do,
    prepare,
    prepare_draft,
    run_all,
    run_case,
    run_draft,
    run_drafts,
)
from evals.scenario import eval_settings

OK, NOT_MET, USAGE = 0, 1, 2  # the exit codes


class Commands:
    """The commands over one set of cases and one results folder; each returns the exit code."""

    def __init__(
        self, cases: list[EvalCase], context: EvalContext, results_dir: Path, today: Date
    ) -> None:
        self._cases = cases
        self._by_id = {case.case_id: case for case in cases}
        self._context = context
        self._settings = eval_settings(context)  # the scenario's, never the environment's
        self._results_dir = results_dir
        self._today = today

    def report(self, name: str, path: Path | None) -> int:
        """Render the report of a stored run again."""
        return self._report(self._load(name).results, path)

    def combine(self, names: list[str], name: str, report: Path | None) -> int:
        """Compare finished runs; the numbers are saved next to the runs' results."""
        combined = combine([self._load(run).results for run in names], self._cases)
        _write_text(
            self._results_dir / f"{name}{COMBINED_SUFFIX}",
            combined.model_dump_json(indent=1) + "\n",
        )
        text = render_combined(combined, name=name, day=self._today)
        return self._deliver(text, report, met=combined.every_run_meets_bar)

    def _report(self, results: RunResults, path: Path | None) -> int:
        text = render_run(results, self._cases)
        return self._deliver(text, path, met=meets_bar(results, self._cases))

    def _deliver(self, text: str, path: Path | None, *, met: bool) -> int:
        """Print a report, or write it to ``path``; the exit code says whether the bar is met."""
        if path is None:
            print(text, end="")
        else:
            _write_text(path, text)
            print(f"release bar {'met' if met else 'NOT met'}; report written to {path}")
        return OK if met else NOT_MET

    # ----------------------------------------------------------------- files

    async def export(self, out: Path) -> int:
        """Write the classification requests of all cases for another process to answer."""
        requests = {case.case_id: (await self._prepare(case)).request for case in self._cases}
        write_requests(out, requests)
        print(f"{len(requests)} requests (prompt version {PROMPT_VERSION}) written to {out}")
        print(f"which request is which case: {index_path(out)} (keep it away from who answers)")
        return OK

    async def import_answers(
        self, name: str, answers: Path, model: str, report: Path | None
    ) -> int:
        """Grade the answers to an export. An earlier import of this name is replaced, its
        drafts included; a live run, which cost money, is not."""
        path = self._path(name)
        if path.exists() and ResultsFile.load(path).results.provider != FILES_PROVIDER:
            raise RunnerError(f"run {name} is a live run: import under another name")
        requests = {case.case_id: (await self._prepare(case)).request for case in self._cases}
        self._check_answers(answers, requests)
        runs = [
            await run_case(
                case,
                AnswerFile(answer_path(answers, requests[case.case_id]), model=model),
                self._settings,
                self._context,
            )
            for case in self._cases
        ]
        file = ResultsFile(path, self._new_results(name, FILES_PROVIDER, model, runs))
        file.save()
        return self._report(file.results, report)

    async def export_drafts(self, name: str, out: Path) -> int:
        """Write the reply-draft requests that follow from the classifications of a run."""
        results = self._load(name).results
        requests = await self._draft_requests(results, results.provider, results.model)
        write_requests(out, requests)
        print(f"{len(requests)} draft requests written to {out}")
        return OK

    async def import_drafts(self, name: str, answers: Path, model: str, report: Path | None) -> int:
        """Check the drafted replies and add them to the run they were exported from."""
        file = self._load(name)
        requests = await self._draft_requests(file.results, FILES_PROVIDER, model)
        self._check_answers(answers, requests)
        for run in file.results.cases:
            if run.case_id in requests:
                llm = AnswerFile(answer_path(answers, requests[run.case_id]), model=model)
                case = self._by_id[run.case_id]
                file.add(await run_draft(case, run, llm, self._settings, self._context))
        return self._report(file.results, report)

    # ----------------------------------------------------------------- live

    async def run(
        self,
        name: str,
        settings: Settings,
        llm: LLMClient,
        *,
        start: bool,
        resume: bool,
        drafts: bool,
        concurrency: int,
        max_total_tokens: int | None,
        input_usd_per_mtok: float | None,
        output_usd_per_mtok: float | None,
        report: Path | None,
    ) -> int:
        """A live run: says what it will cost, and asks nothing of the model without ``start``."""
        file = await self._live_file(name, settings, resume=resume)
        prices = _prices(input_usd_per_mtok, output_usd_per_mtok)
        budget = Budget(
            max_total_tokens=max_total_tokens,
            max_usd=settings.llm_max_spend_usd,
            prices=prices,
            spent=file.results.spent,
        )
        todo = unfinished(file.results, self._cases)
        estimate = sum([estimate_input_tokens((await self._prepare(c)).request) for c in todo])
        print(f"{len(todo)} cases to run with {file.results.model} ({file.results.provider})")
        print(f"input: about {estimate} tokens (an estimate: characters / 4); output comes on top")
        if drafts:
            print("drafted replies are a second call for some cases and also come on top")
        _check_input_cost(estimate, prices, budget, cap=settings.llm_max_spend_usd)
        if not start:
            print("nothing was sent; add --yes to start")
            return USAGE

        def save(run: CaseRun) -> None:
            file.add(run, spent=budget.spent)
            state = "ok" if run.grade.passed else "failed"
            print(f"[{len(file.results.cases)}/{len(self._cases)}] {run.case_id}: {state}")

        metered = MeteredLLM(llm, budget)
        scenario = (metered, self._settings, self._context)
        await run_all(todo, *scenario, concurrency=concurrency, on_result=save)
        if drafts:
            print(f"{len(drafts_to_do(file.results.cases))} replies to draft")
            await run_drafts(
                self._cases,
                file.results.cases,
                *scenario,
                concurrency=concurrency,
                on_result=lambda run: file.add(run, spent=budget.spent),
            )
        return self._report(file.results, report)

    async def _live_file(self, name: str, settings: Settings, *, resume: bool) -> ResultsFile:
        provider, model = settings.llm_provider.value, settings.llm_model.strip()
        path = self._path(name)
        if resume:
            file = ResultsFile.load(path)
            await self._check_same_run(file.results, provider, model)
            return file
        if path.exists():
            raise RunnerError(f"run {name} exists: add --resume to continue it, or use a new name")
        return ResultsFile(path, self._new_results(name, provider, model, []))

    # ----------------------------------------------------------------- helpers

    def _load(self, name: str) -> ResultsFile:
        return ResultsFile.load(self._path(name))

    def _path(self, name: str) -> Path:
        return self._results_dir / f"{name}.json"

    def _new_results(self, name: str, provider: str, model: str, runs: list[CaseRun]) -> RunResults:
        return RunResults(
            name=name,
            provider=provider,
            model=model,
            prompt_version=PROMPT_VERSION,
            date=self._today,
            cases=tuple(runs),
        )

    async def _check_same_run(self, results: RunResults, provider: str, model: str) -> None:
        hashes = {case.case_id: (await self._prepare(case)).request_sha256 for case in self._cases}
        check_same_run(results, provider=provider, model=model, hashes=hashes)

    async def _draft_requests(
        self, results: RunResults, provider: str, model: str
    ) -> dict[str, LLMRequest]:
        """The request for every reply the plans of this run want drafted."""
        await self._check_same_run(results, provider, model)
        requests = {
            run.case_id: await prepare_draft(
                self._by_id[run.case_id], run, self._settings, self._context
            )
            for run in results.cases
            if run.draft_purpose is not None
        }
        if not requests:
            raise RunnerError(f"no plan of run {results.name} holds a drafted reply")
        return requests

    def _check_answers(self, folder: Path, requests: dict[str, LLMRequest]) -> None:
        check_request_files(folder, requests)
        for name in unmatched_answers(folder, requests):
            print(f"warning: {name!r} belongs to no request and is ignored", file=sys.stderr)

    async def _prepare(self, case: EvalCase) -> Prepared:
        return await prepare(case, self._settings)


def _write_text(path: Path, text: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError as error:
        raise RunnerError(f"cannot write {path}: {error.strerror or error}") from error


def _prices(input_price: float | None, output_price: float | None) -> Prices | None:
    if input_price is None and output_price is None:
        return None
    if input_price is None or output_price is None:
        raise RunnerError("give both --input-usd-per-mtok and --output-usd-per-mtok, or neither")
    return Prices(input_usd_per_mtok=input_price, output_usd_per_mtok=output_price)


def _check_input_cost(estimate: int, prices: Prices | None, budget: Budget, *, cap: float) -> None:
    """Print what the input will cost; RunnerError when that alone would pass ``cap``."""
    if prices is None:
        print("no prices given: LLM_MAX_SPEND_USD is not enforced, only --max-total-tokens is")
        return
    cost = prices.cost(Tokens(input=estimate))
    used = budget.cost_usd or 0.0
    print(f"input cost: about ${cost:.2f}; already used: ${used:.2f}; cap: ${cap:.2f}")
    if used + cost > cap:
        raise RunnerError(
            f"the input alone is estimated to pass the cap of ${cap:.2f} (LLM_MAX_SPEND_USD)"
        )
