#!/usr/bin/env bash
# The worker's latest log lines from Cloud Logging, oldest first.
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

require_tools gcloud terraform
load_instance
filter="logName=\"projects/$PROJECT/logs/gcplogs-docker-driver\" AND jsonPayload.container.name:\"email-assistant-worker\""
gcloud logging read "$filter" --project="$PROJECT" --freshness="${SINCE:-1d}" --limit="${LINES_SHOWN:-100}" \
  --order=desc --format='value(jsonPayload.message)' |
  awk '{ line[NR] = $0 } END { for (i = NR; i > 0; i--) print line[i] }'
