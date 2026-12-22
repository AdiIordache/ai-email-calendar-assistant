"""``deploy/temporal/create-namespace.sh`` against a fake ``temporal`` command: the namespace
ends up with the configured retention, whether it is new or existed before."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "deploy" / "temporal" / "create-namespace.sh"
DAY = 24 * 3600

# Keeps the namespace's retention in a file and answers ``describe -o json`` as the 1.33 CLI does.
_FAKE = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

home, args = Path(os.environ["FAKE_HOME"]), sys.argv[1:]
with (home / "calls").open("a") as calls:
    calls.write(json.dumps(args) + "\\n")
command, stored = args[1:3], home / "retention"
broken = home / f"broken-{{args[2]}}"
if broken.exists():
    left = int(broken.read_text()) - 1
    broken.write_text(str(left)) if left else broken.unlink()
    sys.exit("Error: the server is busy")
if command == ["namespace", "describe"]:
    if not stored.exists():
        sys.exit("Error: unable to describe namespace: not found")
    config = {{"workflowExecutionRetentionTtl": stored.read_text() + "s", "badBinaries": {{}}}}
    print(json.dumps({{"namespaceInfo": {{"name": "default"}}, "config": config}}, indent=2))
elif command[0] == "namespace":
    days = args[args.index("--retention") + 1] if "--retention" in args else "3d"
    stored.write_text(str(int(days.removesuffix("d")) * {DAY}))
"""


class FakeTemporal:
    def __init__(self, home: Path) -> None:
        self.home = home
        command = home / "bin" / "temporal"
        command.parent.mkdir()
        command.write_text(_FAKE, encoding="utf-8")
        command.chmod(0o755)

    def run(self, **env: str) -> subprocess.CompletedProcess[str]:
        """The script as the compose job runs it, without the waiting."""
        (self.home / "calls").unlink(missing_ok=True)
        path = f"{self.home / 'bin'}{os.pathsep}{os.environ['PATH']}"
        base = {"PATH": path, "FAKE_HOME": str(self.home), "SLEEP_SECONDS": "0"}
        return subprocess.run(  # noqa: S603 (the script under test)
            ["/bin/sh", str(SCRIPT)],
            env=base | {"MAX_ATTEMPTS": "3", "TEMPORAL_ADDRESS": "127.0.0.1:7233"} | env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def exists_with(self, days: int) -> None:
        (self.home / "retention").write_text(str(days * DAY))

    def breaks(self, command: str, times: int) -> None:
        (self.home / f"broken-{command}").write_text(str(times))

    @property
    def retention_days(self) -> float:
        return int((self.home / "retention").read_text()) / DAY

    @property
    def calls(self) -> list[list[str]]:
        log = self.home / "calls"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def changes(self) -> list[list[str]]:
        """The calls that create or update."""
        return [call for call in self.calls if call[2] in ("create", "update")]


@pytest.fixture
def temporal(tmp_path: Path) -> FakeTemporal:
    return FakeTemporal(tmp_path)


def test_a_new_namespace_is_created_with_the_configured_retention(temporal: FakeTemporal) -> None:
    result = temporal.run(TEMPORAL_RETENTION_DAYS="45", DEFAULT_NAMESPACE="mail")

    assert result.returncode == 0, result.stdout + result.stderr
    [create] = temporal.changes()
    assert create[2] == "create"
    assert create[create.index("--retention") + 1] == "45d"
    assert create[create.index("-n") + 1] == "mail"
    assert temporal.retention_days == 45


@pytest.mark.parametrize("env", [{}, {"TEMPORAL_RETENTION_DAYS": ""}])
def test_the_default_is_30_days(temporal: FakeTemporal, env: dict[str, str]) -> None:
    assert temporal.run(**env).returncode == 0

    assert temporal.retention_days == 30


@pytest.mark.parametrize("before", [3, 90])
def test_an_existing_namespace_gets_the_configured_retention(
    temporal: FakeTemporal, before: int
) -> None:
    temporal.exists_with(before)

    result = temporal.run(TEMPORAL_RETENTION_DAYS="30")

    assert result.returncode == 0, result.stdout + result.stderr
    [update] = temporal.changes()
    assert update[2] == "update"
    assert update[update.index("--retention") + 1] == "30d"
    assert temporal.retention_days == 30


def test_running_it_again_changes_nothing(temporal: FakeTemporal) -> None:
    temporal.run(TEMPORAL_RETENTION_DAYS="30")

    again = temporal.run(TEMPORAL_RETENTION_DAYS="30")

    assert again.returncode == 0
    assert temporal.changes() == []


@pytest.mark.parametrize("command", ["create", "update"])
def test_a_change_that_fails_once_is_tried_again(temporal: FakeTemporal, command: str) -> None:
    if command == "update":
        temporal.exists_with(3)
    temporal.breaks(command, times=1)

    assert temporal.run().returncode == 0
    assert temporal.retention_days == 30


def test_an_update_that_keeps_failing_fails_the_job_and_says_why(temporal: FakeTemporal) -> None:
    temporal.exists_with(3)
    temporal.breaks("update", times=99)

    result = temporal.run()

    assert result.returncode == 1
    assert "retention" in result.stdout
    assert "the server is busy" in result.stdout + result.stderr


@pytest.mark.parametrize(
    "value", ["0", "366", "1000", "99999999999999999999", "-1", "7.5", "30d", "abc", "1 2", "030"]
)
def test_a_value_that_is_no_whole_number_from_1_to_365_is_refused(
    temporal: FakeTemporal, value: str
) -> None:
    result = temporal.run(TEMPORAL_RETENTION_DAYS=value)

    assert result.returncode == 1
    assert "TEMPORAL_RETENTION_DAYS must be a whole number from 1 to 365" in result.stdout
    assert temporal.calls == []  # before it waits for the server


@pytest.mark.parametrize("value", ["1", "365"])
def test_the_limits_themselves_are_accepted(temporal: FakeTemporal, value: str) -> None:
    assert temporal.run(TEMPORAL_RETENTION_DAYS=value).returncode == 0

    assert temporal.retention_days == int(value)
