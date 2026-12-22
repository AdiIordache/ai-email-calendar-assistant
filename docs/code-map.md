# Code map

Every module of the assistant and its evals, in the order to read them. The first two tables explain what the assistant does with an email; the others say how it does it safely. [workflow.md](workflow.md) and [resilience.md](resilience.md) go with tables 2 and 4.

**Where the important decisions are made**

- What the model may not decide: `apply_guardrails` in `src/assistant/domain/guardrails.py`.
- Which actions a label causes, and which of them wait for approval: `build_plan` in `src/assistant/domain/policy.py`.
- Whether a message is a new email, an answer from the manager, or nothing: `route` in `src/assistant/workflows/routing.py`.
- Whether an answer really is the manager's APPROVE: `is_authentic_manager_reply`, `contains_token` and `parse_verdict` in `src/assistant/domain/approval.py`.
- Whether a mail may be sent now or already went out: `SideEffects.send` in `src/assistant/workflows/side_effects.py`; for a booking, `book_event` in `src/assistant/workflows/approval_steps.py`.
- When calls to a failing service stop and start again: `admit`, `succeeded` and `failed` in `src/assistant/resilience/rules.py`.

**Who may import whom.** The rules (`domain`, `mail`, `scheduling`, `pipeline`) do no I/O themselves and know the outside only through the interfaces in `ports.py`. The adapters (`google`, `llm`, `store`) implement those interfaces and do not import each other. Only `wiring.py`, `workflows/deps.py`, `worker`, `dashboard/app.py` and `mcp_server/__main__.py` choose an adapter and connect it; `tests/unit/test_layering.py` holds the full table and fails on any other import.

## 1. What to do with an email

| Module | Its job |
|---|---|
| `src/assistant/domain/models.py` | the shared types: email, classification, decision, plan, approval request, audit entry |
| `src/assistant/ports.py` | the interfaces to Gmail, the calendar, the model and the store, and the errors they raise |
| `src/assistant/config.py` | every setting, its default and its limits |
| `src/assistant/pipeline/decisions.py` | the path from an email to a plan: the two model calls, the rules, the slot search |
| `src/assistant/domain/guardrails.py` | corrects the model's answer and blocks replies |
| `src/assistant/domain/policy.py` | the actions for a decision, automatic or waiting for approval |
| `src/assistant/pipeline/reasons.py` | the phrases that say why something was held back |
| `src/assistant/domain/approval.py` | the text of an approval request, and reading the answer to it |
| `src/assistant/pipeline/approval_request.py` | what exactly the manager approves: the reply text and the event |
| `src/assistant/pipeline/outgoing.py` | builds every mail the assistant sends |
| `src/assistant/domain/templates.py` | the fixed reply texts |
| `src/assistant/pipeline/audit.py` | the record of what was decided and done |
| `src/assistant/pipeline/run_card.py` | what the Temporal UI shows a person about a run |
| `src/assistant/pipeline/trim.py` | the shortened copy of an email that workflow history keeps |
| `src/assistant/pipeline/checks.py` | refuses a time without a time zone |
| `src/assistant/domain/ids.py` | the ids of runs, ledger rows, mails and events; the approval token |
| `src/assistant/domain/action_names.py` | the names of the actions that must happen once |
| `src/assistant/domain/calendar_names.py` | English names of weekdays and months |
| `src/assistant/domain/characters.py` | the kinds of characters a reader cannot see |
| `src/assistant/scheduling/times.py` | turns the times the model extracted into checked time slots |
| `src/assistant/scheduling/slots.py` | finds a free slot in the calendar |

## 2. Running it: the workflows and the worker

