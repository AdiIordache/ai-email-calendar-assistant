"""What the targets of the ``Makefile`` would run, asked with ``make -n``: nothing is started."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
PROFILE = "docker compose --profile mcp"

pytestmark = pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")


def _would_run(target: str, *variables: str) -> str:
    environment = {"PATH": os.environ["PATH"]}
    return subprocess.run(  # noqa: S603 (our own Makefile)
        ["make", "-n", target, *variables],  # noqa: S607
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_make_up_leaves_the_mcp_server_out() -> None:
    assert "--profile" not in _would_run("up")


def test_make_mcp_starts_the_stack_with_the_mcp_server() -> None:
    assert f'up COMPOSE="{PROFILE}"' in _would_run("mcp")


@pytest.mark.parametrize("target", ["down", "logs", "ps", "reset"])
def test_a_started_mcp_server_is_stopped_and_shown_with_the_rest(target: str) -> None:
    commands = [line for line in _would_run(target).splitlines() if "docker compose" in line]
    assert commands
    assert all(PROFILE in line for line in commands)


def test_make_report_only_reads_with_the_image_that_is_there() -> None:
    [command] = [line for line in _would_run("report").splitlines() if "docker compose" in line]
    assert command.strip() == "docker compose run --rm --no-deps -T report"


def test_the_test_of_the_stack_runs_the_report_as_make_report_does() -> None:
    script = (ROOT / "scripts/stack_check.sh").read_text(encoding="utf-8")
    assert '"${compose[@]}" run --rm --no-deps -T report ' in script


def test_make_report_passes_the_arguments_on() -> None:
    assert _would_run("report", "ARGS=--json --limit 5").rstrip().endswith("--json --limit 5")
