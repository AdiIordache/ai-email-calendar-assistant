"""The daily snapshots of the VM's disk, which are the backup of the database."""

from __future__ import annotations

import re

import pytest

from tests.deploy.conftest import GCP
from tests.deploy.test_deploy_script import Calls, Script, calls, script
from tests.deploy.test_terraform import _blocks, _terraform

__all__ = ["calls", "script"]  # fixtures

README = (GCP / "README.md").read_text(encoding="utf-8")
SNAPSHOTS = "email-assistant-europe-west3-a-1\nemail-assistant-europe-west3-a-2\n"


def _variable(name: str) -> str:
    match = re.search(rf'(?ms)^variable "{name}" \{{\n(.*?)^\}}', _terraform())
    assert match is not None
    return match[1]


# ------------------------------------------------------------------------------ the schedule


def test_one_snapshot_a_day_is_kept_for_seven_days_unless_a_variable_says_otherwise() -> None:
    (policy,) = _blocks("google_compute_resource_policy")
    assert re.search(r"daily_schedule", policy)
    assert "var.snapshots_per_day" in policy
    assert re.search(r"max_retention_days\s*=\s*var\.snapshot_retention_days", policy)
    assert re.search(r"default\s*=\s*1\n", _variable("snapshots_per_day"))
    assert re.search(r"default\s*=\s*7\n", _variable("snapshot_retention_days"))


def test_the_snapshots_do_not_outlive_their_time_when_the_disk_is_gone() -> None:
    """Google's default keeps them, and bills them, for ever."""
    (policy,) = _blocks("google_compute_resource_policy")
    assert re.search(r'on_source_disk_delete\s*=\s*"APPLY_RETENTION_POLICY"', policy)


def test_the_schedule_is_attached_from_outside_the_vm() -> None:
    """As an argument of the VM it would replace the VM, and with it the database."""
    (attachment,) = _blocks("google_compute_disk_resource_policy_attachment")
    assert re.search(r"disk\s*=\s*google_compute_instance\.vm\.name", attachment)
    (vm,) = _blocks("google_compute_instance")
    assert "resource_policies" not in vm


def test_a_new_disk_or_a_new_schedule_is_attached_again() -> None:
    (attachment,) = _blocks("google_compute_disk_resource_policy_attachment")
    (triggers,) = re.findall(r"(?s)replace_triggered_by\s*=\s*\[(.*?)\]", attachment)
    assert "google_compute_instance.vm.instance_id" in triggers
    assert "google_compute_resource_policy.snapshots.id" in triggers


# ------------------------------------------------------------------------------ deploy

ADDS_THE_SCHEDULE = """
  # google_compute_disk_resource_policy_attachment.snapshots will be created
  + resource "google_compute_disk_resource_policy_attachment" "snapshots" {
      + disk = "email-assistant"
      + name = "email-assistant-snapshots"
    }

  # google_compute_instance.vm will be updated in-place
  ~ resource "google_compute_instance" "vm" {
      ~ metadata = {
          ~ "startup-script" = "old" -> "new"
        }
    }

  # google_compute_resource_policy.snapshots will be created
  + resource "google_compute_resource_policy" "snapshots" {
      + name = "email-assistant-snapshots"
    }

Plan: 2 to add, 1 to change, 0 to destroy.
"""
CHANGES_THE_SCHEDULE = """
  # google_compute_disk_resource_policy_attachment.snapshots will be replaced due to changes in \
replace_triggered_by
  # google_compute_resource_policy.snapshots must be replaced
-/+ resource "google_compute_resource_policy" "snapshots" {

Plan: 2 to add, 0 to change, 2 to destroy.
"""


@pytest.mark.parametrize("plan", [ADDS_THE_SCHEDULE, CHANGES_THE_SCHEDULE])
def test_a_schedule_for_an_existing_vm_is_not_read_as_a_new_vm(
    script: Script, calls: Calls, plan: str
) -> None:
    result = script("deploy.sh", FAKE_PLAN=plan, FAKE_EXISTING="222")
    assert result.returncode == 0, result.stderr
    assert [call for call in calls() if " apply" in call]


def test_a_new_vm_is_still_refused_next_to_a_new_schedule(script: Script, calls: Calls) -> None:
    plan = ADDS_THE_SCHEDULE.replace("will be updated in-place", "must be replaced")
    assert script("deploy.sh", FAKE_PLAN=plan, FAKE_EXISTING="222").returncode != 0
    assert not [call for call in calls() if " apply" in call]


# ------------------------------------------------------------------------------ destroy


def test_destroy_deletes_the_snapshots_of_the_schedule_after_the_vm(
    script: Script, calls: Calls
) -> None:
    """After it: while the VM exists it may make another one, or destroy may fail."""
    result = script("destroy.sh", "--yes", FAKE_SNAPSHOTS=SNAPSHOTS)
    assert result.returncode == 0, result.stderr
    done = calls()
    (deleted,) = [call for call in done if "snapshots delete" in call]
    assert all(name in deleted for name in SNAPSHOTS.split())
    assert "--project=my-project" in deleted
    destroyed = next(index for index, call in enumerate(done) if " destroy" in call)
    listed = next(index for index, call in enumerate(done) if "snapshots list" in call)
    assert destroyed < listed < done.index(deleted)
    assert "Daily snapshots deleted: 2." in result.stdout