| Module | Its job |
|---|---|
| `src/assistant/workflows/email_workflow.py` | one email from start to end: the order of the steps, the wait for the manager, the endings |
| `src/assistant/workflows/activities.py` | the steps of that workflow, except an approval |
| `src/assistant/workflows/approval_steps.py` | the steps of an approval: ask, record the answer, book and reply, tell the manager |
| `src/assistant/workflows/side_effects.py` | sends mail and changes labels once, with the ledger |
| `src/assistant/workflows/steps.py` | the log line around every step, and which errors are retried |
| `src/assistant/workflows/poll_workflow.py` | one poll of the inbox: the order of its steps |
| `src/assistant/workflows/poller.py` | the steps of a poll: list, route, move the cursor |
| `src/assistant/workflows/routing.py` | decides what a message is |
| `src/assistant/workflows/manager_answers.py` | finds the approval request an answer belongs to and acts on the answer |
| `src/assistant/workflows/contracts.py` | names and payloads the workflows, the poller and the worker share |
| `src/assistant/workflows/tags.py` | the search attributes by which Temporal finds and counts the runs |
| `src/assistant/workflows/deps.py` | builds the real adapters the steps use |
| `src/assistant/worker/process.py` | the worker from its command line to its end |
| `src/assistant/worker/__main__.py` | makes `python -m assistant.worker` work |
| `src/assistant/worker/settings.py` | the settings that stop a start |
| `src/assistant/worker/connections.py` | connects the services, PostgreSQL and Temporal |
| `src/assistant/worker/schedule.py` | the Temporal schedule that starts the polls |
| `src/assistant/worker/search_attributes.py` | whether the namespace has the search attributes, asked once at the start |
| `src/assistant/worker/check.py` | `--check`: tests the configuration and the connections |
| `src/assistant/worker/health.py` | serves `/healthz` for the container's health check |

## 3. The outside world: mail, Google, the model

| Module | Its job |
|---|---|
| `src/assistant/mail/parse.py` | turns a raw message into an `Email` |
| `src/assistant/mail/signals.py` | the facts about an email that code can check: sender, bulk, suspicious links |
| `src/assistant/mail/headers.py` | reads headers, also broken ones |
| `src/assistant/mail/html.py` | the text and links a reader of an HTML mail sees |
| `src/assistant/mail/urls.py` | reads URLs and host names as a browser does |
| `src/assistant/mail/quotes.py` | cuts the quoted text from the manager's answer |
| `src/assistant/google/gmail.py` | the Gmail adapter |
| `src/assistant/google/calendar.py` | the Google Calendar adapter |
| `src/assistant/google/errors.py` | which error a failed Google call becomes |
| `src/assistant/google/serial.py` | runs the blocking calls of a Google client in threads, one at a time |
| `src/assistant/google/transport.py` | HTTP for Gmail that never repeats a write by itself |
| `src/assistant/google/auth.py` | the Google sign-in (`make auth`) and the credentials |
| `src/assistant/google/fake_gmail.py` | Gmail in memory, for tests |
| `src/assistant/google/fake_calendar.py` | the calendar in memory, for tests |
| `src/assistant/llm/prompts.py` | the prompts of the two model calls |
| `src/assistant/llm/untrusted.py` | makes text from an email safe to put into a prompt |
| `src/assistant/llm/quotes.py` | separates new text from quoted text for the prompt |
| `src/assistant/llm/schema.py` | turns an answer type into a JSON schema every provider accepts |
| `src/assistant/llm/answers.py` | checks the model's answer |
| `src/assistant/llm/factory.py` | picks the adapter for `LLM_PROVIDER` |
| `src/assistant/llm/anthropic_client.py` | the Anthropic adapter |
| `src/assistant/llm/openai_client.py` | the OpenAI and Azure OpenAI adapter |
| `src/assistant/llm/adapter_rules.py` | the output limit and answer parsing all adapters share |
| `src/assistant/llm/errors.py` | which error a failed model call becomes |
| `src/assistant/llm/bridge.py` | development only: model calls wait in PostgreSQL for an answer typed by hand |

## 4. Failures, state and what an operator sees

