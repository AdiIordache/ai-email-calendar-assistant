#!/usr/bin/env bash
# Opens the dashboard and the Temporal UI of the VM on localhost, until Ctrl-C.
set -euo pipefail
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

case "${1:-}" in
  "" | --db) ;;
  *) die "Usage: tunnel.sh [--db]" ;;
esac
require_tools gcloud terraform
load_deployment
load_instance

ports=("$DASHBOARD_PORT" "$TEMPORAL_UI_PORT")
say "Dashboard:    http://localhost:$DASHBOARD_PORT"
say "Temporal UI:  http://localhost:$TEMPORAL_UI_PORT"
if [ "${1:-}" = --db ]; then
  db_port="$(port_value POSTGRES_PORT "$ENV_FILE")"
  ports+=("$db_port")
  say "PostgreSQL:   localhost:$db_port (user assistant, database assistant)"
fi
forwards=()
for port in "${ports[@]}"; do forwards+=(-L "127.0.0.1:$port:127.0.0.1:$port"); done
say "Open while this runs; stop it with Ctrl-C. If a port is taken, a local stack may be running: make down"
vm_ssh -- -N -o ExitOnForwardFailure=yes "${forwards[@]}"
