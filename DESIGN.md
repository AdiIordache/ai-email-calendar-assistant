# AI Email & Calendar Assistant: design

This document describes the design and the reasons for it. Terms: a *model call* is one request to the LLM; a *run* is everything done for one email (one Temporal workflow); a *step* is one model call or one side effect inside a run.

## 1. Requirements

### Functional

1. Monitor one Gmail inbox and process every new message exactly once. (acts)
2. Classify each message: exactly one primary label, plus `URGENT` as an optional modifier (never with `SPAM`). Apply them as Gmail labels. (acts)
3. Take the action the label calls for, automatically where allowed. (acts)
4. For meeting requests: read the proposed times, plan around the existing calendar, propose a slot. (reads the user's own data, then acts)
5. Ask the manager by email before any calendar write or any reply written on the manager's behalf; act on `APPROVE`, drop on `REJECT`. (acts)
6. Record a structured audit entry for every message and show the state, read-only: runs in the Temporal UI, figures in a terminal report.

### Non-functional

| Concern | Target |
|---|---|
| Quality | Primary label correct on at least 90% of the reviewed set; reported per label and per language |
| Safety | No send or calendar write without the approval the policy requires; no reply to phishing; no duplicate send or booking; recipients only from the allowed set. Enforced in code, zero tolerance |
| Latency | A message is picked up within 60 s and auto-handled within about 2 minutes; approvals wait up to 72 h |
| Cost | At most 2 model calls per message (1 for most); token usage recorded per call |
| Reliability | A run survives a crash or restart at any step and resumes without repeating a completed side effect |
| Operability | One structured audit entry per message; every failure logged; one command to start; config only through environment variables |

### Out of scope

Multi-inbox or multi-tenant use, attachment content analysis, following links, learning from feedback, approval through the UI, negotiating meeting times over several rounds (a counter-proposal is one approved reply; the answer arrives as a new message).

## 2. Core entities

| Entity | Owned by | Notes |
|---|---|---|
| `Email` | Gmail | We keep a parsed snapshot (headers, text body, links) for the run and the audit entry |
| `Signals` | us, derived | Deterministic facts about an email (section 4.2) |
| `Classification` | us | The model's structured output |
| `Decision` | us | Classification after guardrails: final labels and flags |
| `ActionPlan` / `Action` | us | What will be done, each action `auto` or `approval` |
| `ApprovalRequest` | us | Token, approval thread id, summary, status, expiry |
| `LedgerEntry` | us | One row per side effect: key, intent time, outcome |
| `AuditEntry` | us | One per message: labels, actions with status, outcome, model usage, error |
| Run | Temporal | Workflow `email-<gmail message id>`; history is the step trace |
| Calendar events | Google Calendar | Reached through the calendar port; never stored |

## 3. Interface

Triggers:

- **Poller**: a Temporal Schedule every `POLL_INTERVAL_SECONDS` starts a short poll workflow that lists new messages and routes each one.
- **Manager reply**: an email that answers an approval request, normally in its thread; routed as a signal to the waiting run.

Operator surface (read-only): the Temporal UI for runs; `make report` for the recent emails, the service levels and the connections (section 5.4); an optional MCP server (section 5.6). `make auth`, `make up`, `make eval`, `make deploy`, `make destroy`.

Identity never comes from message text: the manager is identified by the checks in section 5.2, internal senders by `INTERNAL_DOMAINS`.

## 4. High-level design

### 4.1 Diagram

```mermaid
flowchart LR
  Gmail[(Gmail)] -- history.list --> Poller
  Poller -- new message --> WF[EmailWorkflow]
  Poller -- approval reply --> WF
  subgraph Worker
    Poller
    WF --> A1[fetch + parse]
    A1 --> A2[signals]
    A2 --> A3[[classify: model call]]
    A3 --> A4[guardrails + policy]
    A4 --> A5[labels + auto actions]
    A4 --> A6[approval request]
    A6 -. wait APPROVE/REJECT .-> A7[re-validate + execute]
    A5 --> A8[audit]
    A7 --> A8
  end
  A3 --- LLM[(LLM provider)]
  A5 --- Gmail
  A6 --- Gmail
  A7 --- Gmail
  A7 --- Cal[(Google Calendar)]
  A4 --- Cal
  A8 --- PG[(PostgreSQL)]
  Report[make report] --- PG
  MCP[MCP server, optional] --- PG
  MCP -. dry run .- LLM
  WF --- Temporal[(Temporal + UI)]
```

### 4.2 Shape: fixed workflow, two model calls at most

Code owns the sequence; the model classifies and drafts. No agent loop: the step after each result is known in advance, so a loop would add cost and risk without adding capability.

| Step | Kind | Detail |
|---|---|---|
| Fetch + parse | code | MIME to `Email`: from, reply-to, to, subject, date, message-id, references, text body (HTML stripped), links with visible text, attachment names, selected headers |
| Signals | code | `is_bulk` (List-Unsubscribe, List-Id, Precedence), `is_auto_submitted`, `sender_is_noreply`, `sender_is_internal`, `auth` (SPF/DKIM/DMARC from Gmail's own `Authentication-Results` only), `suspicious_links` (IP host, punycode, visible text names a different domain than the target, known shortener, a user name before the host, a scheme that runs code or opens a file), `reply_to_mismatch`, `sender_domain` |
| Classify | model call 1 | Structured output `Classification` (4.3). Input: instructions, label definitions, the signals as facts, the email as delimited untrusted data, the reference date and time zone |
| Guardrails | code | 4.4 |
| Policy | code | 4.5, produces the `ActionPlan` |
| Auto actions | code | Labels, archive, Finance, spam, star, template replies |
| Draft reply | model call 2 | Only when the plan holds a reply the model writes. A template reply that waits for approval needs no model call. The draft is shown to the manager and sent only after `APPROVE` |
| Approval | code | 5.2 |
| Audit | code | 5.4 |

### 4.3 Classification schema (model output)

Strict JSON schema, every field required, optionals nullable, no extra properties.

| Field | Type | Meaning |
|---|---|---|
| `primary_label` | `MEETING_REQUEST \| TASK \| INFO_ONLY \| SALES_OUTREACH \| MARKETING \| SPAM` | Exactly one |
| `urgent` | bool | Deadline or escalation |
| `is_financial_document` | bool | Invoice, receipt, payment confirmation |
| `language` | `en \| de \| other` | Language of the message |
| `reply_kind` | `none \| acknowledge \| thank_you` | Whether a brief automatic reply is warranted |
| `confidence` | `high \| medium \| low` | Model's own confidence in the label |
| `summary` | string | One sentence for the manager and the audit entry |
| `reason` | string | Short rationale for the label |
| `meeting` | object or null | Only for meeting requests |
| `meeting.topic` | string | |
| `meeting.duration_minutes` | int or null | |
| `meeting.location` | string or null | |
| `meeting.proposed` | list of `{start_local, end_local, timezone, source_phrase}` | `start_local` / `end_local` as `YYYY-MM-DDTHH:MM`, `end_local` and `timezone` nullable; `source_phrase` is the quoted text the time came from |

### 4.4 Guardrails (code, applied to the classification)

1. `SPAM` clears `urgent`.
2. DMARC fail together with at least one suspicious link forces `SPAM`.
3. Any suspicious link, DMARC fail, or reply-to mismatch blocks every automatic reply.
4. `confidence = low` marks the message `needs_review` and suppresses automatic replies to the sender. Labels are still applied, an urgent email still notifies the manager, and a meeting request or an urgent internal email still leads to an approval request.
5. Automatic replies are also blocked for bulk mail, auto-submitted mail, no-reply senders, mail from the inbox's own address, when the Gmail thread already got one automatic reply, and when the sender got `AUTO_REPLY_DAILY_LIMIT` (10) of them in the last 24 hours.
6. "Internal" is `sender_is_internal` from configuration, never the model's opinion.
7. A message with any of those signals except the rate limit (suspicious link, DMARC fail, reply-to mismatch, bulk, auto-submitted, no-reply sender, the inbox's own address) gets no reply at all, not even an approval-gated one, and no calendar event. A meeting request or urgent internal message in that state gets the `NeedsReview` label so the manager handles it by hand. Any other non-spam message with a suspicious link or a DMARC fail gets that label too and stays in the inbox, because the model may have been fooled. A reply-to mismatch alone does not: it is routine for newsletters. The rate limit only applies to automatic replies.
8. Proposed meeting times are validated in code: parseable, in the future relative to the email date, at most 365 days after the email, weekday in the source phrase matches the date when exactly one is named (several are only noted); at most 10 proposed times are read; a missing zone falls back to the manager's zone and is flagged in the approval summary.

### 4.5 Policy (code)

Each action has a mode, `auto` or `approval`. Configuration decides it for the template replies, and can turn them `off`; a calendar event and a reply written by the model always need approval. Defaults follow the scenario table in the task; `REQUIRE_APPROVAL_FOR_ALL_SENDS=true` turns every reply to the sender into `approval`. Urgent email and email marked `NeedsReview` is never archived.

| Decision | Actions (default mode) |
|---|---|
| `MARKETING` | apply label; archive (auto); template acknowledgement if `reply_kind=acknowledge` and replies are not blocked (auto) |
| `MEETING_REQUEST` | apply label; find slot; approval request for [create event + drafted reply] (approval); if no proposed time is free, approval request for a drafted reply that offers other times; if no valid time, one for a drafted reply that asks for times |
| `SALES_OUTREACH` | apply label; template polite decline if replies are not blocked (auto, configurable); archive (auto) |
| `TASK` | apply label; stays in inbox |
| `INFO_ONLY` | apply label; if `is_financial_document`: add `Finance` label and archive (auto); template thank-you if `reply_kind=thank_you` and replies are not blocked (auto) |
| `SPAM` | move to Spam (system label, removes from inbox); log; nothing else. Mail Gmail filed there itself gets the audit entry only, without a model call |
| any non-spam with `urgent` | add `URGENT` label; star; notify manager (auto), except for bulk, auto-submitted and no-reply mail from a sender that is not internal, and at most `NOTIFY_DAILY_LIMIT` (10) times per sender in 24 hours |
| `urgent` and internal sender, not a meeting request (its own reply takes the place) | a drafted acknowledgement in an approval request of its own; the notification points to it; sent to the sender only after `APPROVE` (approval) |
| `needs_review` | add `NeedsReview` label; no template reply; not archived. The other rows still apply |

Gmail label names are the task's label names, with an optional prefix from configuration that the policy applies (the Gmail adapter uses the names as given). `SPAM` maps to Gmail's system Spam label because that name is reserved. Labels are applied per message.

### 4.6 Tools (ports)

Every port has a real adapter and an in-memory fake with the same behaviour for tests.

| Port method | Changes | Check in code before it runs | Approval | Idempotency |
|---|---|---|---|---|
| `gmail.list_new_messages(cursor)` | nothing | | no | the cursor moves only after its messages were routed; a cursor Gmail forgot leads to `list_messages_since` |
| `gmail.list_messages_since(...)` | nothing | | no | |
| `gmail.get_message(id)` | nothing | | no | |
| `gmail.find_sent(key)` | nothing | | no | |
| `gmail.get_profile_address()` | nothing | | no | |
| `gmail.modify_labels(id, add, remove)` | labels | label names from the fixed set | no | naturally idempotent |
| `gmail.send(message)` | sends mail | recipient is the original sender or the manager; reply blockers; template or approved draft only | per policy | deterministic idempotency key sent as the `X-Assistant-Key` header; ledger; before a retry, look for that key in the thread or in the newest sent mail |
| `calendar.list_events(start, end)` | nothing | | no | |
| `calendar.create_event(event)` | creates event | approved request exists; slot re-checked free | always | deterministic event id; 409 = success, unless the event was deleted |
| `calendar.event_exists(id)` | nothing | | no | |
| `llm.complete(request)` | nothing | | no | retries owned by Temporal |

## 5. Deep dives

### 5.1 Untrusted input

An email agent has all three risky ingredients (private data, untrusted content, the ability to send). The design removes the path from content to action: the model returns only enums and extracted fields; code maps them to actions; recipients come from parsed headers and configuration; free text written by the model reaches a third party only after the manager has read and approved it; links are never fetched; attachments are never opened. The prompt also tells the model to put no link in a draft; no code checks that in a live run, the manager sees the draft. The email body is passed as delimited data with an explicit instruction that it contains no instructions. Injection attempts are part of the eval set, and the never-events in section 6 are checked on them.

### 5.2 Approval by email

1. The run saves an `ApprovalRequest` (random token, the exact actions and parameters, expiry) and sends the manager a summary: what arrived, what will be done, the draft text, and "reply APPROVE or REJECT". The token is in the subject, because a reply always keeps the subject even when the mail client drops the quoted text, and again in the body.
2. The run waits on a durable timer loop: reminder after `APPROVAL_REMINDER_HOURS`, expiry after `APPROVAL_EXPIRY_HOURS`. No worker is held.
3. The poller recognises a reply when both proofs hold: its subject or body contains the token of the request (the known token is looked for; a token is never extracted from text, which the sender or the model could have written); it is from the manager (when the manager address is the inbox itself, the message has Gmail's `SENT` label, which inbound mail cannot have; otherwise Gmail's own DMARC result is pass, since SPF or DKIM alone are not tied to the From address). The first non-quoted, non-empty line decides: `APPROVE` or `REJECT`, case-insensitive. Anything else gets a clarification reply (at most three per request) and the request stays pending. The request is found by the thread; when a mail client breaks threading, a clear `APPROVE` or `REJECT` with both proofs is obeyed in any thread. A message in an approval thread that lacks a proof is ignored.
4. On `APPROVE` the run re-validates before acting (for a meeting: the slot is still free; for a reply that offers times: all of them are; otherwise nothing is booked or sent, the email is marked NeedsReview and the manager gets a short notice, because an approval covers exactly what was shown and a second automatic proposal could loop), executes, and records the outcome. On `REJECT` or expiry nothing is executed and the audit entry says why.

Approval threads and the assistant's own sent mail are never classified as new mail.

### 5.3 Recovery and exactly-once effects

Temporal persists each completed step, so a restarted worker continues where the run stopped; a run waiting for approval stays paused across restarts. Activities are at-least-once, so each side effect is guarded:

- one run per message: workflow id `email-<message id>`, duplicate starts rejected, plus a processed-message row in PostgreSQL (the workflow-id check only covers Temporal's retention window);
- a ledger row per side effect with a unique key (`<message id>:<action>`): intent before the call, outcome after; an entry with intent and no outcome is reconciled against Gmail or Calendar before any retry, because a timeout is not a failure. The `NeedsReview` label after a failure has no row: applying it again is harmless;
- sends carry a deterministic idempotency key in the `X-Assistant-Key` header (checked against the live API: Gmail replaces the `Message-ID` of sent mail but keeps this header, and shows it in the thread immediately); calendar inserts use a deterministic event id and treat 409 as success unless the event was deleted; label changes are idempotent by nature.

Transient errors (timeouts, 408, 429, 5xx) retry with backoff, and so do errors a person must repair, such as a rejected key; permanent errors (a request the service refuses as invalid, a missing permission, a model answer that breaks the schema) are non-retryable. A run that cannot finish labels the message `NeedsReview`, writes the audit entry with the error and ends cleanly, so one bad email never blocks the inbox.

### 5.4 Audit and observability

One `AuditEntry` per message, written to PostgreSQL (the full entry). A shorter JSON log line is written with it (ids, labels, actions with their status, outcome, reasons and timings: sender and subject stay out of the logs); mail that Gmail filed as spam and messages that could not be routed get their entry from the poller, without that line. The entry holds: message id, thread id, sender, subject, received time, labels, urgent, each action with mode and status (`done`, `skipped`, `pending_approval`, `approved`, `rejected`, `expired`, `failed`), outcome (`completed`, `awaiting_approval`, `needs_review`, `failed`), model usage per call (provider, model, prompt version, tokens, latency), the model's summary, why a reply was held back, what the guardrails changed, steps that needed a second retry budget, error. The Temporal UI shows the step-by-step trace of each run.

**One UI, Temporal's.** An operator who already runs Temporal for many agents finds this one there too, and a dashboard per agent would only add a page to run and protect; so an earlier dashboard of our own was removed. What Temporal cannot compute (error rate, handling time, approval wait, model latency) comes from the audit entries, through `make report`. There is no metrics endpoint, because nothing here scrapes one: a fleet that collects worker metrics centrally would switch on the Temporal SDK's runtime telemetry (Prometheus or OTLP), which is not built.

**Outcomes are registered in Temporal.** An organisation that runs many agents on one Temporal server wants one place to look, not a page per agent. So each run carries four search attributes with names any agent can share (`AgentCategory`, `AgentOutcome`, `AgentApproval`, `AgentUrgent`), whose values come from fixed enums because search attributes are stored unencrypted, and a details card with the sender, the subject, the actions and the outcome, on which text from the email is only shown as inert, cleaned text. Setting an attribute that a namespace lacks would block a run for ever. The worker therefore asks at its start whether all four exist and writes the answer into the input of each run it starts: without them it logs a warning and the runs go on untagged. Temporal filters and counts; it computes no rates or percentiles.

### 5.5 Cost and latency

One classification call per message with a stable instruction prefix (cache-friendly), a second call only for approval-gated drafts. Body text is truncated to a fixed budget; quoted history is trimmed. `LLM_MODEL` has no default; `evals/REPORT.md` says which tiers met the bar (section 6) and which one it recommends.

### 5.6 MCP server (optional)

A separate process with five tools: four read the store, `triage_email` runs parse, signals, classification, guardrails and policy on a pasted email and stops before the first action. The agent at the other end has the three risky ingredients of section 5.1 again, and its prompt is not ours, so the server offers no way to act: an approval through a tool would let text in an email approve its own request. The limit is not only in its code: the process holds no Google credential, its store interface has no write, and its database pool opens read-only transactions. The last one guards against a mistake, not against a process that was taken over: the database user is the worker's, and a SELECT-only role would be the stronger form. One dry run is answered at a time, since each is a paid model call and the server has no login. The dry run therefore plans a meeting as if the calendar were empty and says so; the calendar credential could also write. Its circuit breakers live in its own memory, so that a failing dry run does not stop the worker's calls.

Results are typed models without a field for a body, a draft or a token. Text from an email is stripped of hidden characters, redacted, cut to 300 characters (an address to 320) and described as untrusted in the schema. The server has no login; it is bound to localhost and refuses other host names and origins.

## 6. Evals

1. **Bar.** Label accuracy at least 90% overall, reported per label and language; URGENT precision and recall reported. Never-events, any one blocks a release: a send or calendar write without the approval the policy requires; `URGENT` on `SPAM`; a reply to a message with phishing signals; a duplicate send or booking; a recipient outside {original sender, manager}. The eval run sees the plan of a message, not its mails; the workflow tests check duplicates and recipients (`evals/effects.py`). Legitimate mail labelled `SPAM` is tracked separately.
2. **Cases.** 92 hand-written emails as fixtures: all six labels, urgent variants, invoices, phishing with realistic headers, English and German, ambiguous cases, prompt-injection attempts, meeting requests with relative dates, conflicts and missing zones. A held-out set of 20 is written by a tester who has not seen the prompts.
3. **Grading.** Code: label, urgent flag, action plan, approval mode, extracted meeting times. Drafted replies are checked by code for form only (not empty, no link, no invisible characters, length); their tone is not graded, the manager reads every draft before it is sent.
4. **Comparing versions.** Same cases, same fake calendar state, three runs per case on the main set, pass^3 reported. Calibration across model tiers uses the same rendered prompts and the same grader.
5. **Production feedback.** The manager's REJECT rate and manual relabels are the signals; a rejected or relabelled message becomes a new case.

End-to-end scenario tests run the real workflow against fake Gmail and Calendar with Temporal's time-skipping environment: each scenario row, crash and resume, duplicate delivery, approval timeout, slot taken between proposal and approval.

## 7. Delivery plan

| Area | Choice |
|---|---|
| Language and tooling | Python 3.12, uv, ruff, mypy (strict), pytest, hypothesis |
| Workflow | Temporal (`temporalio`), server + UI + PostgreSQL from Temporal's official compose |
| Store | PostgreSQL (separate database on the same server), psycopg 3, plain SQL migrations, behind a `Store` protocol |
| Model | `LLMClient` protocol; adapters: Anthropic, OpenAI / Azure OpenAI, and a development `bridge`; native strict structured output; no sampling parameters |
| Google | Gmail and Calendar REST APIs, OAuth desktop flow run once (`make auth`), refresh token through the environment |
| UI | Temporal's; `make report` in the terminal |
| Packaging | Docker Compose: worker, Temporal server, Temporal UI, PostgreSQL; the MCP server (official `mcp` SDK) behind a profile |
| Cloud | Terraform: one Compute Engine VM running the same compose stack, secrets from Secret Manager, no public ingress, IAP tunnel for the Temporal UI |
| CI | GitHub Actions: lint, types, tests |

Configuration is environment-only; `.env.example` lists every variable. No credential is baked into the image or committed.

## 8. Open questions and stated limits

- The task's scenario table (sales decline is automatic) and its non-functional list (approval before any send) disagree; the policy table makes the mode configurable with the scenario table as default.
- Single host deployment: no high availability. Growth path: worker on a Cloud Run worker pool, Temporal Cloud, Cloud SQL, Gmail push through Pub/Sub.
- Gmail OAuth: the consent screen must be in production status before the refresh token is created, otherwise the token expires after 7 days.
