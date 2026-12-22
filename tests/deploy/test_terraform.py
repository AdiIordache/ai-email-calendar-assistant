"""What the Terraform code, the compose override and the scripts must and must not contain."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from tests.deploy.conftest import GCP, ROOT, Run

OVERRIDE = GCP / "docker-compose.gcp.yml"
SCRIPTS = sorted(GCP.glob("*.sh"))
TERRAFORM_FILES = sorted(GCP.glob("*.tf"))


def _terraform() -> str:
    lines = "\n".join(file.read_text(encoding="utf-8") for file in TERRAFORM_FILES)
    return re.sub(r"(?m)^\s*#.*$", "", lines)


def _blocks(kind: str) -> list[str]:
    """The text of every resource of a type. The files are formatted: a block ends at ``}``."""
    return re.findall(rf'(?ms)^resource "{kind}" "\w+" \{{\n(.*?)^\}}', _terraform())


def test_only_the_iap_range_may_connect_and_only_to_ssh() -> None:
    (rule,) = _blocks("google_compute_firewall")
    assert re.search(r'source_ranges\s*=\s*\["35\.235\.240\.0/20"\]', rule)
    assert re.findall(r"ports\s*=\s*(.*)", rule) == ['["22"]']
    assert "target_tags" in rule
    assert "0.0.0.0/0" not in _terraform()
    assert "::/0" not in _terraform()


def test_no_default_network() -> None:
    (network,) = _blocks("google_compute_network")
    assert re.search(r"auto_create_subnetworks\s*=\s*false", network)
    assert not re.search(r'network\s*=\s*"default"', _terraform())


def test_the_vm_is_locked_down_and_a_new_script_does_not_replace_it() -> None:
    (vm,) = _blocks("google_compute_instance")
    assert re.search(r'enable-oslogin\s*=\s*"TRUE"', vm)
    assert re.search(r'block-project-ssh-keys\s*=\s*"TRUE"', vm)
    assert re.search(r"enable_secure_boot\s*=\s*true", vm)
    # A change of metadata_startup_script would replace the VM, and with it the database.
    assert "metadata_startup_script" not in vm
    assert re.search(r"startup-script\s*=\s*file\(", vm)
    assert "ignore_changes" in vm


def test_the_service_account_has_the_four_narrow_roles_only() -> None:
    assert set(re.findall(r'"(roles/[\w.]+)"', _terraform())) == {
        "roles/logging.logWriter",
        "roles/monitoring.metricWriter",
        "roles/secretmanager.secretAccessor",
        "roles/storage.objectViewer",
    }


def test_the_release_bucket_is_private() -> None:
    (bucket,) = _blocks("google_storage_bucket")
    assert re.search(r"uniform_bucket_level_access\s*=\s*true", bucket)
    assert re.search(r'public_access_prevention\s*=\s*"enforced"', bucket)


def test_no_secret_value_goes_through_terraform() -> None:
    text = _terraform()
    assert "google_secret_manager_secret_version" not in text
    assert re.findall(r"file\w*\((.*?)\)", text) == ['"${path.module}/startup.sh"']
    assert not re.search(r"(?i)password|api_key|refresh_token|client_secret", text)


def test_the_metric_counts_good_polls_however_docker_delivers_the_line() -> None:
    (metric,) = _blocks("google_logging_metric")
    assert 'jsonPayload.event="poll_completed"' in metric
    assert 'jsonPayload.outcome="ok"' in metric
    assert "jsonPayload.message" in metric
    assert "textPayload" in metric


def test_the_override_only_changes_where_the_logs_go() -> None:
    text = OVERRIDE.read_text(encoding="utf-8")
    assert "ports:" not in text
    base = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    services = re.findall(
        r"(?m)^  ([\w-]+):$", base.split("\nservices:\n")[1].split("\nvolumes:")[0]
    )
    services.remove("mcp")  # optional, and not started in the cloud
    services.remove("report")  # keeps no log: it prints senders and subjects
    assert len(services) == 7
    assert re.findall(r"(?m)^  ([\w-]+):", text.split("\nservices:\n")[1]) == services


def test_compose_accepts_the_override(run: Run, scratch: Path) -> None:
    """Merged by compose itself: gcplogs refuses the json-file options of the base file."""
    docker = shutil.which("docker")
    if (
        docker is None
        or subprocess.run([docker, "compose", "version"], capture_output=True).returncode  # noqa: S603
    ):
        pytest.skip("docker compose is not installed")
    project = scratch / "project"
    project.mkdir()
    for file in (ROOT / "docker-compose.yml", OVERRIDE):
        shutil.copy(file, project)
    (project / ".env").write_text("POSTGRES_PASSWORD=a\nAPP_DB_PASSWORD=b\n")
    result = run("docker", "compose", "-f", "docker-compose.yml", "-f", OVERRIDE.name,
                 "config", cwd=project, env={"HOME": os.environ["HOME"]})  # fmt: skip
    assert result.returncode == 0, result.stderr
    merged = result.stdout.split("\nx-")[0]  # the anchors are printed too, as written
    assert len(re.findall(r"    logging:\n      driver: gcplogs\n", merged)) == 7
    assert "json-file" not in merged
    assert "max-size" not in merged
    assert set(re.findall(r"host_ip: (.*)", result.stdout)) == {"127.0.0.1"}


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda path: path.name)
def test_every_script_is_valid_bash(run: Run, script: Path) -> None:
    result = run("bash", "-n", script)
    assert result.returncode == 0, result.stderr


def test_shellcheck_has_nothing_to_say(run: Run) -> None:
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck is not installed")
    result = run("shellcheck", "-x", "--source-path", GCP, *SCRIPTS)
    assert result.returncode == 0, result.stdout


# The installed one, by its path. Only for fmt, init without a backend, and validate: these need
# no account and reach no project.
TERRAFORM = shutil.which("terraform") or ""
needs_terraform = pytest.mark.skipif(not TERRAFORM, reason="terraform is not installed")


@needs_terraform
def test_the_terraform_code_is_formatted(run: Run) -> None:
    result = run(TERRAFORM, "fmt", "-check", "-diff", GCP)
    assert result.returncode == 0, result.stdout


@needs_terraform
def test_the_terraform_code_is_valid(run: Run, scratch: Path) -> None:
    """Downloads the provider once, into a cache inside the repository."""
    cache = ROOT / ".pytest_cache" / "terraform-plugins"
    cache.mkdir(parents=True, exist_ok=True)
    # Terraform talks to the provider over a socket there; the scratch folder's path is too long.
    temporary = tempfile.gettempdir()
    env = {"TF_DATA_DIR": str(scratch / "tf"), "TF_PLUGIN_CACHE_DIR": str(cache),
           "TMPDIR": temporary}  # fmt: skip
    init = run(TERRAFORM, f"-chdir={GCP}", "init", "-backend=false", "-input=false",
               "-lockfile=readonly", env=env)  # fmt: skip
    if init.returncode and "registry.terraform.io" in init.stderr:
        pytest.skip("the Terraform registry cannot be reached")
    assert init.returncode == 0, init.stderr
    result = run(TERRAFORM, f"-chdir={GCP}", "validate", env=env)
    assert result.returncode == 0, result.stdout + result.stderr


def test_make_help_lists_the_cloud_targets_next_to_the_others(run: Run) -> None:
    result = run("make", "help")
    assert result.returncode == 0, result.stderr
    names = {line.split()[0] for line in result.stdout.splitlines()}
    assert {"up", "deploy", "deploy-check", "destroy", "tunnel", "cloud-status"} <= names
    assert not [name for name in names if "/" in name or "Makefile" in name]
