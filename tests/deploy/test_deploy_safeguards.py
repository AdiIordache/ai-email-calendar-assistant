"""The deployment scripts when something is missing, interrupted or aimed at the wrong project."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tests.deploy.conftest import GCP, ROOT, Run, Stub
from tests.deploy.test_deploy_script import COMPLETE, GCLOUD, Calls, Script, calls, script
from tests.deploy.test_terraform import _blocks

__all__ = ["calls", "script"]  # fixtures


# ------------------------------------------------------------------ nothing is deployed yet


@pytest.mark.parametrize("name", ["status.sh", "tunnel.sh", "logs.sh"])
def test_without_a_deployment_no_command_goes_to_the_cloud(
    script: Script, calls: Calls, name: str
) -> None:
    """Terraform prints its "no outputs" warning on stdout; it is not the name of a VM."""
    result = script(name, FAKE_NO_OUTPUTS="1")
    assert result.returncode != 0
    assert "Nothing is deployed" in result.stderr
    assert not [call for call in calls() if call.startswith("gcloud")]


def test_a_half_made_deployment_without_outputs_can_be_destroyed(
    script: Script, calls: Calls
) -> None:
    result = script("destroy.sh", "--yes", FAKE_NO_OUTPUTS="1")
    assert result.returncode == 0, result.stderr
    assert [call for call in calls() if " destroy" in call]


def test_destroy_without_a_state_does_not_claim_that_everything_is_gone(
    script: Script, calls: Calls
) -> None:
    result = script("destroy.sh", "--yes", FAKE_NO_STATE="1", FAKE_NO_OUTPUTS="1")
    assert result.returncode != 0
    assert "is gone" not in result.stdout
    assert "--project=my-project" in result.stderr  # how to look for what is left
    assert not [call for call in calls() if " destroy" in call]


# ------------------------------------------------------------------ the right project


@pytest.mark.parametrize("name", ["deploy.sh", "destroy.sh", "status.sh", "tunnel.sh", "logs.sh"])
def test_the_default_project_of_gcloud_is_never_used(
    script: Script, scratch: Path, name: str
) -> None:
    script(name, *(["--yes"] if name == "destroy.sh" else []))
    assert set((scratch / "calls.projects").read_text().split()) == {"my-project"}


def test_the_commands_in_the_readme_name_the_project() -> None:
    text = (GCP / "README.md").read_text(encoding="utf-8")
    commands = re.findall(r"`(gcloud compute [^`]*)`", text)
    assert len(commands) >= 3
    assert all("--project=" in command for command in commands), commands


# ------------------------------------------------------------------ the plan and the apply


@pytest.mark.parametrize(
    "change",
    ["is tainted, so must be replaced", "will be replaced, as requested", "must be replaced"],
)
def test_every_wording_of_a_replaced_vm_is_refused(
    script: Script, calls: Calls, change: str
) -> None:
    plan = f"  # google_compute_instance.vm {change}"
    assert script("deploy.sh", FAKE_PLAN=plan, FAKE_EXISTING="1").returncode != 0
    assert not [call for call in calls() if " apply" in call]


def test_resources_that_terraform_does_not_know_are_explained(script: Script) -> None:
    """The state file was lost, or another clone deployed: continuing cannot repair that."""
    error = "Error creating Network: googleapi: Error 409: ... already exists, alreadyExists"
    result = script("deploy.sh", FAKE_APPLY_ERROR=error)
    assert result.returncode != 0
    assert "state" in result.stderr
    assert "it continues" not in result.stderr


def test_ctrl_c_lets_terraform_finish_and_save_its_state(stub: Stub, scratch: Path) -> None:
    """Terraform waits for a VM that is being created. Killed by a closed pipe before it wrote
    its state, it would leave a VM that costs money and that destroy does not know."""
    stub("gcloud", GCLOUD)
    stub(
        "terraform",
        """
shift
case "$1" in
  show) echo "# google_compute_instance.vm will be created" ;;
  apply)
    trap 'echo interrupted' INT
    touch "$CALLS.applying"
    for _ in 1 2 3 4 5 6 7 8 9 10; do sleep 0.2; echo "still creating"; done
    touch "$CALLS.saved"; exit 1 ;;
