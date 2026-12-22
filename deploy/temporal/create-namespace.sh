#!/bin/sh
# Waits for the Temporal server and makes sure the namespace exists and keeps finished runs for
# TEMPORAL_RETENTION_DAYS. Safe to run again: it only changes what differs.
set -eu

NAMESPACE="${DEFAULT_NAMESPACE:-email-assistant}"
ADDRESS="${TEMPORAL_ADDRESS:-temporal:7233}"
MAX_ATTEMPTS="${MAX_ATTEMPTS:-30}"
SLEEP_SECONDS="${SLEEP_SECONDS:-5}"
RETENTION_DAYS="${TEMPORAL_RETENTION_DAYS:-30}"

# At most three digits, so that the comparison below never sees a number it cannot hold.
case "$RETENTION_DAYS" in
  *[!0-9]* | 0* | ????*) valid=no ;;
  *) valid=yes ;;
esac
if [ "$valid" = no ] || [ "$RETENTION_DAYS" -gt 365 ]; then
  echo "TEMPORAL_RETENTION_DAYS must be a whole number from 1 to 365"
  exit 1
fi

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

# The retention of the namespace, such as 2592000s; empty when it cannot be read.
stored_retention() {
  printf '%s\n' "$description" |
    sed -n 's/.*"workflowExecutionRetentionTtl": *"\([^"]*\)".*/\1/p'
}

# When describe fails, the namespace is missing or the server is still busy. Creating it settles
# the first case; for the second both are tried again.
attempt=1
until description="$(temporal operator namespace describe -n "$NAMESPACE" --address "$ADDRESS" -o json 2>/dev/null)"; do
  if temporal operator namespace create -n "$NAMESPACE" --retention "${RETENTION_DAYS}d" \
    --address "$ADDRESS" >/dev/null 2>&1; then
    echo "Namespace '$NAMESPACE' created, finished runs are kept for $RETENTION_DAYS days"
    exit 0
  fi
  if [ "$attempt" -ge "$MAX_ATTEMPTS" ]; then
    echo "Could not create namespace '$NAMESPACE' after $MAX_ATTEMPTS attempts"
    exit 1
  fi
  attempt=$((attempt + 1))
  sleep "$SLEEP_SECONDS"
done

if [ "$(stored_retention)" = "$((RETENTION_DAYS * 86400))s" ]; then
  echo "Namespace '$NAMESPACE' exists, finished runs are kept for $RETENTION_DAYS days"
  exit 0
fi
attempt=1
until error="$(temporal operator namespace update -n "$NAMESPACE" --retention "${RETENTION_DAYS}d" \
  --address "$ADDRESS" 2>&1)"; do
  if [ "$attempt" -ge "$MAX_ATTEMPTS" ]; then
    echo "Could not set the retention of namespace '$NAMESPACE' after $MAX_ATTEMPTS attempts: $error"
    exit 1
  fi
  attempt=$((attempt + 1))
  sleep "$SLEEP_SECONDS"
done
echo "Namespace '$NAMESPACE' exists, finished runs are now kept for $RETENTION_DAYS days"
