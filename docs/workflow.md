# The email workflow

One Temporal workflow handles one Gmail message, from the fetch to the audit entry. Its id is
`email-<Gmail message id>`, so a message cannot be handled twice at the same time.

| File | Holds |
|---|---|
| `src/assistant/workflows/email_workflow.py` | the order of the steps, the wait for the manager, the endings |
| `src/assistant/workflows/activities.py` | every read, model call and side effect, each guarded against repetition |
| `src/assistant/workflows/deps.py` | the production dependencies: `async with build_deps(settings) as deps` |
| `src/assistant/workflows/contracts.py` | names and payloads shared with the poller |

What to do with an email, and the wording of what is sent, is decided in `assistant.pipeline`.
The exception is the short notices to the manager (below).

## Steps

| # | Activity | What it does |
|---|---|---|
| 1 | `load_options` | Reads the timeouts, the retry policy and the reminder time from the settings. They are then part of the run's history: a configuration change applies to new runs and cannot disturb one that is waiting |
| 2 | `fetch_and_analyse` | Reads the email, computes the signals on the full email, then trims the copy kept in history. At most 50 suspicious links of 1000 characters are kept: Temporal refuses a payload over 2 MB |
| 3 | `classify` | Model call 1. Reads the email from Gmail again, because the trimmed copy may lack text |
| 4 | `decide` | Rate limit, guardrails, policy, and the slot search for a meeting |
| 5 | `change_labels`, `send_template_reply`, `notify_manager` | The automatic actions, in the order of the plan, one activity each |
| 6 | `draft` | Model call 2, only when the plan holds a model-written reply. An empty draft is refused |
| 7 | `prepare_approval` | Builds the request with a new secret token |
| 8 | `send_approval_request` | Saves the request, mails it to the manager, stores the thread of that mail |
| 9 | `write_audit` | Outcome `awaiting_approval` |
| 10 | (wait) | An `approval_decision` signal, one reminder, or the expiry |
| 11 | `record_decision` | Closes the request in the store; the first decision stands |
| 12 | `book_event`, `send_approved_reply` | The approved actions. Each checks in the store that the request is approved |
| 13 | `write_audit` | The final entry |

Steps 6 to 12 run only when the plan has actions that need approval.

**The token** comes from an activity (`secrets.token_urlsafe`) and not from
`workflow.random()`. That generator is seeded for replay, not for secrecy. The result of an
activity is recorded in history, so the token is also the same on every replay.
`prepare_approval` has no side effect, so when it is retried the unused token was never seen
by anyone.

## Approval

```mermaid
stateDiagram-v2
    [*] --> pending: request mailed
    pending --> pending: reminder (once, after APPROVAL_REMINDER_HOURS)
    pending --> approved: APPROVE
    pending --> rejected: REJECT
    pending --> expired: APPROVAL_EXPIRY_HOURS without an answer
    approved --> done: event created, reply sent
    approved --> needs_review: slot taken, or a step failed (the manager is told)
    rejected --> done: nothing is sent or booked
    expired --> done: nothing is sent or booked (the manager is told)
```

- Only the first `APPROVE` or `REJECT` for this run's request id counts. A signal for another
  request, an `UNCLEAR` one or a later one is logged (`approval_signal_ignored`) and ignored.
  Every signal is also in the history.
- A signal that arrives before the run waits is kept and used.
- The deadlines count from the moment the request was prepared. There is no reminder when it
  would come at or after the expiry.
- The reminder runs beside the wait: when mail cannot be sent, an answer is still acted on at once.
- Before each attempt to create the event, the calendar is read again. When the time is taken
  or already past, nothing is booked, no reply is sent, and the manager gets a mail.
- When a run fails before it waits for an answer, its request is closed as `expired`, so a late
  answer finds no open request.

The notices (reminder, expired, slot taken, not carried out) are replies in the thread of the
approval request, because an answer is only recognised there. Their text is written by code:
no text from the email's body or from the model. They are never retried past the budget and
their failure does not change the outcome.

## Nothing happens twice

Temporal may run an activity again after a crash or a timeout. Every side effect therefore has a
row in the ledger with the key `<message id>:<action>`: the intent before the call, the result
after it. What a new attempt finds decides what it does:

| Ledger | Labels | Mail | Calendar event |
|---|---|---|---|
| no row (new) | apply | send | check the slot, create |
| intent without result (in flight) | apply again (no harm in Gmail) | look for the mail, see below | does the event exist? Then record it. Otherwise check the slot and create |
| result recorded (done) | nothing | nothing, use the recorded result | nothing |

**Mail in flight.** Every mail carries a key derived from the message and the action
(`X-Assistant-Key`). `find_sent` looks for it in the thread and in the newest sent mail:

1. Found: record it, send nothing.
2. Not found for the first time since the last send: do not send. The attempt fails and the next
   one runs 30 s later (`RESEND_WAIT_SECONDS`; at most the maximum retry interval).
3. Still not found: send again.

Each further send needs its own second look. Looks and repeated sends are ledger rows
(`...:absent:<n>`, `...:resend:<n>`), so the rule also holds across crashes and workers.

The `NeedsReview` label of a failed run has no ledger row: applying it again is harmless, and it must
work while the database is down.

Limits: outside the thread, `find_sent` gives up after 100 newer sent mails or at sent mail older
than three days. A mail that went out but cannot be found within those bounds would be sent again.

