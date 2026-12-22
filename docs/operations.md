# Operating the assistant

One process does the work: the worker (`python -m assistant.worker`). It polls the inbox, runs the
email workflows (`docs/workflow.md`) and waits for the manager's answers. All state is in
PostgreSQL and Temporal, so a worker can be stopped, replaced or multiplied at any time.

| File | Holds |
|---|---|
| `src/assistant/worker/process.py` | the command line, start-up, the workflows and activities it runs, the stop |
| `src/assistant/worker/settings.py` | the settings that stop a start |
| `src/assistant/worker/connections.py` | what is built and connected at the start |
| `src/assistant/worker/schedule.py` | the poll schedule |
| `src/assistant/worker/health.py` | the `/healthz` endpoint |
| `src/assistant/worker/check.py` | `--check` |
| `src/assistant/workflows/poll_workflow.py` | one poll: the order of its steps, and what a failure means for the cursor |
| `src/assistant/workflows/poller.py` | the steps of a poll: list the new messages, route each one, move the cursor |
| `src/assistant/workflows/routing.py` | what a message is: a new email, an answer to an approval request, or nothing |
| `src/assistant/workflows/manager_answers.py` | the request an answer belongs to, and what is done with the answer |
| `src/assistant/logging_setup.py` | JSON log lines, and what is removed from them |

## Start

1. Fill in `.env` (see `.env.example`).
2. Apply the migrations: `python -m assistant.store.migrate`. Compose does this before it starts the
   worker. The worker does not start while one is missing.
3. Test the set-up: `python -m assistant.worker --check`.
4. Start the worker: `python -m assistant.worker`, or `docker compose up`.

A worker that cannot start logs one `worker_failed` line that names the variable or the service,
and exits with code 1. The container is then restarted.

At its start the worker creates the Temporal schedule `poll-inbox`, or updates it when
`POLL_INTERVAL_SECONDS` or the task queue changed. A schedule you paused stays paused. Polls never
overlap.

**First start on an inbox that already has mail:** the assistant starts from "now". Mail that arrived
before the first poll is not handled. There is no option to go back in time. Wait for the
first `poll_completed` line with `"outcome": "ok"` before you send test mail.

**Stop:** on SIGTERM or SIGINT the worker

1. takes no new work and gives running steps 25 seconds (`GRACEFUL_STOP`);
2. cancels the steps that still run. A request to Google that is under way cannot be cut off, so the
   process waits until it has ended: up to 60 seconds more when Google does not answer. One step
   can be several requests in a row (the pages of a calendar listing, or a refreshed sign-in before
   the request), so several slow answers in a row can take longer than that;
3. tells Temporal about each cancelled step, so that another worker repeats it soon, and ends.

The container's stop period covers the usual worst case: `stop_grace_period` is 95 seconds (25, 60
and 10 to spare; Docker's default is 10). A normal stop takes a few seconds.

`make down` stops the worker before PostgreSQL and Temporal. Stopping or restarting the whole
machine does not: all containers are told to stop at about the same time, and the machine may allow
less than 95 seconds. Stop the worker first when you can:
`docker compose -p email-assistant stop worker` (on the Google Cloud VM, with `sudo`).

A mail that went out in step 2 is not recorded, only its intent is. The repeated step therefore
looks for it in the sent mail before it sends anything (`docs/workflow.md`, "Nothing happens twice").
The same holds when the process is killed too early, but then Temporal hears nothing, and the step
is repeated only after its time limit (for mail and calendar 150 seconds, and 210 in a poll). A
booking killed in the middle of its insert also gives back the calendar lock while Google may still be
working on it.

**Several workers:** `make up SCALE=3` (plain `docker compose up --scale` skips the check of the
configuration). They share the work, and one schedule serves them all. Each worker runs at most 4
steps at a time, so a backlog after an outage does not hit a provider all at once.

