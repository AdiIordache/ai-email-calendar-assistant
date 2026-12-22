#!/usr/bin/env bash
# Tests the running compose stack from end to end and changes nothing: `make stack-check`.
# Prints one line per check; exit code 0 when all pass, 1 otherwise. Needs only bash, docker
# and curl. The last check waits for a new poll, so a run takes up to two poll intervals.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

read -r -a compose <<<"${COMPOSE:-docker compose}"
long_running=(postgresql temporal temporal-ui worker)
one_shot=(temporal-schema temporal-namespace migrate)
failures=0

ok() { printf 'ok       %s\n' "$*"; }
failed() {
  printf 'FAILED   %s\n' "$*"
  failures=$((failures + 1))
}
finish() {
  echo
  if [ "$failures" -gt 0 ]; then
    echo "$failures check(s) failed."
    exit 1
  fi
  echo "The stack works."
  exit 0
}

# --- every container is in the state it should be in
if ! states="$("${compose[@]}" ps -a --format '{{.Service}} {{.State}} {{.Health}} {{.ExitCode}}' 2>&1)"; then
  failed "docker compose ps: $states"
  finish
fi
for service in "${long_running[@]}"; do
  total="$(grep -c "^$service " <<<"$states")"
  healthy="$(grep -c "^$service running healthy " <<<"$states")"
  if [ "$total" -gt 0 ] && [ "$healthy" -eq "$total" ]; then
    ok "$service: $healthy healthy"
  else
    failed "$service: $healthy of $total containers healthy (0 of 0: not started)"
  fi
done
for service in "${one_shot[@]}"; do
  if grep -Eq "^$service exited +0$" <<<"$states"; then
    ok "$service: finished"
  else
    failed "$service: did not finish with exit code 0"
  fi
done
if ! grep -q "^worker running " <<<"$states"; then
  finish # the other checks ask the worker
fi

# --- the worker's own test: configuration, database, Temporal, Gmail, Calendar
if report="$("${compose[@]}" exec -T worker python -m assistant.worker --check 2>&1)"; then
  ok "worker --check"
else
  failed "worker --check"
fi
awk '{print "           " $0}' <<<"$report"

# --- the page, through its published port, as a person opens it
page() { # name, service, container port, path
  local address url
  address="$("${compose[@]}" port "$2" "$3" 2>/dev/null)"
  url="http://localhost:${address##*:}$4"
  if [ -n "$address" ] && curl -fsS --noproxy '*' --max-time 10 -o /dev/null "$url" 2>/dev/null; then
    ok "$1: $url"
  else
    failed "$1: no good answer from $url"
  fi
}
page "Temporal UI" temporal-ui 8080 /

# --- the report reads the database, as `make report` does
if "${compose[@]}" exec -T worker python -m assistant.report >/dev/null 2>&1; then
  ok "report"
else
  failed "report: make report shows the error"
fi

# --- a new poll, read from the logs. The clock is the containers': on a Mac it may differ.
since="$("${compose[@]}" exec -T worker date -u +%Y-%m-%dT%H:%M:%SZ)"
interval="$("${compose[@]}" exec -T worker python -c \
  'from assistant.config import Settings; print(Settings().poll_interval_seconds)')"
new_lines() { "${compose[@]}" logs --no-log-prefix --since "$since" "$@" 2>/dev/null; }
poll_ok() { grep -q '"event": "poll_completed".*"outcome": "ok"' <<<"$(new_lines worker)"; }

if [[ ! "$interval" =~ ^[0-9]+$ ]] || [ -z "$since" ]; then
  failed "poll: the worker does not say its poll interval"
else
  echo "         waiting for a poll, at most $((2 * interval + 10)) seconds"
  deadline=$((SECONDS + 2 * interval + 10)) # and ten seconds for the poll itself
  until poll_ok || [ "$SECONDS" -ge "$deadline" ]; do sleep 2; done
  if poll_ok; then
    ok "poll: completed with outcome ok"
  else
    outcomes="$(new_lines worker | grep '"event": "poll_completed"' |
      grep -Eo '"outcome": "[a-z_]+"' | sort -u | tr '\n' ' ')"
    failed "poll: none completed with outcome ok (seen: ${outcomes:-none})"
  fi
fi

# --- exactly one schedule starts the polls, however many workers run, and it is not paused
schedule_query='
import asyncio

from assistant.worker.connections import connect_temporal
from assistant.worker.settings import load_settings
from assistant.workflows.contracts import POLL_WORKFLOW


async def main() -> None:
    client = await connect_temporal(load_settings())
    async for entry in await client.list_schedules():
        action = entry.schedule.action if entry.schedule else None
        if getattr(action, "workflow", None) == POLL_WORKFLOW:
            print(entry.id, "paused" if entry.schedule.state.paused else "active")


asyncio.run(main())
'
schedules="$("${compose[@]}" exec -T worker python -c "$schedule_query" 2>&1)"
if [ "$schedules" = "poll-inbox active" ]; then
  ok "schedule: poll-inbox, once"
else
  failed "schedule: expected one active poll-inbox, found: ${schedules:-none}"
fi

# --- nothing went wrong meanwhile. Older errors are only mentioned: after an outage that the
# stack recovered from, they stay in the logs.
errors() { grep -E '"level": "(ERROR|CRITICAL)"|^(ERROR|CRITICAL)[: ]|^Traceback'; }
recent="$(new_lines worker | errors)"
if [ -n "$recent" ]; then
  failed "logs: ERROR lines during this check"
  head -5 <<<"$recent" | cut -c1-300 | awk '{print "           " $0}'
else
  ok "logs: no ERROR line during this check"
  older="$("${compose[@]}" logs --no-log-prefix worker 2>/dev/null | errors | grep -c .)"
  if [ "$older" -gt 0 ]; then
    echo "         note: $older older ERROR line(s): make logs SERVICE=worker"
  fi
fi
finish