**Calendar events** have an id derived from the message and the time, so a second insert is
recognised by Google. An event that the manager deleted meanwhile is not created again: the
action fails and the manager is told. One worker makes one booking at a time, from the look at the
calendar to the insert, so two requests for the same time that are approved together cannot both be
booked. Nothing protects two worker processes from each other here: with several workers a double
booking is possible when both check the calendar within the same moment.

An automatic reply starts the sender's rate-limit window only after it was sent. The limit is
checked when the plan is made, so two mails from one sender handled in the same seconds can both
be answered.

## Timeouts and retries

Defaults; the variables are described in `docs/resilience.md`.

| What | Value |
|---|---|
| All attempts of one step (`schedule_to_close`) | `RETRY_BUDGET_SECONDS`, 1 hour |
| One attempt, Gmail, calendar, store | 150 s: two Google calls of 60 s each and a margin |
| One attempt, model steps | 60 s + 2 x `LLM_TIMEOUT_SECONDS` + 30 s = 210 s: the Gmail read, the primary and the fallback endpoint |
| One attempt, development bridge | 1890 s, and a heartbeat at least every 2 minutes |
| Waits between attempts | 2, 4, 8 ... 256 s, then 300 s |
| Attempt cap | 30, only a safety net |

The budget includes time in which no worker is running: a step that was scheduled when the
workers stopped for more than an hour ends in review. Waiting for an approval has no such limit.

An attempt that runs into its time limit is cancelled inside the worker about 5 s later.

### Errors and retries

| Error type in Temporal | From | Retried |
|---|---|---|
| `PermanentError` | bad request, missing permission, invalid data | no |
| `ContentRefused` | the model provider(s) refused the content | no |
| `CircuitOpen` | a circuit breaker refused the call | yes, when the circuit allows the next trial |
| `EndpointUnavailable` | rejected key, missing model, no quota | yes |
| `Transient` | timeout, 429, 5xx, and any unexpected exception (only its type is reported) | yes |

When the error states a wait (an open circuit, a server's `Retry-After`), the next attempt runs
after that wait plus 0 to 10 s of jitter, but never sooner than the normal wait for that attempt (a
server that keeps answering `Retry-After: 1` must not use up the 30 attempts in minutes) and never
later than `RETRY_MAX_INTERVAL_SECONDS`.
Temporal caps the delay in the same way; the activity does it itself so that this does not depend
on the server's version. Example, pinned by a test: after a `Retry-After` of one hour the step is
tried every 5 minutes, the circuit refuses each attempt without calling the provider, and the step
ends in review after one hour with one request made.

`CircuitOpen` names why the circuit opened in the breaker's own words (`endpoint unavailable:
authentication`, `5 failures in a row`), also when another run opened it. When an earlier attempt of
the same step saw the failure itself, the message also ends with `last failure: ...` (kept in the
heartbeat details, which need Temporal Server 1.16 or newer to survive every failure). That part is
the adapter's error and can hold up to 300 characters of the provider's own text.

## How a run ends

A failed email never blocks others: the workflow always completes, except when an operator
cancels it.

| Outcome | When |
|---|---|
| `completed` | everything in the plan was done, or the manager rejected it, or it expired. Also when the message was deleted before it was processed (noted in the summary) |
| `needs_review` | the policy asked for a review, or a step failed for good and the `NeedsReview` label was applied |
| `failed` | a step failed for good and the label could not be applied either, or the final audit entry could not be written |

After a failure the entry holds the step and the error on one line. Actions done before it stay
`done`, the failing one is `failed`, later ones are `skipped`. `failed` on a send means it could
not be confirmed: after a timeout the mail may still have gone out.

## What an operator sees in the Temporal UI

- **Waiting for the manager:** status Running, last events a completed `write_audit` and two
  started timers (reminder and expiry). The query `status` answers
  `{"stage": "awaiting_approval", "request_id": ...}`.
- **Retrying during an outage:** status Running with one pending activity; its attempt number, last
  failure and next retry time are under "Pending Activities".
- **Failed email:** status **Completed**, not Failed. Result: `needs_review` or `failed`. The failed
  activity is red in the history, followed by `mark_needs_review` and `write_audit`. Find
  these runs in the dashboard, by outcome.
- **Status Failed or a repeating "workflow task failed":** a bug in the workflow code or a change
  that does not fit running workflows (see below).

The history holds the trimmed email, the draft and the approval token, so access to the Temporal
UI must be restricted like access to the mailbox.

Each activity attempt logs one JSON line: `event`, `message_id`, `action`, `attempt`,
`duration_ms`, `outcome` (`ok` or the error type) and, on failure, `error`. It holds no text from
the email.

## The replay test

Runs wait for days, so they meet new versions of the code. Temporal replays the history on the new
code; if that issues other commands, the run is stuck. `tests/workflow/test_replay.py` replays a
recorded run (a meeting request, a reminder, an approval) and fails on such a change.

If it fails and the change was not meant to alter the steps, fix the change. If it was:

1. Protect the runs that are waiting: put the new steps behind `workflow.patched("<name>")`, and the
   old history still replays. Or let the waiting runs finish before deploying.
2. Only then record a new history:

   ```sh
   uv run python -m tests.workflow.record_history
   ```

3. Commit the new file in `tests/workflow/histories/` together with the change.

The other workflow tests keep no workflow in memory between steps, so each step replays the
history up to there.

## Running the tests

`uv run pytest tests/workflow` downloads Temporal's test server once into `.temporal-test/`
(git-ignored). `tests/integration/workflow` also needs `TEST_DATABASE_URL` (`make test-db-up`).