**Versions before and after the search attributes do not mix.** A run with attributes that a worker from
before them takes over, or started, is stuck in the UI with a "Nondeterminism error", and an answer of
the manager does nothing there. So stop every old worker (`docker compose stop worker`) before you start
the first new one, and before you go back to such a version let the open runs finish.

## `--check`

One line per check; exit code 0 when all pass, 1 otherwise. It changes nothing in the mailbox or the
calendar. Like every call, its calls to Google and the model count in the circuit breakers.

| Line | Passes when |
|---|---|
| `configuration` | every required variable is set and valid |
| `secrets` | only shown, as a `warning`, when a password or key is too weak to be hidden in log text; names the variable |
| `database` | PostgreSQL answers and every migration is applied |
| `temporal` | the server answers and the namespace exists; `warning` when the namespace lacks a search attribute (see "Finding runs in Temporal"), with the command that creates it |
| `gmail` | the signed-in account is `GMAIL_ADDRESS` |
| `calendar` | the calendar can be read; `warning` when its time zone is not `MANAGER_TIMEZONE` |
| `model`, `fallback model` | only with `--check --llm`: each endpoint answered one tiny request |

`--llm` costs a little money and is never done by itself. It is refused for the development bridge.
A `skipped` line needs the database, which did not answer.

## Logs

One JSON object per line on stdout: `timestamp`, `level`, `logger`, `event`, and `message_id` and
`workflow_id` when known. `LOG_LEVEL` sets the level of the assistant's own lines. Libraries log
from WARNING on whatever it says, because at DEBUG they write whole prompts.

| Event | Meaning |
|---|---|
| `worker_started`, `worker_stopping`, `worker_stopped` | the life of the process |
| `circuit_due_after_restart` | at the start: `dependency` was refused for a key or sign-in and is tried again at once |
| `weak_secrets` (WARNING) | at the start: these variables hold a secret shorter than 8 characters or the one from `.env.example`. Log lines hide it in URLs and behind names such as `password=`, not as a word in a text |
| `runs_not_tagged` (WARNING) | at the start: the Temporal namespace lacks a search attribute, or does not say which it has, so runs are started without them; `problem` says what to do. See "Finding runs in Temporal" |
| `worker_failed` (CRITICAL) | the worker could not start or broke; `error` says why |
| `poll_completed` | one finished poll, see below |
| `list_new`, `route_message`, `save_cursor`, `give_up_on`, `record_failure` | one attempt of a step of the poll |
| the names in `docs/workflow.md`, "Steps" | one attempt of a step of an email workflow |
| `audit_entry` | an audit entry was stored: `message_id`, `label` (one of the six, or null), `labels`, `urgent`, `actions` (each with its status), `outcome` of the email (`completed`, `awaiting_approval`, `needs_review`, `failed`) and `error` if there was one |
| `full_sync` (WARNING) | Gmail no longer knew the position in the inbox, so recent mail was listed instead: `window_days`, `since` (the time it reached back to), `listed`, `truncated`. See "The worker was stopped for a long time" |
| `approval_signal_ignored` (WARNING) | a workflow got an answer that does not count: another request, not a clear verdict, or a second one |
| `auto_reply_lookup_refused` (WARNING) | the store refused the sender's address as too long, so the sender gets no automatic reply |
| `step_retry_budget_renewed` (WARNING) | a step ran out of its retry time or attempts and got its second budget |
| `step_given_up` (WARNING) | a step the run can do without (a notice, the `NeedsReview` label, the audit entry) failed for good |
| `run_card_failed` (WARNING) | a bug: the details card of a run could not be written. The run itself goes on |
| `already_handled` | the message had a workflow before, so none was started |
| `failure_not_recorded` (ERROR) | a message could not be routed and the store refused its id: look for it in Gmail |
| `circuit_changed` | a circuit breaker opened, half-opened or closed: `dependency`, `old`, `new`, `reason`. ERROR when the reason is `endpoint_error`, because only a person can repair that |
| `model_failover` | a model call was handed to the fallback model |
| `log` | plain text, mostly from a library |

