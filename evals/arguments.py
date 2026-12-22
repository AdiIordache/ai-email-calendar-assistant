"""The arguments of ``python -m evals.run``: every command, its options and what they accept."""

from __future__ import annotations

import argparse
import math
import re
from pathlib import Path

from evals.answer_files import INDEX_SUFFIX
from evals.combine import COMBINED_SUFFIX
from evals.runner import DEFAULT_CONCURRENCY

_RUN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def parser() -> argparse.ArgumentParser:
    """The parser of ``python -m evals.run``."""
    root = argparse.ArgumentParser(
        prog="python -m evals.run", description="Run the eval set and report on a model."
    )
    commands = root.add_subparsers(dest="command", required=True)

    export = commands.add_parser("export", help="write the exact prompts to files")
    export.add_argument("--out", type=Path, required=True, help="a new or empty folder")

    drafts = commands.add_parser("export-drafts", help="write the reply-draft prompts of a run")
    drafts.add_argument("--out", type=Path, required=True, help="a new or empty folder")

    importer = commands.add_parser("import", help="grade answer files written for an export")
    importer.add_argument("--answers", type=Path, required=True, help="the export folder")
    importer.add_argument("--model", type=_model_name, required=True, help="who answered")
    importer.add_argument("--drafts", action="store_true", help="the files answer export-drafts")

    run = commands.add_parser("run", help="ask the configured model (costs money)")
    run.add_argument("--yes", action="store_true", help="start; without it only show the cost")
    run.add_argument("--resume", action="store_true", help="continue an unfinished run")
    run.add_argument("--drafts", action="store_true", help="also draft and check the replies")
    run.add_argument(
        "--concurrency", type=_positive_int, default=DEFAULT_CONCURRENCY, help="calls at once"
    )
    run.add_argument("--max-total-tokens", type=_positive_int, help="stop after this many")
    run.add_argument("--input-usd-per-mtok", type=_price, help="price per million input tokens")
    run.add_argument("--output-usd-per-mtok", type=_price, help="price per million output tokens")

    report = commands.add_parser("report", help="render the report of a run again")

    combined = commands.add_parser("combine", help="compare repeated runs of one model (pass^k)")
    combined.add_argument(
        "--names", type=_run_name, nargs="+", required=True, help="the finished runs"
    )

    for command in (drafts, importer, run, report, combined):
        command.add_argument("--name", type=_run_name, required=True, help="name of the run")
    for command in (importer, run, report, combined):
        command.add_argument("--report", type=Path, help="write the report here, not to stdout")
    for command in (export, drafts, importer, run, report, combined):
        command.add_argument("--cases", type=Path, help="another folder of cases")
    return root


def _run_name(value: str) -> str:
    """The name becomes a file name, so nothing that could leave the results folder."""
    if _RUN_NAME.fullmatch(value) is None:
        raise argparse.ArgumentTypeError("use letters, digits, dots, dashes and underscores")
    if f"{value}.json".endswith((INDEX_SUFFIX, COMBINED_SUFFIX)):
        raise argparse.ArgumentTypeError(f"{value}.json is kept for an index or combined runs")
    return value


def _model_name(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be empty")
    return value.strip()


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _price(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("must be a price of 0 or more")
    return number
