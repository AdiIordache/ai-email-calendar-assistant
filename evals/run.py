"""Run the eval set and report whether a model is good enough. See evals/README.md.

    python -m evals.run export --out DIR
    python -m evals.run import --answers DIR --model NAME --name RUN [--drafts]
    python -m evals.run export-drafts --name RUN --out DIR
    python -m evals.run run --name RUN [--yes] [--resume] [--drafts] [caps and prices]
    python -m evals.run report --name RUN
    python -m evals.run combine --names RUN RUN RUN --name OUT

Exit code: 0 when the release bar is met (for combine: by every run) or an export succeeded,
1 when it is not met or the run stopped early, 2 when the command could not be carried out
as given.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from datetime import date as Date
from pathlib import Path

from pydantic import ValidationError

from assistant.config import LLMProvider, Settings
from assistant.llm.factory import build_llm_client
from assistant.ports import LLMClient, PermanentError
from evals.arguments import parser
from evals.budget import BudgetExceededError
from evals.commands import NOT_MET, USAGE, Commands
from evals.errors import RunnerError
from evals.loader import EVALS_DIR, EvalCase, EvalContext, load_cases, load_context

RESULTS_DIR = EVALS_DIR / "results"


def main(
    argv: Sequence[str] | None = None,
    *,
    settings_factory: Callable[[], Settings] = Settings,
    client_factory: Callable[[Settings], LLMClient] = build_llm_client,
    results_dir: Path = RESULTS_DIR,
    today: Date | None = None,
) -> int:
    """The command line. The keyword arguments replace the outside world in tests."""
    args = parser().parse_args(argv)
    try:
        cases, context = _load(args.cases)
        commands = Commands(cases, context, results_dir, today or datetime.now(UTC).date())
        return _dispatch(args, commands, settings_factory, client_factory)
    except (RunnerError, PermanentError) as error:
        print(f"error: {error}", file=sys.stderr)
        return USAGE
    except BudgetExceededError as error:
        print(
            f"stopped: {error}. Finished cases are kept; raise the cap and add --resume to go on.",
            file=sys.stderr,
        )
        return NOT_MET
    except KeyboardInterrupt:
        print("interrupted. Finished cases are kept; add --resume to go on.", file=sys.stderr)
        return NOT_MET


def _dispatch(
    args: argparse.Namespace,
    commands: Commands,
    settings_factory: Callable[[], Settings],
    client_factory: Callable[[Settings], LLMClient],
) -> int:
    match args.command:
        case "export":
            return asyncio.run(commands.export(args.out))
        case "export-drafts":
            return asyncio.run(commands.export_drafts(args.name, args.out))
        case "import" if args.drafts:
            return asyncio.run(
                commands.import_drafts(args.name, args.answers, args.model, args.report)
            )
        case "import":
            return asyncio.run(
                commands.import_answers(args.name, args.answers, args.model, args.report)
            )
        case "combine":
            return commands.combine(args.names, args.name, args.report)
        case "report":
            return commands.report(args.name, args.report)
        case _:  # run
            settings = _live_settings(settings_factory)
            return asyncio.run(
                commands.run(
                    args.name,
                    settings,
                    client_factory(settings),
                    start=args.yes,
                    resume=args.resume,
                    drafts=args.drafts,
                    concurrency=args.concurrency,
                    max_total_tokens=args.max_total_tokens,
                    input_usd_per_mtok=args.input_usd_per_mtok,
                    output_usd_per_mtok=args.output_usd_per_mtok,
                    report=args.report,
                )
            )


def _load(cases_dir: Path | None) -> tuple[list[EvalCase], EvalContext]:
    try:
        return load_cases(cases_dir), load_context()
    except (OSError, ValueError) as error:
        raise RunnerError(f"cannot load the eval cases: {error}") from error


def _live_settings(factory: Callable[[], Settings]) -> Settings:
    try:
        settings = factory()
    except ValidationError as error:
        # Names and messages only: a value could be a key pasted into the wrong variable.
        problems = "; ".join(
            f"{'.'.join(map(str, item['loc'])) or 'settings'}: {item['msg']}"
            for item in error.errors(include_input=False, include_url=False)
        )
        raise RunnerError(f"the configuration is not usable: {problems}") from error
    if settings.llm_provider is LLMProvider.BRIDGE:
        raise RunnerError(
            "LLM_PROVIDER=bridge cannot be used for a live run; to have other processes answer "
            "the prompts, use the export and import commands"
        )
    return settings


if __name__ == "__main__":
    sys.exit(main())