`audit_entry` is the structured log entry (label, action, outcome) that every processed email must
produce. An email that waits for the manager gets one when the wait starts and one at the end.

Step lines carry `attempt`, `duration_ms`, `outcome` (`ok` or the kind of error) and `error`. This
`outcome` is the step's; the email's is in `audit_entry`.

**What never appears:** the subject or body of an email, the part of an address before the `@`,
tokens and keys. The code does not log them, and the formatter removes them again: the secrets of
the settings, whatever looks like a token, and values under names such as `subject`. An exception
shows its types and code places, not its text. The text of libraries is
left out, since it may quote a request; Temporal's, and the connection pool's reason why the
database cannot be reached, are kept.

### The `poll_completed` line

Every poll writes one when it ends, whatever its outcome; a poll that was terminated writes none. A
worker killed right after writing it can cause a second one. **This is a contract:** an alert may
rely on its name and fields.

| Field | Meaning |
|---|---|
| `outcome` | `ok`; `skipped_open_circuit` (a circuit breaker refused the calls); `failed` |
| `listed` | messages this poll took on, at most 100 |
| `started` | email workflows started |
| `signalled` | answers handed to a waiting workflow |
| `unclear` | answers that were neither APPROVE nor REJECT; the manager is asked again, at most 3 times per request |
| `late` | answers to a request that was already closed; one notice per request |
| `ignored`, `ignored_reasons` | messages that need nothing, and their number by reason |
| `failed` | messages that could not be routed; each was recorded for review |
| `more` | more messages are waiting for the next poll, or one is tried again there |
| `duration_ms`, `error` | how long the poll took, and why it did not end `ok` |

Alert when no line with `"outcome": "ok"` appeared for several minutes. The line alone is not
enough: polls also end during an outage. A poll with many failing messages can take long.

The reasons for `ignored`: `own_mail`, `draft`, `chat`, `not_in_inbox`, `filed_as_spam` (by Gmail
itself: it gets an audit entry with the label `SPAM` and nothing else), `deleted`,
`automatic_reply`, `answer_to_notice` (an answer to an urgent notification, which nobody reads, or
an unclear answer outside the approval thread: neither may cause the next notification), and for messages in an approval thread `wrong_sender`, `unverified_sender` and
`missing_token`. Those last three may be somebody trying to forge an approval. They are neither
obeyed nor answered.

## Health

`http://<worker>:9464/healthz` (`WORKER_HEALTH_PORT`; 0 takes any free port) says only that the
process is alive; the container's health check asks it. It has no login and no published port, and
answers only when the request names `worker`, this machine or its own address.

There is no metrics endpoint, since nothing here would read one (`DESIGN.md`, 5.4). What a counter
would show is in the log lines above: polls in `poll_completed`, failed steps in the step lines whose `outcome` is not
`ok`, changes to the fallback model in `model_failover`, circuits in `circuit_changed`.

## Service levels

`make report` prints them from the audit trail and the approvals, for the last 24 hours and the last
7 days. It runs in a container of its own that gets only the database and the time zone, changes
nothing, and works while the worker is down. On the VM of `deploy/gcp`:
`sudo make -C /opt/assistant/current report`.

An email belongs to a window by the time it was received. Every figure stands beside the number of
samples it is made of. p50 and p95 are nearest-rank percentiles: a value that was measured, which at
least 50% or 95% of the samples do not exceed. With fewer than 5 samples p95 is `n/a`.