esac""",
    )
    env_file = scratch / "test.env"
    env_file.write_text("".join(f"{key}='{value}'\n" for key, value in COMPLETE.items()))
    process = subprocess.Popen(  # noqa: S603
        ["bash", str(GCP / "deploy.sh")],  # noqa: S607
        env={
            "PATH": f"{scratch / 'bin'}:{os.environ['PATH']}",
            "HOME": str(scratch),
            "TMPDIR": str(scratch),
            "ENV_FILE": str(env_file),
            "CALLS": str(scratch / "calls"),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    deadline = time.monotonic() + 30
    while not (scratch / "calls.applying").exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    os.killpg(process.pid, signal.SIGINT)  # what Ctrl-C does: the whole group gets it
    process.communicate(timeout=30)
    assert process.returncode != 0
    assert (scratch / "calls.saved").exists()


# ------------------------------------------------------------------ the marker


def test_the_marker_is_found_among_the_binary_output_of_the_firmware(run: Run, stub: Stub) -> None:
    stub("gcloud", r"printf 'BIOS \000\001\377\nx: assistant-startup: ok release=abc\r\n'")
    code = '. "$1"; INSTANCE=a PROJECT=b ZONE=c; startup_marker'
    result = run("bash", "-c", code, "-", GCP / "lib.sh", env={"LC_ALL": "en_US.UTF-8"})
    assert result.stdout.strip() == "assistant-startup: ok release=abc"


# ------------------------------------------------------------------ Terraform


def test_the_apis_for_the_service_account_and_its_roles_are_enabled_first() -> None:
    """A new project has neither: creating the service account would fail."""
    (services,) = _blocks("google_project_service")
    assert "iam.googleapis.com" in services
    assert "cloudresourcemanager.googleapis.com" in services
    (account,) = _blocks("google_service_account")
    assert re.search(r"depends_on\s*=\s*\[google_project_service\.required\]", account)


def test_the_bucket_keeps_nothing_that_costs_money_after_destroy() -> None:
    (bucket,) = _blocks("google_storage_bucket")
    assert re.search(r"soft_delete_policy \{\s*retention_duration_seconds\s*=\s*0\s*\}", bucket)


def test_the_ingress_rule_is_the_only_firewall_of_any_kind() -> None:
    text = "\n".join(file.read_text(encoding="utf-8") for file in GCP.glob("*.tf"))
    kinds = set(re.findall(r'resource "(google_compute_\w+)"', text))
    assert kinds == {
        "google_compute_network",
        "google_compute_subnetwork",
        "google_compute_firewall",
        "google_compute_instance",
        "google_compute_resource_policy",  # the daily snapshots
        "google_compute_disk_resource_policy_attachment",
    }


def test_destroy_leaves_the_apis_of_the_project_enabled() -> None:
    (services,) = _blocks("google_project_service")
    assert re.search(r"disable_on_destroy\s*=\s*false", services)


def test_a_new_debian_image_does_not_replace_the_vm() -> None:
    (vm,) = _blocks("google_compute_instance")
    ignored = r"ignore_changes\s*=\s*\[boot_disk\[0\]\.initialize_params\[0\]\.image\]"
    assert re.search(ignored, vm)


def test_destroy_refuses_when_env_names_another_project(script: Script, calls: Calls) -> None:
    result = script("destroy.sh", "--yes", settings={"GCP_PROJECT_ID": "other-project"})
    assert result.returncode != 0
    assert "my-project" in result.stderr
    assert not [call for call in calls() if " destroy" in call]


# ------------------------------------------------------------------ the tests themselves


@pytest.mark.parametrize("tool", ["gcloud", "terraform"])
def test_no_test_can_reach_an_installed_cloud_tool(
    run: Run, scratch: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    """A test that forgets its fake must not talk to a real project."""
    installed = scratch / "installed"
    installed.mkdir()
    (installed / tool).write_text("#!/bin/bash\necho reached the installed one\n")
    (installed / tool).chmod(0o755)
    monkeypatch.setenv("PATH", f"{installed}:{os.environ['PATH']}")
    result = run("bash", "-c", tool)
    assert result.returncode != 0
    assert "reached" not in result.stdout


# ------------------------------------------------------------------ make up says what failed

GCPLOGS_ERROR = (
    "Error response from daemon: failed to create task for container: failed to initialize "
    "logging driver: unable to connect or authenticate with Google Cloud Logging"
)


@pytest.mark.parametrize(
    ("output", "names_env"),
    [
        (GCPLOGS_ERROR, False),
        ("FAILED   configuration: LLM_MODEL is empty", True),
    ],
)
def test_make_up_blames_the_env_file_only_for_a_wrong_configuration(
    run: Run, stub: Stub, scratch: Path, output: str, names_env: bool
) -> None:
    stub("docker", f"case \"$*\" in *' run '*) echo '{output}'; exit 1 ;; esac")
    (scratch / ".env").touch()
    result = run("make", "-f", ROOT / "Makefile", "up", cwd=scratch)
    assert result.returncode != 0
    assert output in result.stdout
    assert ("Correct .env" in result.stdout) is names_env
    assert "No service was started or changed" in result.stdout


def test_the_readme_names_the_default_network_and_how_to_delete_it() -> None:
    text = " ".join((GCP / "README.md").read_text(encoding="utf-8").split())
    security = text.split("## Security")[1].split("## Logs")[0]
    assert "gcloud compute networks delete default --project=<id>" in security
    assert "gcloud compute firewall-rules delete default-allow-" in security
