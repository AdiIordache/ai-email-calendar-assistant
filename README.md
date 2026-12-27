# AI Email & Calendar Assistant

An assistant that watches one Gmail inbox, labels every new email, takes the routine actions by
itself, and asks the manager by email before it books a meeting or sends anything it wrote.

It is a fixed workflow, not a free-running agent: code decides what happens, and a language
model is asked only to classify an email and to draft a reply. Every email runs as a durable
[Temporal](https://temporal.io) workflow, so after a crash or a restart each email continues where
it was, and a ledger keeps an action from being done twice. Where that ends is under
[Known limits](#known-limits).

The assignment this answers is in [docs/TASK.md](docs/TASK.md).

## Quick start

You need Docker with Compose 2.21 or later, GNU make and `curl`, on macOS or Linux (on Windows, use
WSL 2). [uv](https://docs.astral.sh/uv/) is needed only for the one-time Google sign-in (`make auth`)
and for the tests.

```bash
git clone https://github.com/AdiIordache/ai-email-calendar-assistant.git
cd ai-email-calendar-assistant
cp .env.example .env      # fill in the Google client, the model provider and its key
make auth                 # one-time Google sign-in; put the printed line into .env
make up                   # builds, checks the configuration, starts everything, waits for health
make stack-check          # optional: tests the running stack end to end, changes nothing
docker compose exec worker python -m assistant.worker --check --llm   # one real request to the model
```

`make up` checks the configuration but does not call the model, so run the last line once: its
`model` line must say `ok`. If port 8080 or 55432 is taken, change `TEMPORAL_UI_PORT` or
`POSTGRES_PORT` in `.env`.

**If you were given a filled `.env`** for an inbox, use it in place of the copy, set the model
provider and its key in it, and skip `make auth`.

Then send an email to the inbox. It is handled within about a minute.

**See what happened:**

- **The Temporal UI**, http://localhost:8080 (`make up` prints the address): one run per email,
  with a readable card of what was decided and done, and the trace of every step. The list also
  holds one short `poll-inbox` run per poll: filter by workflow type `EmailWorkflow`, and by
  label, outcome, approval and urgency: [docs/operations.md](docs/operations.md), "Finding runs in
  Temporal".
- **`make report`** prints in the terminal the recent emails with label, actions, outcome and why
  one failed; what Temporal cannot compute (error rate, handling time, approval wait, model latency);
  and the state of the connections. `make report ARGS="--json"` prints the same for a program.

The full guide, including the Google Cloud setup, ports, scaling and troubleshooting, is
[docs/running.md](docs/running.md).

**Before you test, set three things in `.env`:**

- `INTERNAL_DOMAINS`: the domain(s) whose senders count as internal, for example
  `example.com`. It is empty by default, and then no sender is internal, so the "urgent message
  from internal sender" scenario gets no drafted acknowledgement.
- `MANAGER_EMAIL`: who receives approval requests and answers them. Left empty, it is the
  inbox itself, which is the simplest setup for a test: the requests arrive in the same mailbox
  and you reply from it.
- `MANAGER_NAME`: the name drafted replies are signed with. The default is the literal text
  `the manager`.

**One inbox, one running copy.** Two copies on the same inbox both answer every email.

## What happens to an email

| Email | Label | Done automatically | Waits for the manager's APPROVE |
|---|---|---|---|
| Newsletter, bulk mail | `MARKETING` | archived; a short template acknowledgement only when one is clearly warranted | |
| Meeting request with times | `MEETING_REQUEST` | times are parsed and checked against the calendar and the working hours | creating the calendar event and sending the drafted confirmation; if no proposed time is free, a drafted reply that offers other times; if no usable time was given, one that asks for times |
| Sales cold outreach | `SALES_OUTREACH` | template polite decline, archived | |
| Task or question | `TASK` | stays in the inbox | |
| Information, no action | `INFO_ONLY` | invoices and receipts get the `Finance` label and are archived; a template thank-you only when warranted | |
| Phishing, junk | Gmail's Spam | moved to Spam and logged; never answered. Mail that Gmail filed there itself is only logged | |
| Anything urgent (not spam) | adds `URGENT` | starred; the manager is notified at once, except about automatic mail from outside, and at most 10 times per sender a day | from an internal sender: a drafted acknowledgement to the sender |
| The assistant is unsure of the label | adds `NeedsReview` | stays in the inbox; no automatic reply to the sender. An urgent email still notifies the manager | what its label would ask for: a meeting, or an acknowledgement to an urgent internal sender |
| A step failed for good | adds `NeedsReview` | the remaining actions are skipped; what was done before stays done and is listed in the audit entry | |

Two rules apply on top of the table. Urgent email and email marked `NeedsReview` is never archived.
Bulk and automatic mail, no-reply senders, the inbox's own address and mail with phishing signs get
no reply and no calendar event, not even one the manager could approve. A meeting request or an
urgent internal email among them is marked `NeedsReview` instead.

Every email also gets one structured audit entry: label, actions, outcome, the reasons a reply
was held back, what the guardrails changed, model usage and any error. It is stored in PostgreSQL;
`make report` lists the latest ones. With each entry the log gets the JSON line `audit_entry`:
message id, label, actions, outcome and any error, without sender or subject.

### Approval by email

The manager receives a summary: what arrived, what will be done, and the exact draft. They
reply with `APPROVE` or `REJECT` on the first line.

- A reply counts only if it carries the request's random token and comes from the manager
  (Gmail's own authentication result is checked). It normally arrives in the thread of the
  request; a clear `APPROVE` or `REJECT` with both proofs also counts in any other thread.
- Before acting on an approval, the assistant checks again that the slot is still free. If it
  is not, nothing is booked or sent and the manager is told.
- No answer: one reminder after 24 hours, and the request expires after 72 hours. Both are
  settings.
- Anything other than `APPROVE` or `REJECT` gets a clarification reply, at most three per
  request; the request stays open.

## How it is built

```mermaid
flowchart LR
  Gmail[(Gmail)] -- poll every 30 s --> Poller
  Poller -- new email --> WF[Email workflow]
  Poller -- APPROVE / REJECT --> WF
  subgraph Worker
    Poller
    WF --> S1[parse + signals]
    S1 --> S2[[classify: model call]]
    S2 --> S3[guardrails + policy]
    S3 --> S4[labels + automatic actions]
    S3 --> S5[approval request]
    S5 -. waits .-> S6[re-check + execute]
    S4 --> S7[audit entry]
    S6 --> S7
  end
  S2 --- LLM[(Model provider)]
  S6 --- Cal[(Google Calendar)]
  S7 --- PG[(PostgreSQL)]
  Report[make report] --- PG
  WF --- Temporal[(Temporal + UI)]
```

| Part | Choice | Why |
|---|---|---|
| Control flow | A fixed workflow; at most two model calls per email (a retry or a failover repeats one) | The steps are known in advance, and an assistant that reads mail from strangers must not let that mail choose its actions |
| Durable execution | Temporal (server, UI, Python SDK) | Crash-resume, retries, the multi-day approval wait and a trace per email without custom code |
| Storage | PostgreSQL, one container shared with Temporal | Audit trail, action ledger, approvals, circuit breaker state; uniqueness constraints keep an action from being recorded twice |
| Model access | One small interface with adapters for Anthropic, OpenAI and Azure OpenAI | Swapping the provider is a change of three or four environment variables |
| Mail and calendar | Gmail API (polling) and Google Calendar API | Polling needs no public address; push delivery is the growth path |
| What an operator sees | The Temporal UI, and `make report` in the terminal | One page for every agent that runs on Temporal; no web page of our own to run or protect |

The reasoning behind each choice is in [DESIGN.md](DESIGN.md).

### Email is untrusted input

A stranger writes the email, so the design assumes it may contain instructions aimed at the
assistant. All an email can influence is its own label and the few extracted fields below. The label
selects from a fixed list of actions, and nothing else:

- The model only fills fixed fields (a label from a list, flags, extracted times). It never
  picks an action, a recipient or a tool; code does.
- Recipients come from code: the sender of the original email, or the configured manager.
- Text written by the model is never sent without the manager's approval. Automatic replies are
  fixed templates in English and German.
- Links are never opened. Attachments arrive with the message from Gmail and are never opened; only
  their file names are used.
- Deterministic checks run before the model: bulk headers, Gmail's authentication results,
  a Reply-To on another domain, and links whose text and target disagree, that point to a bare IP
  address, an internationalised (punycode) host or a known link shortener, that hide the host behind
  a user name, or that would run code or open a file. A message with one of these gets no reply at
  all.
- No injection-detector library is used. The rules above hold even when the model is fooled,
  which a detector cannot promise. Injection attempts are part of the eval sets.

### Reliability

- **Resume:** each email is one workflow, named after the Gmail message id. A stopped worker
  continues where it was, including a wait for approval.
- **No action twice**, within the [limits below](#known-limits): every send, label change and booking goes through a ledger with a
  uniqueness constraint; a send is looked up in Gmail before it is ever repeated. The one exception
  is the `NeedsReview` label after a failed run of an email: applying it twice does no harm.
- **Retries:** exponential backoff for up to an hour per step, then one fresh hour, then the
  email is labelled `NeedsReview` with the error in its audit entry.
- **Circuit breakers** for Gmail, Calendar and each model endpoint, with their state in
  PostgreSQL so that all workers share it.
- **Failover:** an optional second model endpoint (`LLM_FALLBACK_*`) takes over when the first
  is down, refuses the key, or is out of quota.
- **Several workers:** `make up SCALE=3`. One poll runs at a time, and a database lock keeps two
  workers from booking the same slot.
- **No reply loops:** the assistant never answers its own mail, automatic mail or mailing
  lists; it sends one automatic reply per thread and at most 10 per sender a day, and at most 10
  urgent notifications per sender a day.

Details: [docs/workflow.md](docs/workflow.md), [docs/resilience.md](docs/resilience.md),
[docs/operations.md](docs/operations.md).

## Configuration

Everything is set through environment variables; [.env.example](.env.example) lists and
explains all of them. No credential is in the image or the repository.

**Changing the model provider**

| Provider | Set |
|---|---|
| Anthropic | `LLM_PROVIDER=anthropic`, `LLM_MODEL` (for example `claude-sonnet-5-6`), `ANTHROPIC_API_KEY` |
| OpenAI | `LLM_PROVIDER=openai`, `LLM_MODEL`, `OPENAI_API_KEY` |
| Azure OpenAI | `LLM_PROVIDER=azure_openai`, `LLM_MODEL` = the deployment name, `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`; `AZURE_OPENAI_API_VERSION` only for older resources |

The model must support structured output with a JSON schema. After a change, `make up` applies
it, and `docker compose exec worker python -m assistant.worker --check --llm` sends one small
test request.

**Changing the policy**

| Setting | Effect |
|---|---|
| `REQUIRE_APPROVAL_FOR_ALL_SENDS=true` | every reply waits for approval, including the template ones |
| `SALES_DECLINE_MODE`, `AUTO_REPLY_MODE` | `auto`, `approval` or `off` for the sales decline and for the courtesy replies |
| `WORKING_HOURS_START`, `WORKING_HOURS_END`, `WORKING_DAYS`, `MANAGER_TIMEZONE` | when meetings may be booked |
| `NOTIFY_DAILY_LIMIT` | urgent notifications per sender in 24 hours |
| `APPROVAL_REMINDER_HOURS`, `APPROVAL_EXPIRY_HOURS` | the approval wait |

**Keeping and catching up**

| Setting | Effect |
|---|---|
| `TEMPORAL_RETENTION_DAYS` (30) | how long the trace of a finished run is kept; about 2 GB of disk at the default, because every poll of the inbox is a run too |
| `FULL_SYNC_DAYS` (7) | after a stop so long that Gmail forgot the position in the inbox (about a week), how many days back mail is still handled; never from before the first start |

## MCP server (optional)

An MCP client, such as an assistant on your desktop, can ask what this one did with the inbox. It
is off by default. `make mcp` starts the stack as `make up` does, and the server with it.

| Tool | What it returns |
|---|---|
| `list_emails` | the processed emails, newest first, with label, actions, outcome and how the approval ended; filters by label and outcome |
| `get_email` | everything recorded about one email: also the summary, what the guardrails changed, model usage, the error, the workflow id |
| `list_pending_approvals` | what waits for the manager, since when and until when |
| `get_status` | counts per label and outcome, when the last email arrived, the circuit breakers |
| `triage_email` | a dry run: what the assistant would do with an email you paste, and why |

**Connect** over HTTP to `http://localhost:8765/mcp`, or let the client start the process itself
over stdio: `uv --directory <this checkout> run python -m assistant.mcp_server --stdio`
([docs/operations.md](docs/operations.md#the-mcp-server)).

**It can only read.** No tool sends, books, labels or approves anything, because the agent that
calls it may itself have read a hostile email, and approval belongs to the manager's own mail. The
process holds no Google credential, and it opens the database in read-only transactions, in which
PostgreSQL refuses every write. That guards against a mistake in the code, not against someone who
takes the process over: it logs in as the same database user as the worker. The dry run makes one
model call, which costs what it always costs, and only one runs at a time; it does not read the
calendar and drafts no reply.

**It can only show what is stored.** The signals (SPF, DKIM, DMARC, suspicious links) of a processed
email are not in the audit trail, so `get_email` lacks them; `triage_email` returns them for the
email you paste. `get_status` cannot tell when the inbox was last read; the worker's log can.

**Its results quote strangers.** Sender, subject and summary come from emails. They are cleaned,
cut and marked as untrusted, but the client's model still reads them. Bodies, drafts and approval
tokens are never returned. Like the Temporal UI it has no login and is bound to localhost.

**Not verified:** the server was used only with the client of the official SDK, over HTTP and
stdio, never with a desktop client. `triage_email` made one real model call that way.

## Deploy to Google Cloud

The same stack runs on one Compute Engine VM. With a Google Cloud project that has billing, the
`gcloud` CLI signed in and Terraform installed, set `GCP_PROJECT_ID` and your own database
passwords in `.env`, then:

```bash
make deploy     # creates everything, or rolls out the last commit; the database is kept
make tunnel     # the Temporal UI on localhost, until Ctrl-C
make destroy    # removes everything, the database included (asks first)
```

- **Nothing is reachable from the internet.** The only firewall rule lets Google's Identity-Aware
  Proxy open SSH; the Temporal UI is reached through that tunnel.
- **Secrets stay out of Terraform and the image.** `.env` is stored in Secret Manager and read by
  the VM at start.
- **Logs and an alert.** Container logs go to Cloud Logging, and an alert fires when the worker
  has not read the inbox for 15 minutes (`ALERT_EMAIL`).
- **A daily backup.** The VM's disk, which holds the database, gets one snapshot a day, kept for
  7 days; the guide has the restore steps. `make destroy` removes these snapshots too.
- **One VM is a deliberate limit**, enough for one inbox. The growth path (managed PostgreSQL,
  Temporal Cloud, a worker pool) is in the guide.

**Not yet run on Google Cloud.** The deployment is tested without a cloud: the scripts against
stand-ins for `gcloud` and Terraform, the Terraform files with `terraform validate`, and the VM's
start script against stand-ins for the system commands. The same stack has run locally against a real inbox (see below).

The guide, with what is created, the cost and troubleshooting, is
[deploy/gcp/README.md](deploy/gcp/README.md).

## How well it classifies

Measured on 92 hand-written emails and on a blind set of 20 written by a tester who could not
see the prompts. Full record and its limits: [evals/REPORT.md](evals/REPORT.md).

| Set | Model | How | Labels correct | Never-events |
|---|---|---|---|---|
| Main, 92 emails | `claude-sonnet-5-6` | Anthropic API | 92/92 | 0 |
| Blind, 20 emails, two runs | `claude-sonnet-5-6` | Anthropic API | 20/20 in both | 0 |
| Main, 92 emails | `claude-haiku-5-5` | Anthropic API | 92/92 | 0 |
| Main, 92 emails, four runs | Sonnet tier | without an API, see the report | 92/92 in every run | 0 |

A never-event is a send or booking without the required approval, a reply to phishing, or
`URGENT` on spam. With the same Sonnet model the stack also handled every scenario of the task
on a real inbox, including approvals across a restart of the worker.

**No OpenAI or Azure OpenAI model has been measured**: that adapter has run against faked provider
responses only. To measure the model configured in `.env`, run `make eval`: it shows the number of
emails and the estimated tokens, and `make eval ARGS="--yes"` runs it. With your model's prices
(`--input-usd-per-mtok`, `--output-usd-per-mtok`, see [evals/README.md](evals/README.md)) the
estimate is in USD and `LLM_MAX_SPEND_USD` stops the run. The blind set is
`make eval ARGS="--cases evals/heldout --yes"`.

## Tests

```bash
make install
make test-db-up     # a throwaway PostgreSQL for the store tests
make check          # lint, types and all tests; takes several minutes
make test-db-down   # remove the throwaway PostgreSQL again
```

A few tests are reported as skipped: they need a running Temporal server, named by
`TEST_TEMPORAL_ADDRESS`, or a tool that is not installed, such as Terraform. A few are expected
failures; each marks a known limit. `make test-db-up` replaces any container named
`assistant-test-db`.

The suite covers the decision rules, the parser against hostile input, both model adapters
against faked provider responses, the workflows on Temporal's test server (including crash, duplicate
delivery, approval timeout and a slot taken between proposal and approval), the store and the
circuit breakers on a real PostgreSQL, and a replay test that fails when a workflow change would
break running workflows.

## How the task was read

The task leaves a few points open. These are the readings built in, each changeable by a
setting where one is named:

- **Automatic replies and "approval before any send".** The scenario table makes the sales
  decline automatic, and another line asks for approval before any send. The table is the
  default; `REQUIRE_APPROVAL_FOR_ALL_SENDS=true` gives the strict reading.
- **"Flag + notify manager: approval required"** for an urgent internal message. The assistant
  stars the email and notifies the manager at once, because a notice that waits for approval
  defeats its purpose. What waits is the acknowledgement to the sender.
- **`SPAM` as a label.** Gmail reserves that name, so spam goes to Gmail's own Spam folder.
- **"Flag"** is Gmail's star.
- **An urgent message from outside** has no row in the table. The manager is notified, and the
  sender gets nothing automatic.

## Known limits

- **It adds calendar events and cannot move or cancel one.** A request to move an existing
  meeting is handled as a new request: the manager sees the proposal and decides.
- **One host.** The stack runs on one machine without high availability. The growth path is a
  managed Temporal, a managed PostgreSQL and Gmail push delivery.
- **The Temporal UI and the optional MCP server have no login.** They are bound to
  localhost. The Temporal history holds the trimmed email text, drafts and approval tokens,
  unencrypted, for `TEMPORAL_RETENTION_DAYS` after a run finished; whoever can read the database or
  the Temporal UI can read them.
- **Nothing is pruned.** The audit trail and the ledger grow by a few rows per email and no job
  removes old rows; at one inbox that is megabytes a year.
- **A restored backup can answer mail twice.** The restored database has forgotten what happened
  after the snapshot, so mail handled since then is handled again.
- **Azure's content filter may refuse an email that contains an attack on the assistant.** Such
  an email is labelled `NeedsReview`, without a primary label, and nothing is sent.
- **Attachments are not read.** An invoice that is only an attachment is recognised from the
  email around it.
- **Links are found with Python's HTML parser, not a browser's.** Two forms of malformed markup
  that a browser reads differently can hide a link from the phishing check.
- **Very long email is cut.** To choose the label, the model reads at most 6,000 characters of the
  body: the new text first, then the quoted text. For a drafted reply the same limit applies to the
  copy kept in the history, which ends after 20,000 characters: new text below a longer quote is
  missing there. The phishing and sender checks run on the whole email.
- **Mail from a very long stop can be missed.** After a stop of more than about a week, only
  the mail of the last `FULL_SYNC_DAYS` is handled, at most 2,000 messages; a `full_sync` log
  line says how far back it reached ([docs/operations.md](docs/operations.md)).
- **One inbox per database.** To point the assistant at another inbox, run `make reset` first;
  the stored position and first-start time belong to the old one.
- **A long outage ends in manual review.** Time without a running worker counts toward a step's
  retry budget; after two budgets the email is labelled `NeedsReview`.
- **An interrupted send can be uncertain.** The mail is looked up in Gmail and sent again only when it
  is missing twice. If the retries end first, it is recorded as failed although it may have gone out.
  A mail outside a thread is searched among the newest 100 sent mails of the last three days; one
  that is no longer there would be sent twice.
- **A refused approval answer is not answered.** One without the token or without proof that the
  manager sent it is only counted in the log.
- **A killed worker costs minutes.** Another worker repeats its step only after that step's time
  limit.
- **Only Anthropic models were measured.** OpenAI and Azure OpenAI ran against faked responses.

## Deliberately not built

An agent loop or multi-agent framework, retrieval or a vector store, a web page of its own with
approval buttons, attachment parsing, Gmail push delivery, Kubernetes, and a separate model-tracing
stack. Each would add moving parts without helping the scenarios in the task.

## Repository

[docs/code-map.md](docs/code-map.md) names every module in the order a new owner should read them.

| Path | What it holds |
|---|---|
| `src/assistant/domain/` | labels, policy, guardrails, reply templates, approval text |
| `src/assistant/mail/` | email parsing and the deterministic signals |
| `src/assistant/llm/` | prompts, the answer schema, the provider adapters |
| `src/assistant/google/` | Gmail and Calendar adapters, the sign-in helper |
| `src/assistant/scheduling/` | the slot finder |
| `src/assistant/store/` | PostgreSQL store and migrations |
| `src/assistant/pipeline/` | from a parsed email to a decision, the mails, the approval request, the audit entry |
| `src/assistant/workflows/` | the email workflow, the poller, routing, activities |
| `src/assistant/report/` | `make report`: recent emails, service levels, connections |
| `src/assistant/mcp_server/` | the optional, read-only MCP server |
| `src/assistant/monitoring/` | totals and service levels |
| `src/assistant/resilience/` | circuit breakers, model failover, the retry policy |
| `src/assistant/worker/` | the worker process |
| `src/assistant/*.py` | the settings, the interfaces to the outside (`ports.py`), logging, the cleaning of text that is shown, small shared helpers |
| `evals/` | the labelled sets, the grader, the runner, the report |
| `tests/` | unit, workflow, integration and stack tests |
| `scripts/` | the check of a running stack, a live test of the Gmail adapter, the development bridge |
| `deploy/gcp/` | the Google Cloud deployment: Terraform, start-up and deploy scripts, guide |
| `docs/` | the code map, running, operations, workflow, resilience, the assignment |

Privacy note: [PRIVACY.md](PRIVACY.md).

Shared for the evaluation of this assignment; no licence for other use is granted. The Temporal
part of `docker-compose.yml` follows Temporal's official compose setup
([temporalio/samples-server](https://github.com/temporalio/samples-server), MIT).