| Figure | Definition |
|---|---|
| emails handled | audit entries of the emails received in the window, also those that wait for approval |
| error rate | the share of them whose outcome is `failed`. A run that broke off and could still mark its email ends as `needs_review` instead, so look at both rates |
| needs-review rate | the share of them with the outcome `needs_review` or the label `NeedsReview` |
| handling time | from the time received to the end of the run, or to the first approval request when there was one. Left out: an email whose arrival is unknown |
| approval wait | from the approval request to the manager's APPROVE or REJECT |
| approvals expired | requests that ended without an answer that counts |
| in progress now | emails of the last 7 days that have a run but no audit entry yet, and how long ago the oldest was taken on. A run that you terminated stays here until the 7 days are over |
| approvals pending now | requests without an answer, and the age of the oldest |
| model calls | per provider and model: calls, latency of a call, tokens. With the development `bridge` a person types the answers, so the latency is that person's time |

The figures cover at most the latest 500 emails and 500 approval requests. When a window may hold
more, the report says so.

In "Connections", `closed` means that calls go through. `open` comes with the reason and the time of
the next try: "A circuit is open", below. The database holds no time of the last poll, so the report
cannot show that the polls stopped: look for `poll_completed` in the log, at the schedule `poll-inbox` in
the Temporal UI, or run `make stack-check`.

Under an email that failed or needs review, the line `reason` gives the error and why something was
held back, cut to the width of a terminal; `--json` has up to 300 characters of it.

Text from emails is cleaned before it is printed, and tokens are hidden. The report shows senders and
subjects, so treat its output like the mail itself.

## Finding runs in Temporal

Every email has one run, `EmailWorkflow`, with the id `email-<Gmail message id>`. Four search attributes
say what became of it. Other agents on the same Temporal server can use the same names.

| Attribute | Type | Values |
|---|---|---|
| `AgentCategory` | Keyword | the label: `MEETING_REQUEST`, `TASK`, `INFO_ONLY`, `SALES_OUTREACH`, `MARKETING`, `SPAM`; `none` before there is one, or when the run ended without |
| `AgentOutcome` | Keyword | `in_progress`, `awaiting_approval`, then `completed`, `needs_review` or `failed` |
| `AgentApproval` | Keyword | `none` (the manager was not asked), `pending`, `approved`, `rejected`, `expired` (no answer in time, or the request was withdrawn) |
| `AgentUrgent` | Bool | whether the email is urgent |

Paste a filter into the list of workflows in the UI (the `</>` button of the filter bar), and save it as
a view if you need it often:

- what needs a person: `AgentOutcome="needs_review" OR AgentOutcome="failed"`
- what waits for the manager: `AgentApproval="pending" AND ExecutionStatus="Running"`
- urgent meeting requests of a week: `AgentUrgent=true AND AgentCategory="MEETING_REQUEST" AND StartTime > "2026-12-15T00:00:00Z"`

A run that somebody terminates or cancels keeps its last values; that is what `ExecutionStatus` is for.
Two kinds of mail have no run and so are not here: mail that Gmail itself filed as spam, and messages
that could not be routed. `make report` lists them with the others.

Counting on the command line:

```sh
docker compose run --rm --no-deps --entrypoint sh temporal-namespace -c '
  temporal workflow count --address "$(getent hosts temporal | cut -d" " -f1):7233" \
    --namespace "$DEFAULT_NAMESPACE" --query "AgentOutcome=\"needs_review\""'
```

(The IP address, because on some Docker setups the command does not get along with the name.)

Temporal groups a count by `ExecutionStatus` only: count once per value. It computes no rates or
percentiles: "Service levels", above.

**The card of a run.** Open a run, then the tab "User Metadata". The summary names the sender and the
subject. "Current Details" shows sender, subject, label, the model's summary, each action (automatic, or
only with approval) and its status, the approval, the outcome with the error or why something was held
back, and the model calls with tokens and time. A worker must be running: the UI asks it for the card,
also for a finished run. Text from the email is cleaned: secrets and approval tokens are hidden, web
addresses are replaced by `[link]` (with a scheme, with `www.`, or a host with a path; one with a port and
no scheme, `example.com:8080/pay`, stays as plain text that nobody can click), invisible characters are
removed, long text is cut, and markdown or HTML in it does nothing. The email's body and the draft are not on the card, but they are in the event
history. In the timeline, repeated steps carry a title, such as `change_labels • archive`.

