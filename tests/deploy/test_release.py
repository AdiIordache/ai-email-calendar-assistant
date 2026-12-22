"""The release archive holds the committed files and nothing else."""

from __future__ import annotations

import tarfile
from pathlib import Path

import pytest

from tests.deploy.conftest import GCP, Run


@pytest.fixture
def repository(run: Run, scratch: Path) -> Path:
    repo = scratch / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / ".gitignore").write_text(".env\n")
    (repo / "src" / "app.py").write_text("print()\n")
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    for command in (("init", "-q"), ("add", "-A"), (*identity, "commit", "-qm", "one")):
        assert run("git", *command, cwd=repo).returncode == 0
    (repo / ".env").write_text("SECRET=1\n")
    (repo / "untracked.json").write_text("{}\n")
    (repo / "src" / "app.py").write_text("changed, not committed\n")
    return repo


def test_the_archive_holds_the_committed_files_only(
    run: Run, scratch: Path, repository: Path
) -> None:
    archive = scratch / "release.tar.gz"
    result = run("bash", "-c", '. "$1"; make_release "$2" "$3"', "-", GCP / "lib.sh",
                 repository, archive)  # fmt: skip
    assert result.returncode == 0, result.stderr
    commit = run("git", "rev-parse", "HEAD", cwd=repository).stdout.strip()

    with tarfile.open(archive) as tar:
        files = {member.name for member in tar.getmembers() if member.isfile()}
        app = tar.extractfile(f"{commit}/src/app.py")
        assert app is not None
        assert app.read() == b"print()\n"
    # The one top folder is the commit: the VM reads the version from it.
    assert files == {f"{commit}/.gitignore", f"{commit}/src/app.py"}


def test_a_folder_without_a_commit_makes_no_release(run: Run, scratch: Path) -> None:
    empty = scratch / "empty"
    empty.mkdir()
    run("git", "init", "-q", cwd=empty)
    result = run("bash", "-c", '. "$1"; make_release "$2" "$3"', "-", GCP / "lib.sh",
                 empty, scratch / "release.tar.gz")  # fmt: skip
    assert result.returncode != 0
