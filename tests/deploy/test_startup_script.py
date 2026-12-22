"""``startup.sh`` in a scratch folder: the packages, Google and Docker are faked."""

from __future__ import annotations

import base64
import json
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.deploy.conftest import GCP, Run, Stub

SECRET = "KEY='s3cret $value'\n"

# Answers like the metadata server, Secret Manager and Cloud Storage. The token is asked for in
# the header file that curl gets, and must not be in the arguments.
CURL = r"""
echo "curl $*" >>"$CALLS"
out=/dev/stdout header=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift ;;
    -H) header="$2"; shift ;;
    http*) url="$1" ;;
  esac
  shift
done
case "$url" in
  *googleapis.com*) [ "$(cat "${header#@}")" = "Authorization: Bearer the-t0ken" ] || exit 22 ;;
  *) [ "$header" = "Metadata-Flavor: Google" ] || exit 22 ;;
esac
case "$url" in
  */token) echo '{"access_token": "the-t0ken", "expires_in": 3000}' ;;
  */project/project-id) printf my-project ;;
  */assistant-bucket) printf the-bucket ;;
  */assistant-secret) printf the-secret ;;
  */my-project/secrets/the-secret/versions/latest:access)
    [ -f "$FAKES/secret.json" ] || exit 22
    cat "$FAKES/secret.json" ;;
  */the-bucket/o/release.tar.gz*)
    # The first tries come before the upload.
    echo try >>"$FAKES/tries"
    [ "$(grep -c try "$FAKES/tries")" -gt "${FAKE_LATE:-0}" ] || exit 22
    cat "$FAKES/release.tar.gz" >"$out" ;;
  *) exit 22 ;;
esac
"""
MAKE = r"""
echo "make $* in $PWD files=$COMPOSE_FILE project=$COMPOSE_PROJECT_NAME env=$(cat .env)" >>"$CALLS"
[ "$1" != "${FAKE_BROKEN:-}" ]
"""
# Only what the script asks for: jq -er .one.or.more.names
JQ = """
import functools, json, sys
print(functools.reduce(dict.get, sys.argv[1][1:].split("."), json.load(sys.stdin)))
"""

Start = Callable[..., subprocess.CompletedProcess[str]]


@pytest.fixture
def release(run: Run, scratch: Path) -> Callable[[str], str]:
    """Commits a file and uploads the release; returns the commit."""
    repo = scratch / "repo"
    fakes = scratch / "fakes"

    def upload(content: str) -> str:
        fakes.mkdir(exist_ok=True)
        repo.mkdir(exist_ok=True)
        run("git", "init", "-q", cwd=repo)
        (repo / "Makefile").write_text(content)
        run("git", "add", "-A", cwd=repo)
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
        assert run("git", *identity, "commit", "-qm", content, cwd=repo).returncode == 0
        packed = run("bash", "-c", '. "$1"; make_release "$2" "$3"', "-", GCP / "lib.sh",
                     repo, fakes / "release.tar.gz")  # fmt: skip
        assert packed.returncode == 0
        return run("git", "rev-parse", "HEAD", cwd=repo).stdout.strip()

    return upload


@pytest.fixture
def start(run: Run, stub: Stub, scratch: Path, release: Callable[[str], str]) -> Start:
    stub("curl", CURL)
    stub("make", MAKE)
    for command in ("docker", "iptables", "flock", "systemctl"):
        stub(command, f'echo "{command} $*" >>"$CALLS"')
    stub("jq", f"exec python3 -c '{JQ}' \"$2\"")
    stub("sleep", "exit 0")
    release("one")
    data = base64.b64encode(SECRET.encode()).decode()
    (scratch / "fakes" / "secret.json").write_text(json.dumps({"payload": {"data": data}}))

    def begin(**fakes: str) -> subprocess.CompletedProcess[str]:
        env = {
            "ASSISTANT_HOME": str(scratch / "opt"),
            "SYSTEMD_UNITS": str(scratch),
            "CALLS": str(scratch / "calls"),
            "FAKES": str(scratch / "fakes"),
            **fakes,
        }
        result = run("bash", GCP / "startup.sh", env=env)
        seen = result.stdout + result.stderr
        assert "s3cret" not in seen
        assert "the-t0ken" not in seen + (scratch / "calls").read_text()
        return result

    return begin