**A namespace without the attributes** (Temporal Cloud, a server of your own). `make up` creates them.
Elsewhere create them once, then restart the workers:

```sh
temporal operator search-attribute create --namespace <name> --name AgentCategory --type Keyword
temporal operator search-attribute create --namespace <name> --name AgentOutcome --type Keyword
temporal operator search-attribute create --namespace <name> --name AgentApproval --type Keyword
temporal operator search-attribute create --namespace <name> --name AgentUrgent --type Bool
```

(Temporal Cloud has its own page and tool for this.) A worker looks once, when it starts. When one is
missing or of another type, or the server does not answer the question, it logs `runs_not_tagged` and
works as usual: its runs have the card but no attributes. Runs started before the change stay as they
are. Do not remove an attribute while workers run: their open runs would be stuck until it is back, and
new mail could not be started; after 10 polls each such email is given up on and labelled `NeedsReview`. With
PostgreSQL a namespace holds at most 10 Keyword and 3 Bool attributes, shared by all agents in it.

## What to do when

**An email is labelled `NeedsReview`.** Open its run in the Temporal UI
("Finding runs in Temporal"): its card says why, and which actions were done. Do what is
missing by hand, then remove the label. The assistant does not take the email up again. An email
without a run is only in `make report`: its line `reason` says why.

**An approval seems stuck.** `make report` shows `approval: pending` at the email, and how
long the oldest request has waited.
Reply in the thread of the request, with only APPROVE or REJECT on the first line, from the
manager's address. No reaction: look for `route_message` lines and the `ignored_reasons`.
`unverified_sender` means that the mail did not pass DMARC, `missing_token` that the reply lost the
code of the request (keep the subject). An unanswered request expires after
`APPROVAL_EXPIRY_HOURS`, and nothing is done.

**A circuit is open.** `make report ARGS="--section connections"` shows which and why. With the reason `threshold` the provider
is down or slow: wait, it is tried again by itself. Mail that was not routed yet waits for the end
of the outage. An email workflow that is already running retries its step for
`RETRY_BUDGET_SECONDS` (one hour), and once more for as long; after that, about two hours, the email
gets the `NeedsReview` label.
With `endpoint_error` a person must act: a rejected key, a missing model, an exhausted quota. Repair
it and restart the worker: a circuit open for this reason is then tried again at once, without the
wait of up to 15 minutes. `docs/resilience.md` tells how to close a circuit by hand.

**`poll_completed` stopped.** Is a worker running? Is the schedule `poll-inbox` paused, or a poll
hanging (Temporal UI)? A hanging poll is ended after 3 hours; terminating it is safe, since the
next one starts from the same place.

**The worker was stopped for a long time.** Gmail remembers the position in the inbox for about a
week. After a shorter stop all mail is handled. After a longer one the first poll lists the inbox
mail of the last `FULL_SYNC_DAYS` (7) instead, never from before the assistant's first start, and
skips what was handled already. **Older mail is not handled.** To reach further back, raise
`FULL_SYNC_DAYS` (at most 30) before you start the worker again; afterwards it has no effect.
Look for the `full_sync` line: `since` says how far back it reached. With `"truncated": true` there
were more than 2,000 messages, and the oldest were left out. The line repeats with every poll until
all of that mail is routed, 100 messages at a time, and `since` stays the same meanwhile. This path
is tested with a stand-in for Gmail only: a position that Gmail had really forgotten has not been
seen yet.
Then search Gmail for inbox mail from the time of the stop that has none of the assistant's labels,
and handle it by hand. If the database has a position but no first-start time, the next poll counts
as the first start.

