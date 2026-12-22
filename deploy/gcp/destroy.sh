#!/usr/bin/env bash
# Removes everything deploy.sh created, the database included.
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

case "${1:-}" in
  "" | --yes) ;;
  *) die "Usage: destroy.sh [--yes]" ;;
esac
require_tools gcloud terraform
load_deployment
# What is deployed counts, not what .env says now. Without a VM, after a failed deployment or an
# interrupted destroy, there can still be something to remove.
deployed="$(tf_output project_id)"
[ -z "$deployed" ] || [ "$deployed" = "$PROJECT" ] ||
  die "This folder deployed to $deployed, but .env names $PROJECT. Correct GCP_PROJECT_ID first."
[ -n "$PROJECT" ] || die "GCP_PROJECT_ID is empty in .env"

# The label is the one of the schedule in main.tf, so snapshots that a person made are not found.
# Anchored, because "=" also matches a longer label in some versions of gcloud.
filter='labels.created-by~^email-assistant-schedule$'
delete_by_hand="  gcloud compute snapshots list --project=$PROJECT --filter='$filter'
  gcloud compute snapshots delete <names> --project=$PROJECT"

if [ -z "$(terraform -chdir="$GCP_DIR" state list 2>/dev/null)" ]; then
  die "This folder has no record of a deployment (no Terraform state), so nothing was deleted. A deployment from another folder must be destroyed there. To see whether a VM is left:
  gcloud compute instances list --project=$PROJECT
If no VM is left, daily snapshots may be, and they cost money. List them, then delete them by name:
$delete_by_hand"
fi

if [ "${1:-}" != --yes ]; then
  say "This deletes the VM with its database (audit trail, approvals, workflow history) and the daily"
  say "snapshots of it, the uploaded configuration and the release bucket in the project $PROJECT."
  say "It cannot be undone."
  printf 'Type the project id to go on: '
  IFS= read -r answer || answer=""
  [ "$answer" = "$PROJECT" ] || die "Nothing was deleted."
fi
tf init -input=false
tf destroy -input=false -auto-approve "${TF_VARS[@]}"

# The scheduled snapshots are not in the Terraform state. Last, because they are the only backup
# until the VM is really gone.
left_over="Terraform removed the deployment, but daily snapshots may be left, and they cost money. List them, then delete them by name:
$delete_by_hand"

# Never the backup of a disk that still exists: another folder may have deployed to this project,
# or the disk stayed behind after a restore. Google may show a deleted disk for a moment.
tries=6
while true; do
  disk="$(gcloud compute disks list --project="$PROJECT" --filter='name~^email-assistant$' --format='value(name)')" ||
    die "$left_over"
  [ -n "$disk" ] || break
  tries=$((tries - 1))
  [ "$tries" -gt 0 ] || die "Terraform removed what this folder deployed, but $PROJECT still has a disk named email-assistant, so its daily snapshots were kept. Look at it:
  gcloud compute disks list --project=$PROJECT
If another deployment uses it, all is well. If not, it costs money. Delete it, then its snapshots:
  gcloud compute disks delete email-assistant --project=$PROJECT --zone=<zone>
$delete_by_hand"
  sleep 10
done

found="$(gcloud compute snapshots list --project="$PROJECT" --filter="$filter" --format='value(name)')" ||
  die "$left_over"
snapshots=()
while IFS= read -r name; do
  if [ -n "$name" ]; then snapshots+=("$name"); fi
done <<<"$found"
if [ "${#snapshots[@]}" -gt 0 ]; then
  gcloud compute snapshots delete "${snapshots[@]}" --project="$PROJECT" || die "$left_over"
fi

say ""
say "Daily snapshots deleted: ${#snapshots[@]}."
say "Everything the deployment created is gone. Left as they are: the"
say "project $PROJECT and the APIs that were enabled in it (they cost nothing by themselves), the log"
say "lines until they expire, and disk snapshots that you made by hand (they cost money)."
