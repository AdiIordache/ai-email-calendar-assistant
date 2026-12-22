"""``deploy.sh`` and the other scripts, with fake ``gcloud`` and ``terraform`` commands."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.deploy.conftest import GCP, Run, Stub

SECRETS = {
    "GOOGLE_CLIENT_SECRET": "client$ecret#1",
    "GOOGLE_REFRESH_TOKEN": "refresh-t0ken",
    "ANTHROPIC_API_KEY": "model-k3y",
    "POSTGRES_PASSWORD": "Str0ngOne",
    "APP_DB_PASSWORD": "Str0ngTwo",
}
COMPLETE = {
    "GCP_PROJECT_ID": "my-project",
    "GCP_REGION": "europe-west3",
    "GCP_ZONE": "europe-west3-a",
    "GMAIL_ADDRESS": "inbox@example.com",
    "GOOGLE_CLIENT_ID": "client-id",
    "LLM_PROVIDER": "anthropic",
    "LLM_MODEL": "some-model",
    **SECRETS,
}

# Writes every call to $CALLS. FAKE_* variables choose what goes wrong.
GCLOUD = r"""
echo "gcloud $*" >>"$CALLS"
echo "${CLOUDSDK_CORE_PROJECT:-gclouds-own-default}" >>"$CALLS.projects"
case "$*" in
  "auth list"*) echo "${FAKE_ACCOUNT-me@example.com}" ;;
  "auth print-access-token"*) echo access-t0ken ;;
  "projects describe"*) [ -z "${FAKE_NO_PROJECT:-}" ] && echo my-project ;;
  "billing projects describe"*) echo "${FAKE_BILLING-True}" ;;
  "secrets versions add"*) echo projects/1/secrets/s/versions/3 ;;
  "secrets versions list"*)
    [ -z "${FAKE_NO_LIST:-}" ] || exit 1
    printf 'projects/1/secrets/s/versions/%s\n' 3 2 1 ;;
  "secrets versions destroy"*) [ -z "${FAKE_NO_DESTROY:-}" ] ;;
  "compute instances get-serial-port-output"*)
    echo "Dec 22 startup-script: ${FAKE_MARKER-assistant-startup: ok release=abc}" ;;
  "compute disks list"*)
    [ -z "${FAKE_NO_DISK_LIST:-}" ] || exit 1
    # FAKE_DISK_GOES: Google shows the disk once more after it was deleted.
    if [ -n "${FAKE_DISK_GOES:-}" ] && [ ! -f "$CALLS.disk" ]; then
      touch "$CALLS.disk"; echo email-assistant
    fi
    printf '%s' "${FAKE_DISKS:-}" ;;
  "compute snapshots list"*)
    [ -z "${FAKE_NO_SNAPSHOT_LIST:-}" ] || exit 1
    printf '%s' "${FAKE_SNAPSHOTS:-}" ;;
  "compute snapshots delete"*) [ -z "${FAKE_NO_SNAPSHOT_DELETE:-}" ] ;;
  "compute ssh"*) exit "${FAKE_SSH_EXIT:-0}" ;;
esac
"""
TERRAFORM = r"""
echo "terraform $* token=${GOOGLE_OAUTH_ACCESS_TOKEN:+set}" >>"$CALLS"
shift
# What the real one does without outputs: a warning on stdout, and exit code 0.
no_outputs() { printf '\033[33m│ Warning: No outputs found\n│\n│ The state file is empty.\n'; }
if [ -n "${FAKE_NO_OUTPUTS:-}" ] && [ "$1" = output ]; then no_outputs; exit 0; fi
case "$*" in
  "state list") [ -n "${FAKE_NO_STATE:-}" ] && exit 1; echo google_compute_instance.vm ;;
  "output -raw instance_id")
    if grep -q "terraform .* apply" "$CALLS"; then echo 222
    elif [ -n "${FAKE_EXISTING:-}" ]; then echo "$FAKE_EXISTING"
    else no_outputs; fi ;;
  "output -raw "*) case "$3" in
    instance_name) echo email-assistant ;; project_id) echo my-project ;;
    zone) echo europe-west3-a ;; secret_name) echo the-secret ;; bucket_name) echo the-bucket ;;
    esac ;;
  destroy*) [ -z "${FAKE_DESTROY_ERROR:-}" ] ;;
  show*) echo "${FAKE_PLAN:-# google_compute_instance.vm will be created}" ;;
  apply*)
    if [ -n "${FAKE_APPLY_ERROR:-}" ] && [ ! -f "$CALLS.failed" ]; then
      touch "$CALLS.failed"; echo "Error: $FAKE_APPLY_ERROR" >&2; exit 1
    fi ;;