**A message was routed wrongly or its routing failed.** It has an audit entry with the error. A
message that cannot be routed is given up on after 5 unexpected errors in one poll. A message that
made 10 polls stop early, or that 10 polls could not finish, is given up on the next time it fails. A
poll spends at most 2 minutes on one message and then goes on with the others.

**The Temporal namespace is to change, or an installation still uses `default`.** The namespace
is `TEMPORAL_NAMESPACE`, `email-assistant` unless set. An installation from before that name has its
runs in `default`: put `TEMPORAL_NAMESPACE=default` into `.env` to stay there. To move, first let
every approval be answered or expire (`make report` says `approvals pending now: 0`), then change the
name and run `make up`: the assistant starts in the new, empty namespace and goes on from the same
place in the inbox, since that position is in the database. What still waited in the old namespace
is not finished. The old namespace keeps its traces and its schedule `poll-inbox`: pause or delete
that schedule in the Temporal UI, or its polls wait there for a worker that no longer comes.

## The MCP server

Optional and read-only (`python -m assistant.mcp_server`); what its tools return is in `README.md`.

**Start:** `make mcp`. It ends with the address, `http://localhost:8765/mcp` (streamable HTTP;
`MCP_PORT` changes the port on the host). A plain `make up` neither starts nor stops it, and does not
update one that runs: use `make mcp` again after a change of `.env` or of the code.

**Stop:** `docker compose --profile mcp stop mcp`, or `make down` with everything else. Nothing depends
on it.

**Over stdio** the client starts the process itself, in a checkout with uv:

```
uv --directory <this checkout> run python -m assistant.mcp_server --stdio
```

It reads the `.env` of the checkout. `DATABASE_URL` must be set there, with your `APP_DB_PASSWORD` and
`POSTGRES_PORT`; the containers do not use that line. The log goes to stderr.

**Host names:** it answers only to the names in `MCP_ALLOWED_HOSTS`, on any port. Another `Host` gets
status 421, a page of another site 403.

**Health:** `/healthz` answers 200 when the database does, else 503.

**The dry run** (`triage_email`) needs a real model provider, and each call costs one classification.
It uses the settings of the worker, but keeps its own circuit breakers. It is not recorded
in the audit trail. The number of dry runs is not limited. It treats every email as a new one: a pasted
answer to an approval request gets a label and a plan too, while the worker would act on the answer.
Text pasted from an old email in another character set than UTF-8 can reach the model garbled.

| Event | Meaning |
|---|---|
| `mcp_server_started` | it is about to serve: `transport`, `port` |
| `mcp_server_failed` (CRITICAL) | it could not start; `error` says why. A wrong setting is printed as `FAILED configuration` instead |
| `mcp_tool_call` | one call: `tool`, `duration_ms`, `outcome` (`ok` or the kind of error) and `error`. Never the arguments. A call with invalid arguments reaches no tool and leaves no line |

## Private data

The Temporal history holds the trimmed email (sender, subject, text), the model's summary, the draft
and the approval token of every run, for `TEMPORAL_RETENTION_DAYS` (30) after the run finished; then
Temporal deletes it. Whoever can open the Temporal UI can read them. The UI
has no login: compose binds it to localhost, and in the cloud it is reached through a tunnel. The
optional MCP server has no login either; it
shows senders, subjects and summaries to every program on the machine that asks.

**Disk space.** Every poll is a run too, and is kept as long as the others. An empty poll takes about
25 KB in PostgreSQL (measured with Temporal 1.33.0, right after `VACUUM FULL`; a live database needs
more). Polling every 30 seconds adds about 75 MB a day: 2 GB or more for 30 days, and 27 GB for 365,
which does not fit on the 20 GB disk of the VM in `deploy/gcp`. Make the disk larger, or
`POLL_INTERVAL_SECONDS` longer, before you raise `TEMPORAL_RETENTION_DAYS`. A shorter retention frees
space only slowly, because a run that finished before the change keeps its old date.
