"""Helpers for the deployment tests. Nothing here reaches a cloud."""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
GCP = ROOT / "deploy" / "gcp"

Run = Callable[..., subprocess.CompletedProcess[str]]
Stub = Callable[[str, str], None]


@pytest.fixture
def scratch() -> Iterator[Path]:
    """A folder inside the repository, deleted after the test."""
    folder = Path(__file__).parent / f".scratch-{uuid.uuid4().hex[:8]}"
    folder.mkdir()
    yield folder
    shutil.rmtree(folder)


@pytest.fixture
def stub(scratch: Path) -> Stub:
    """Puts a fake command first on PATH: ``stub("gcloud", "<bash>")``."""
    folder = scratch / "bin"
    folder.mkdir()

    def write(name: str, body: str) -> None:
        file = folder / name
        file.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        file.chmod(0o755)

    return write


@pytest.fixture
def run(scratch: Path) -> Run:
    """Runs a command with the fake ones first on PATH and nothing from the caller's settings.

    Without a fake, gcloud and terraform fail: an installed one could reach a real project.
    """
    refused = scratch / "refused"
    refused.mkdir()
    for tool in ("gcloud", "terraform"):
        (refused / tool).write_text(f"#!/bin/bash\necho 'no fake for {tool}' >&2\nexit 97\n")
        (refused / tool).chmod(0o755)

    def start(
        *command: str | Path,
        env: Mapping[str, str] | None = None,
        cwd: Path = ROOT,
        stdin: str = "",
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            [str(part) for part in command],
            cwd=cwd,
            env={
                "PATH": f"{scratch / 'bin'}:{refused}:{os.environ['PATH']}",
                "HOME": str(scratch),
                "TMPDIR": str(scratch),
                "GIT_CONFIG_GLOBAL": "/dev/null",
                **(env or {}),
            },
            input=stdin,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    return start