esac
"""

Script = Callable[..., subprocess.CompletedProcess[str]]


@pytest.fixture
def script(run: Run, stub: Stub, scratch: Path) -> Script:
    stub("gcloud", GCLOUD)
    stub("terraform", TERRAFORM)
    stub("sleep", "exit 0")
    (scratch / "calls").touch()

    def start(
        name: str,
        *arguments: str,
        settings: dict[str, str] | None = None,
        stdin: str = "",
        **fakes: str,
    ) -> subprocess.CompletedProcess[str]:
        lines = [f"{key}='{value}'" for key, value in {**COMPLETE, **(settings or {})}.items()]
        env_file = scratch / "test.env"
        env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        env = {"ENV_FILE": str(env_file), "CALLS": str(scratch / "calls"), **fakes}
        result = run("bash", GCP / name, *arguments, env=env, stdin=stdin)
        seen = result.stdout + result.stderr + (scratch / "calls").read_text()
        for secret in (*SECRETS.values(), "access-t0ken"):
            assert secret not in seen
        return result

    return start


@pytest.fixture
def calls(scratch: Path) -> Callable[[], list[str]]:
    return lambda: (scratch / "calls").read_text().splitlines()


Calls = Callable[[], list[str]]


# ------------------------------------------------------------------------------ --check


def test_a_complete_set_up_passes_the_check_and_changes_nothing(
    script: Script, calls: Calls
) -> None:
    result = script("deploy.sh", "--check")
    assert result.returncode == 0, result.stderr
    assert "my-project" in result.stdout
    assert not [call for call in calls() if call.startswith("terraform")]
    allowed = ("gcloud auth list", "gcloud projects describe", "gcloud billing projects describe")
    assert all(call.startswith(allowed) for call in calls())


@pytest.mark.parametrize(
    "name",
    [
        "GCP_PROJECT_ID",
        "GMAIL_ADDRESS",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "GOOGLE_REFRESH_TOKEN",
        "LLM_PROVIDER",
        "LLM_MODEL",
        "ANTHROPIC_API_KEY",
        "POSTGRES_PASSWORD",
        "APP_DB_PASSWORD",
    ],
)
def test_an_empty_required_variable_is_named(script: Script, name: str) -> None:
    result = script("deploy.sh", "--check", settings={name: ""})
    assert result.returncode != 0
    assert name in result.stderr


@pytest.mark.parametrize(
    ("provider", "names"),
    [
        ("openai", ["OPENAI_API_KEY"]),
        ("azure_openai", ["AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT"]),
    ],
)
def test_the_key_of_the_chosen_provider_is_required(
    script: Script, provider: str, names: list[str]
) -> None:
    result = script("deploy.sh", "--check", settings={"LLM_PROVIDER": provider})
    assert result.returncode != 0
    assert all(name in result.stderr for name in names)
    filled = dict.fromkeys(names, "filled")
    result = script("deploy.sh", "--check", settings={"LLM_PROVIDER": provider, **filled})
    assert result.returncode == 0, result.stderr


def test_an_unknown_provider_is_refused(script: Script) -> None:
    result = script("deploy.sh", "--check", settings={"LLM_PROVIDER": "llama"})
    assert result.returncode != 0
    assert "LLM_PROVIDER" in result.stderr


def test_an_empty_manager_address_is_fine_because_it_means_the_inbox(script: Script) -> None:
    assert script("deploy.sh", "--check", settings={"MANAGER_EMAIL": ""}).returncode == 0


@pytest.mark.parametrize("name", ["POSTGRES_PASSWORD", "APP_DB_PASSWORD"])
@pytest.mark.parametrize("password", ["temporal", "assistant", "with/slash@1"])
def test_a_published_or_unusable_database_password_is_refused(
    script: Script, name: str, password: str
) -> None:
    result = script("deploy.sh", "--check", settings={name: password})
    assert result.returncode != 0
    assert name in result.stderr
    assert "openssl rand -hex" in result.stderr


def test_the_development_bridge_needs_two_switches(script: Script) -> None:
    bridge = {"LLM_PROVIDER": "bridge", "ANTHROPIC_API_KEY": "", "LLM_MODEL": ""}
    allowed = {**bridge, "LLM_ALLOW_DEV_BRIDGE": "true"}
    result = script("deploy.sh", "--check", settings=allowed)
    assert result.returncode != 0
    assert "--allow-dev-bridge" in result.stderr
    result = script("deploy.sh", "--check", "--allow-dev-bridge", settings=bridge)
    assert result.returncode != 0
    assert "LLM_ALLOW_DEV_BRIDGE" in result.stderr
    result = script("deploy.sh", "--check", "--allow-dev-bridge", settings=allowed)
    assert result.returncode == 0
    assert "WARNING" in result.stderr


def test_a_zone_of_another_region_is_refused(script: Script) -> None:
    result = script("deploy.sh", "--check", settings={"GCP_ZONE": "us-central1-a"})
    assert result.returncode != 0
    assert "GCP_ZONE" in result.stderr


@pytest.mark.parametrize(
    ("fake", "value", "message"),
    [
        ("FAKE_ACCOUNT", "", "gcloud auth login"),
        ("FAKE_NO_PROJECT", "1", "my-project"),
        ("FAKE_BILLING", "False", "illing"),
    ],
)
def test_a_cloud_problem_is_explained(script: Script, fake: str, value: str, message: str) -> None:
    result = script("deploy.sh", "--check", **{fake: value})
    assert result.returncode != 0
    assert message in result.stderr


def test_a_missing_env_file_is_explained(run: Run, script: Script, scratch: Path) -> None:
    result = run("bash", GCP / "deploy.sh", "--check", env={"ENV_FILE": str(scratch / "none")})
    assert result.returncode != 0
    assert ".env.example" in result.stderr


@pytest.mark.parametrize("tool", ["gcloud", "terraform"])
def test_a_missing_tool_is_named(run: Run, stub: Stub, scratch: Path, tool: str) -> None:
    stub("terraform" if tool == "gcloud" else "gcloud", "exit 0")
    # Nothing else on PATH: the machine may have the tool, even in /usr/bin.
    for needed in ("bash", "dirname"):
        path = shutil.which(needed)
        assert path is not None
        (scratch / "bin" / needed).symlink_to(path)
    env = {"PATH": str(scratch / "bin"), "ENV_FILE": "/nowhere"}
    result = run("bash", GCP / "deploy.sh", "--check", env=env)
    assert result.returncode != 0
    assert f"{tool} is not installed" in result.stderr


def test_an_unknown_option_is_refused(script: Script, calls: Calls) -> None:
    assert script("deploy.sh", "--chek").returncode != 0
    assert calls() == []


# ------------------------------------------------------------------------------ deploy


def _position(calls: list[str], part: str) -> int:
    return next(index for index, call in enumerate(calls) if part in call)


def test_the_first_deployment_goes_in_order_and_waits_for_the_new_vm(
    script: Script, calls: Calls
) -> None:
    result = script("deploy.sh")
    assert result.returncode == 0, result.stderr
    done = calls()
    order = [" init", " plan", " apply", "secrets versions add", "storage cp", "get-serial-port"]
    positions = [_position(done, part) for part in order]
    assert positions == sorted(positions)
    assert not [call for call in done if "compute ssh" in call]
    apply = done[_position(done, " apply")]
    assert apply.endswith("token=set")
    assert "make tunnel" in result.stdout
    assert "make down" in result.stdout  # one inbox, one copy


def test_only_the_newest_secret_version_is_kept(script: Script, calls: Calls) -> None:
    assert script("deploy.sh").returncode == 0
    destroyed = [call for call in calls() if "secrets versions destroy" in call]
    assert [call.split("destroy ")[1].split()[0] for call in destroyed] == ["2", "1"]
    # Versions that an earlier deployment only disabled are listed too.
    (listed,) = [call for call in calls() if "secrets versions list" in call]
    assert "state!=DESTROYED" in listed


@pytest.mark.parametrize("fake", ["FAKE_NO_DESTROY", "FAKE_NO_LIST"])
def test_an_old_secret_version_that_stays_is_a_warning_only(
    script: Script, calls: Calls, fake: str
) -> None:
    result = script("deploy.sh", **{fake: "1"})
    assert result.returncode == 0, result.stderr
    assert "WARNING" in result.stderr
    assert "the-secret" in result.stderr
    assert [call for call in calls() if "storage cp" in call]


def test_an_existing_vm_is_rolled_out_over_ssh_and_never_reset(
    script: Script, calls: Calls
) -> None:
    result = script("deploy.sh", FAKE_EXISTING="222")
    assert result.returncode == 0, result.stderr
    rollout = [call for call in calls() if "compute ssh" in call and "startup-script" in call]
    assert len(rollout) == 1
    assert "--tunnel-through-iap" in rollout[0]
    assert not [call for call in calls() if "instances reset" in call]


def test_a_failed_first_start_fails_the_deployment(script: Script) -> None:
    result = script("deploy.sh", FAKE_MARKER="assistant-startup: failed: make-up release=abc")
    assert result.returncode != 0
    assert "failed: make-up" in result.stderr


def test_no_marker_in_time_fails_the_deployment(script: Script) -> None:
    result = script("deploy.sh", FAKE_MARKER="still working", ROLLOUT_TIMEOUT="0")
    assert result.returncode != 0
    assert "did not finish" in result.stderr


def test_a_failed_rollout_fails_the_deployment(script: Script) -> None:
    assert script("deploy.sh", FAKE_EXISTING="222", FAKE_SSH_EXIT="1").returncode != 0


@pytest.mark.parametrize("change", ["must be replaced", "will be destroyed"])
def test_a_change_that_would_delete_the_database_is_refused(
    script: Script, calls: Calls, change: str
) -> None:
    plan = f"  # google_compute_instance.vm {change}"
    result = script("deploy.sh", FAKE_PLAN=plan, FAKE_EXISTING="111")
    assert result.returncode != 0
    assert "database" in result.stderr
    assert not [call for call in calls() if " apply" in call]
    assert script("deploy.sh", "--allow-replace", FAKE_PLAN=plan).returncode == 0


def test_a_metric_that_is_not_known_yet_is_waited_for(script: Script, calls: Calls) -> None:
    result = script("deploy.sh", FAKE_APPLY_ERROR="Cannot find metric that matches type = x")
    assert result.returncode == 0, result.stderr
    assert len([call for call in calls() if " apply" in call]) == 2


def test_any_other_terraform_error_stops_the_deployment(script: Script, calls: Calls) -> None:
    assert script("deploy.sh", FAKE_APPLY_ERROR="quota exceeded").returncode != 0
    assert not [call for call in calls() if "secrets versions add" in call]


# ------------------------------------------------------------------------------ the others


def test_destroy_wants_the_project_id_typed(script: Script, calls: Calls) -> None:
    for typed in ("", "y\n", "other\n"):
        assert script("destroy.sh", stdin=typed).returncode != 0
    assert not [call for call in calls() if " destroy" in call]
    assert script("destroy.sh", stdin="my-project\n").returncode == 0
    assert [call for call in calls() if " destroy" in call]


def test_destroy_can_skip_the_question(script: Script, calls: Calls) -> None:
    result = script("destroy.sh", "--yes")
    assert result.returncode == 0
    assert [call for call in calls() if " destroy" in call]
    assert "APIs" in result.stdout


def test_the_tunnel_forwards_the_ports_of_the_env_file(script: Script, calls: Calls) -> None:
    result = script("tunnel.sh", settings={"DASHBOARD_PORT": "8001"})
    assert result.returncode == 0, result.stderr
    assert "http://localhost:8001" in result.stdout
    assert "http://localhost:8080" in result.stdout
    call = calls()[-1]
    assert "-L 127.0.0.1:8001:127.0.0.1:8001 -L 127.0.0.1:8080:127.0.0.1:8080" in call
    assert "55432" not in call
    script("tunnel.sh", "--db")
    assert "-L 127.0.0.1:55432:127.0.0.1:55432" in calls()[-1]


def test_the_status_shows_the_containers_and_the_last_result(script: Script, calls: Calls) -> None:
    result = script("status.sh")
    assert result.returncode == 0, result.stderr
    assert "assistant-startup: ok release=abc" in result.stdout
    assert [call for call in calls() if "compute ssh" in call and " ps -a" in call]


def test_the_logs_are_the_workers(script: Script, calls: Calls) -> None:
    assert script("logs.sh").returncode == 0
    assert "gcplogs-docker-driver" in calls()[-1]
    assert "email-assistant-worker" in calls()[-1]
