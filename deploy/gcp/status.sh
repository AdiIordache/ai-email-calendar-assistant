#!/usr/bin/env bash
# The state of the VM, of its containers, and the result of the last start or rollout.
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

require_tools gcloud terraform
load_instance
state="$(gcloud compute instances describe "$INSTANCE" --project="$PROJECT" --zone="$ZONE" --format='value(status)')"
say "VM $INSTANCE ($ZONE): $state"
marker="$(startup_marker)"
say "Last start: ${marker:-no result on the serial console yet}"
vm_ssh --command='sudo cat /opt/assistant/last-startup; sudo docker compose -p email-assistant ps -a' ||
  die "The VM did not show its containers; the error is above."
