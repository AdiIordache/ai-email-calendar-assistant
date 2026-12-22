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

if [ "${1:-}" != --yes ]; then
  say "This deletes the VM with its database (audit trail, approvals, workflow history), the uploaded"
  say "configuration and the release bucket in the project $PROJECT. It cannot be undone."
  printf 'Type the project id to go on: '
  IFS= read -r answer || answer=""
  [ "$answer" = "$PROJECT" ] || die "Nothing was deleted."
fi
tf init -input=false
tf destroy -input=false -auto-approve "${TF_VARS[@]}"
say ""
say "Everything the deployment created is gone. Left as they are: the project $PROJECT and the APIs"
say "that were enabled in it (they cost nothing by themselves), and the log lines until they expire."