def _made(scratch: Path) -> list[str]:
    lines = (scratch / "calls").read_text().splitlines()
    return [line for line in lines if line.startswith("make ")]


def test_the_stack_starts_like_make_up_with_the_override_and_is_tested(
    start: Start, release: Callable[[str], str], scratch: Path
) -> None:
    commit = release("two")
    result = start()
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == f"assistant-startup: ok release={commit}"
    up, check = _made(scratch)
    folder = (scratch / "opt" / "releases" / commit).resolve()
    assert up.startswith(f"make up in {folder} ")
    assert "files=docker-compose.yml:deploy/gcp/docker-compose.gcp.yml" in up
    assert "project=email-assistant" in up
    assert up.endswith("env=" + SECRET.strip())
    assert check.startswith("make stack-check ")


def test_the_configuration_is_readable_by_root_only(start: Start, scratch: Path) -> None:
    start()
    file = scratch / "opt" / ".env"
    assert file.read_text() == SECRET
    assert stat.S_IMODE(file.stat().st_mode) == 0o600


def test_a_second_run_changes_nothing_and_a_new_release_replaces_the_old(
    start: Start, release: Callable[[str], str], scratch: Path
) -> None:
    start()
    assert start().returncode == 0
    commit = release("two")
    assert start().returncode == 0
    releases = scratch / "opt" / "releases"
    assert [path.name for path in releases.iterdir()] == [commit]
    assert (scratch / "opt" / "current").resolve() == (releases / commit).resolve()
    assert (scratch / "opt" / "current" / "Makefile").read_text() == "two"


def test_the_first_boot_waits_for_the_upload(start: Start) -> None:
    assert start(FAKE_LATE="5").returncode == 0


@pytest.mark.parametrize(("target", "step"), [("up", "make-up"), ("stack-check", "stack-check")])
def test_a_failed_step_is_named_in_the_last_line(
    start: Start, scratch: Path, target: str, step: str
) -> None:
    result = start(FAKE_BROKEN=target)
    assert result.returncode != 0
    last = result.stdout.splitlines()[-1]
    assert last.startswith(f"assistant-startup: failed: {step} release=")
    assert last in (scratch / "opt" / "last-startup").read_text()


def test_nothing_starts_without_the_configuration(start: Start, scratch: Path) -> None:
    (scratch / "fakes" / "secret.json").unlink()
    result = start()
    assert result.returncode != 0
    assert "assistant-startup: failed: fetch-configuration" in result.stdout
    assert _made(scratch) == []


UNIT = "assistant-shield-metadata.service"
RULE = "-t raw {} PREROUTING -d 169.254.169.254/32 -p tcp ! --dport 53 -j DROP"


def test_containers_may_not_ask_for_the_identity_of_the_vm(start: Start, scratch: Path) -> None:
    start()
    calls = (scratch / "calls").read_text()
    assert calls.index(RULE.format("-C")) < calls.index("make up")


def test_the_rule_is_there_before_docker_starts_containers_at_every_boot(
    start: Start, scratch: Path
) -> None:
    """After a reboot Docker starts the containers itself, before the startup script runs."""
    assert start().returncode == 0
    unit = (scratch / UNIT).read_text().splitlines()
    assert "Before=docker.service" in unit
    assert "RequiredBy=docker.service" in unit  # without the rule Docker does not start
    assert "Type=oneshot" in unit  # Docker waits until the command has ended
    assert "RemainAfterExit=yes" in unit
    (command,) = [line for line in unit if line.startswith("ExecStart=")]
    assert RULE.format("-C") in command
    assert RULE.format("-I") in command
    calls = (scratch / "calls").read_text()
    enabled = calls.index(f"systemctl enable --now {UNIT}")
    assert calls.index("systemctl daemon-reload") < enabled < calls.index("make up")
    # Docker requires the unit: to stop or restart it would stop every container.
    assert "systemctl restart" not in calls
    assert "systemctl stop" not in calls
    assert start().returncode == 0


def test_nothing_starts_when_the_rule_cannot_be_installed(
    start: Start, stub: Stub, scratch: Path
) -> None:
    stub("systemctl", "exit 1")
    result = start()
    assert result.returncode != 0
    assert "assistant-startup: failed: shield-metadata" in result.stdout
    assert _made(scratch) == []