def test_destroy_asks_only_for_snapshots_with_the_label_of_the_schedule(
    script: Script, calls: Calls
) -> None:
    """Snapshots that a person made have no such label, so they stay."""
    script("destroy.sh", "--yes")
    (listed,) = [call for call in calls() if "snapshots list" in call]
    # Anchored: "=" also matches a longer label in some versions of gcloud.
    label = re.search(r"--filter=labels\.([\w-]+)~\^([\w-]+)\$ ", listed)
    assert label is not None
    (policy,) = _blocks("google_compute_resource_policy")
    assert re.search(rf'{label[1]}\s*=\s*"{label[2]}"', policy)


def test_destroy_without_snapshots_deletes_none(script: Script, calls: Calls) -> None:
    result = script("destroy.sh", "--yes")
    assert result.returncode == 0, result.stderr
    assert not [call for call in calls() if "snapshots delete" in call]
    assert "by hand" in result.stdout


@pytest.mark.parametrize("fake", ["FAKE_NO_SNAPSHOT_LIST", "FAKE_NO_SNAPSHOT_DELETE"])
def test_destroy_does_not_claim_snapshots_that_stayed(script: Script, fake: str) -> None:
    result = script("destroy.sh", "--yes", FAKE_SNAPSHOTS=SNAPSHOTS, **{fake: "1"})
    assert result.returncode != 0
    assert "is gone" not in result.stdout
    assert "gcloud compute snapshots" in result.stderr  # what to do now
    assert "--project=my-project" in result.stderr


def test_a_destroy_that_failed_keeps_the_backup(script: Script, calls: Calls) -> None:
    result = script("destroy.sh", "--yes", FAKE_SNAPSHOTS=SNAPSHOTS, FAKE_DESTROY_ERROR="1")
    assert result.returncode != 0
    assert not [call for call in calls() if "snapshots delete" in call]


def test_destroy_without_a_state_says_how_to_find_snapshots(script: Script, calls: Calls) -> None:
    """Also the second run after an interrupted one. It deletes none by itself: without a state it
    cannot know whether they are the backup of a VM that still runs."""
    result = script("destroy.sh", "--yes", FAKE_NO_STATE="1", FAKE_SNAPSHOTS=SNAPSHOTS)
    assert result.returncode != 0
    assert "gcloud compute snapshots list --project=my-project --filter=" in result.stderr
    assert "gcloud compute snapshots delete" in result.stderr
    assert not [call for call in calls() if "snapshots delete" in call]


def test_the_backup_of_a_disk_that_still_exists_is_never_deleted(
    script: Script, calls: Calls
) -> None:
    """A half-made deployment has no outputs, so .env may name a project where another folder's
    deployment runs. And after a restore the disk may have stayed behind, which costs money."""
    result = script(
        "destroy.sh",
        "--yes",
        FAKE_SNAPSHOTS=SNAPSHOTS,
        FAKE_DISKS="email-assistant",
        FAKE_NO_OUTPUTS="1",
    )
    assert result.returncode != 0
    assert not [call for call in calls() if "snapshots delete" in call]
    assert "is gone" not in result.stdout
    assert "gcloud compute disks list --project=my-project" in result.stderr


def test_a_disk_that_cannot_be_looked_for_keeps_its_backup(script: Script, calls: Calls) -> None:
    result = script("destroy.sh", "--yes", FAKE_SNAPSHOTS=SNAPSHOTS, FAKE_NO_DISK_LIST="1")
    assert result.returncode != 0
    assert not [call for call in calls() if "snapshots delete" in call]
    assert "gcloud compute snapshots list" in result.stderr


def test_a_disk_that_google_is_still_deleting_is_waited_for(script: Script) -> None:
    result = script("destroy.sh", "--yes", FAKE_SNAPSHOTS=SNAPSHOTS, FAKE_DISK_GOES="1")
    assert result.returncode == 0, result.stderr
    assert "Daily snapshots deleted: 2." in result.stdout


# ------------------------------------------------------------------------------ the guide


def test_the_restore_commands_name_the_project_and_keep_the_name_of_the_disk() -> None:
    """Terraform attaches the schedule to the disk by its name."""
    restore = README.split("## Restore")[1].split("\n## ")[0]
    block = restore.split("```")[1].replace("\\\n", " ")
    commands = [line for line in block.splitlines() if line.startswith("gcloud")]
    assert commands
    assert all("--project=" in command for command in commands), commands
    (create,) = [command for command in commands if "disks create" in command]
    assert "disks create email-assistant " in create
    (vm,) = _blocks("google_compute_instance")
    size = re.search(r"size\s*=\s*(\d+)", vm)
    kind = re.search(r'type\s*=\s*"([\w-]+)"', vm)
    assert size is not None
    assert kind is not None
    assert f"--size={size[1]}GB" in create
    assert f"--type={kind[1]}" in create


def test_the_restore_guide_warns_before_the_first_command() -> None:
    restore = README.split("## Restore")[1].split("\n## ")[0]
    before = " ".join(restore.split("```")[0].split())
    assert "may answer it a second time" in before
    assert "have not been run" in before
    assert "one at a time" in before  # pasted together, a failed copy would not stop the deletion


def test_the_guide_says_that_snapshots_hold_the_secrets_too() -> None:
    security = " ".join(README.split("## Security")[1].split("\n## ")[0].split())
    assert "snapshots" in security
