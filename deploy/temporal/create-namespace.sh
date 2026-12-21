#!/bin/sh
# Waits for the Temporal server and makes sure the namespace exists.
set -eu

NAMESPACE="${DEFAULT_NAMESPACE:-default}"
ADDRESS="${TEMPORAL_ADDRESS:-temporal:7233}"
MAX_ATTEMPTS="${MAX_ATTEMPTS:-30}"
SLEEP_SECONDS="${SLEEP_SECONDS:-5}"

# Use the server's IP address. With a host name the command-line client first asks DNS for a
# load-balancer record, and on some Docker setups that lookup alone outlasts its connection
# deadline.
resolve() {
  host="${ADDRESS%:*}"
  port="${ADDRESS##*:}"
  ip="$(getent hosts "$host" 2>/dev/null | awk '{print $1; exit}')"
  if [ -n "$ip" ]; then
    ADDRESS="$ip:$port"
  fi
}

attempt=1
until resolve && temporal operator cluster health --address "$ADDRESS" >/dev/null 2>&1; do
  if [ "$attempt" -ge "$MAX_ATTEMPTS" ]; then
    echo "Temporal did not become healthy after $MAX_ATTEMPTS attempts"
    exit 1
  fi
  echo "Temporal is not ready yet ($attempt/$MAX_ATTEMPTS)"
  attempt=$((attempt + 1))
  sleep "$SLEEP_SECONDS"
done

attempt=1
until temporal operator namespace describe -n "$NAMESPACE" --address "$ADDRESS" >/dev/null 2>&1; do
  if temporal operator namespace create -n "$NAMESPACE" --address "$ADDRESS" >/dev/null 2>&1; then
    echo "Namespace '$NAMESPACE' created"
    exit 0
  fi
  if [ "$attempt" -ge "$MAX_ATTEMPTS" ]; then
    echo "Could not create namespace '$NAMESPACE' after $MAX_ATTEMPTS attempts"
    exit 1
  fi
  attempt=$((attempt + 1))
  sleep "$SLEEP_SECONDS"
done
echo "Namespace '$NAMESPACE' exists"