| Module | Its job |
|---|---|
| `src/assistant/resilience/retries.py` | how often and how long a failed step is repeated |
| `src/assistant/resilience/rules.py` | the states of a circuit breaker and what changes them |
| `src/assistant/resilience/circuit.py` | the breaker around a call |
| `src/assistant/resilience/guarded.py` | Gmail, the calendar and the model behind their breakers |
| `src/assistant/resilience/failover.py` | asks a second model when the first cannot answer |
| `src/assistant/wiring.py` | builds the breakers and the model client from the settings |
| `src/assistant/store/postgres.py` | the ledger, approvals, audit trail, limits and locks in PostgreSQL |
| `src/assistant/store/rules.py` | what both stores accept and how they give it back |
| `src/assistant/store/memory.py` | the store in memory, for tests |
| `src/assistant/store/breakers.py` | the state of the breakers, in memory or in PostgreSQL |
| `src/assistant/store/connection.py` | database connections on which no wait is unlimited |
| `src/assistant/store/migrate.py` | applies the SQL files in `store/migrations/` |
| `src/assistant/bounded_wait.py` | stops waiting for an answer after a time |
| `src/assistant/http_errors.py` | reads how long a server asks to wait |
| `src/assistant/logging_setup.py` | JSON log lines without private data |
| `src/assistant/shown_text.py` | text from an email, cleaned to be shown: no tokens, secrets or hidden characters |
| `src/assistant/monitoring/totals.py` | totals over the latest audit entries |
| `src/assistant/monitoring/service_levels.py` | error rate, handling time, approval wait and model latency of the latest emails |
| `src/assistant/monitoring/metrics.py` | the Prometheus metrics from the database |
| `src/assistant/monitoring/hosts.py` | refuses requests for an unknown host name |
| `src/assistant/dashboard/app.py` | the read-only pages |
| `src/assistant/dashboard/query.py` | the page number and filters of the email list |
| `src/assistant/dashboard/connections.py` | the breaker table on the overview |
| `src/assistant/dashboard/present.py` | how values are shown |
| `src/assistant/dashboard/security.py` | the security headers |
| `src/assistant/report/__main__.py` | `make report`: reads the database once and prints |
| `src/assistant/report/content.py` | what the report says, with every untrusted text cleaned; its JSON form |
| `src/assistant/report/text.py` | the report as text for a terminal |
| `src/assistant/mcp_server/tools.py` | the five read-only tools of the optional MCP server |
| `src/assistant/mcp_server/triage.py` | its dry run: what the assistant would do with an email |
| `src/assistant/mcp_server/results.py` | what the tools return, and which fields hold text from an email |
| `src/assistant/mcp_server/server.py` | registers the tools with the MCP SDK; the log line, the host check |
| `src/assistant/mcp_server/__main__.py` | the command line; connects the database, read-only, and the model |

## 5. Measuring the model: the evals

| Module | Its job |
|---|---|
| `evals/run.py` | the command line, from start to exit code |
| `evals/arguments.py` | the commands and their options |
| `evals/commands.py` | what each command does |
| `evals/loader.py` | reads the cases and the scenario |
| `evals/scenario.py` | the manager's settings and calendar that every case shares |
| `evals/runner.py` | puts each case through the real pipeline |
| `evals/grader.py` | compares the result of a case with what is expected |
| `evals/alternatives.py` | checks the other times a reply offers |
| `evals/never_events.py` | the safety violations a plan shows |
| `evals/effects.py` | the safety violations that only sent mail and booked events show; used by the workflow tests |
| `evals/summary.py` | the rates of a run and the release bar |
| `evals/report.py` | the Markdown report |
| `evals/combine.py` | several runs of one model taken together |
| `evals/results_file.py` | the stored results, and resuming a run |
| `evals/answer_files.py` | prompts out to files, answers back in |
| `evals/budget.py` | prices and the spending caps |
| `evals/errors.py` | the error every command reports |
