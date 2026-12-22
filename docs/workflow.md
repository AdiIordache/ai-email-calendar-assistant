# The email workflow

One Temporal workflow handles one Gmail message, from the fetch to the audit entry. Its id is
`email-<Gmail message id>`, so a message cannot be handled twice at the same time.

| File | Holds |
|---|---|
| `src/assistant/workflows/email_workflow.py` | the order of the steps, the wait for the manager, the endings |
| `src/assistant/workflows/activities.py` | the steps: the reads, the model calls, the automatic actions, the audit entry |
| `src/assistant/workflows/approval_steps.py` | the steps of an approval: 7, 8, 11 and 12 below, and `send_notice` |
| `src/assistant/workflows/side_effects.py` | labels and mail, guarded against repetition by the ledger |
| `src/assistant/workflows/steps.py` | what surrounds every step: its log line, and its error as Temporal should treat it |
| `src/assistant/workflows/deps.py` | the production dependencies: `async with build_deps(settings) as deps`, with optional callbacks for circuit changes and failovers |
| `src/assistant/workflows/contracts.py` | names and payloads shared with the poller |
| `src/assistant/workflows/tags.py` | the search attributes of a run |

What to do with an email, and the wording of what is sent, is decided in the package
`assistant.pipeline`; its docstring lists the modules in reading order.

## Steps

| # | Activity | What it does |
|---|---|---|
| 1 | `load_options` | Reads the timeouts, the retry policy and the reminder time from the settings. They are then part of the run's history: a configuration change applies to new runs and cannot disturb one that is waiting |
| 2 | `fetch_and_analyse` | Reads the email, computes the signals on the full email, then trims the copy kept in history. At most 50 suspicious links of 1000 characters are kept: Temporal refuses a payload over 2 MB |
| 3 | `classify` | Model call 1. Reads the email from Gmail again, because the trimmed copy may lack text |
| 4 | `decide` | Limits on automatic replies, guardrails, policy, and the slot search for a meeting |
| 5 | `change_labels`, `send_template_reply`, `notify_manager` | The automatic actions, in the order of the plan, one activity each |
| 6 | `draft` | Model call 2, only when the plan holds a model-written reply. An empty draft is refused |
| 7 | `prepare_approval` | Builds the request with a new secret token |
| 8 | `send_approval_request` | Saves the request, mails it to the manager, stores the thread of that mail |
| 9 | `write_audit` | Outcome `awaiting_approval` |
| 10 | (wait) | An `approval_decision` signal, one reminder, or the expiry |
| 11 | `record_decision` | Closes the request in the store; the first decision stands |
| 12 | `book_event`, `send_approved_reply` | The approved actions. Each checks in the store that the request is approved |
| 13 | `write_audit` | The final entry |

Steps 6 to 12 run only when the plan has actions that need approval. Two more activities run when they
are needed: `send_notice` mails the manager in the approval thread (reminder, expiry, or why something
approved was not done), and `mark_needs_review` applies the `NeedsReview` label when the run could not
finish.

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
- A reply that offers other times is checked in the same way right before it is sent. If any offered
  time is past or taken, it is not sent (the approved text is not true any more), the message is
  marked `NeedsReview`, and the manager gets a mail that names the time.
- When a run fails before it waits for an answer, its request may already be in the manager's inbox.
  It is closed as `expired`, the manager gets a mail that it was withdrawn, and the audit entry says so.

**Two requests for the same time.** When a meeting request is decided, times that other requests
would take count as busy: the event of each pending request until it expires, and a time proposed
within the last 15 minutes whose request is not mailed yet (table `slot_holds`). So the second sender
is offered other times, also when both mails arrive in one poll, and the approval request says why.
Only the time to be booked is held, not the alternatives a counter-proposal offers: two senders may
be offered the same ones. A rejected, expired or finished request holds nothing. The check at
approval looks at the calendar only, so a request never blocks itself.

The notices (reminder, expired, slot taken, offer outdated, withdrawn, not carried out) are replies in the thread of the
approval request, because an answer is only recognised there. Their text is written by code:
no text from the email's body or from the model. They are retried like every other
step, and their failure does not change the outcome.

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
action fails and the manager is told.

**One booking at a time, across all workers.** From the look at the calendar to the insert (and to the
hold, when a meeting is decided) a step holds the lock `calendar:<calendar id>` in the store, a
PostgreSQL advisory lock inside an open transaction. PostgreSQL releases it when the transaction ends
or the holder's connection is lost, so a killed worker leaves nothing behind. A step waits at most 15 s
for it, then fails as `Transient` and is retried. A connection pooler in transaction mode is fine. If
the database drops the connection while a booking is under way, another worker can take the lock
before the insert is finished: only then could two bookings still clash.

## Automatic replies

Fixed-text replies that go out without an approval (declines, acknowledgements, thank-yous):

1. **One per thread, ever.** The ledger row `thread:<thread id>:auto_reply` names the message whose
   reply took the place.
2. **At most `AUTO_REPLY_DAILY_LIMIT` (10) per sender address in any 24 hours**, one row per reply in
   `auto_reply_log`.
3. Never to automatic, bulk or no-reply mail; ours carry `Auto-Submitted: auto-replied`.

Both limits are checked when the plan is made and taken, atomically, right before the send, so mails
handled at the same time cannot exceed them together. A reply counts before it is sent: one that then
fails still counts, which can only mean fewer replies. A reply the manager approved does not count.

This cannot become a mail loop: a well-behaved autoresponder does not answer mail marked
`Auto-Submitted`, and its own mail is recognised by the same header; one that ignores the header but
stays in the thread meets rule 1; one that opens a new thread each time meets rule 2.

## Urgent notifications

At most `NOTIFY_DAILY_LIMIT` (10) per sender address in any 24 hours, one row each in `notice_log`,
taken atomically right before the send. None for bulk, auto-submitted or no-reply mail from outside;
the same mail from an internal sender (DMARC pass), such as our own monitoring, does cause one. When
no notice goes out the email is still labelled and starred, and `block_reasons` says why. Without the
limit, a machine that answers every notification would get the next one for ever.

## Timeouts and retries

Defaults; the variables are described in `docs/resilience.md`.

| What | Value |
|---|---|
| All attempts of one step (`schedule_to_close`) | `RETRY_BUDGET_SECONDS`, 1 hour, and once more if it runs out |
| One attempt, Gmail, calendar, store | 150 s: two Google calls of 60 s each and a margin |
| One attempt, model steps | 60 s + 2 x `LLM_TIMEOUT_SECONDS` + 30 s = 210 s: the Gmail read, the primary and the fallback endpoint |
| One attempt, development bridge | 1890 s, and a heartbeat at least every 2 minutes |
| Waits between attempts | 2, 4, 8 ... 256 s, then 300 s |
| Attempt cap | 30, only a safety net |

The budget includes time in which no worker is running. A step that runs out of time or attempts
therefore gets one fresh budget, once: a stop or an outage of up to about two hours does not send the
mail to manual review. The audit entry (`retried_steps`) and the dashboard name the steps that needed
it. Errors that are not retried get no second budget. Waiting for an approval has no such limit.

An attempt that runs into its time limit is cancelled inside the worker about 5 s later.

### Errors and retries

| Error type in Temporal | From | Retried |
|---|---|---|
| `PermanentError` | bad request, missing permission, invalid data | no |
| `MessageDeleted` | the message was deleted before its labels were changed | no |
| `ContentRefused` | the model provider(s) refused the content | no |
| `CircuitOpen` | a circuit breaker refused the call | yes, when the circuit allows the next trial |
| `EndpointUnavailable` | rejected key, missing model, no quota | yes |
| `Transient` | timeout, 429, 5xx, and any unexpected exception (only its type is reported) | yes |
| `Unexpected` | steps of a poll only: an unexpected exception for the fifth time | no |

When the error states a wait (an open circuit, a server's `Retry-After`), the next attempt runs
after that wait plus 0 to 10 s of jitter, but never sooner than the normal wait for that attempt (a
server that keeps answering `Retry-After: 1` must not use up the 30 attempts in minutes) and never
later than `RETRY_MAX_INTERVAL_SECONDS`.
Temporal caps the delay in the same way; the activity does it itself so that this does not depend
on the server's version. Example, pinned by a test: after a `Retry-After` of one hour the step is
tried every 5 minutes and the circuit refuses each attempt without calling the provider: one request
in the first hour, and the step's second budget then gets the answer.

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
| `completed` | everything in the plan was done, or the manager rejected it, or it expired (unless the policy asked for a review). Also when the message was deleted before its labels were applied (noted in the summary) |
| `needs_review` | the policy asked for a review, or a step failed for good and the `NeedsReview` label was applied |
| `failed` | a step failed for good and the label could not be applied either, or the final audit entry could not be written |

After a failure the entry holds the step and the error on one line. Actions done before it stay
`done`, the failing one is `failed`, later ones are `skipped`. `failed` on a send means it could
not be confirmed: after a timeout the mail may still have gone out.

`block_reasons` says why a reply or booking that was due was held back ("bulk mail", "automatic reply
limit reached", "one automatic reply per thread", "urgent notice limit reached", "no urgent notice
for automatic mail", "the approved time is no longer free", ...). The
phrases are fixed in `assistant.pipeline.reasons`, never text from the mail or a provider. The dashboard shows
them as "Held back because". It is empty when nothing was held back.

`overrides` says what the guardrails changed in the model's answer, for example "primary_label TASK ->
SPAM: DMARC fail with a suspicious link". The dashboard shows it as "Changed by the guardrails". It is
empty when they changed nothing.

## What an operator sees in the Temporal UI

Each run has a details card and, in a namespace that has them, four search attributes to filter by:
[operations.md](operations.md), "Finding runs in Temporal". They change together:

| When | `AgentCategory` | `AgentOutcome` | `AgentApproval` | `AgentUrgent` |
|---|---|---|---|---|
| start (set by the poller) | `none` | `in_progress` | `none` | false |
| after `decide` | the label | `in_progress` | `none` | as decided |
| the request was mailed | | `awaiting_approval` | `pending` | |
| the answer or the expiry was recorded | | `in_progress` | `approved`, `rejected` or `expired` | |
| end | | `completed`, `needs_review` or `failed` | `expired` when a request had to be withdrawn | |

Only what changed is written. The run's input says whether to write at all (`tagged`), so a history
without that field replays without any.


- **Waiting for the manager:** status Running, last events a completed `write_audit` and two
  started timers (reminder and expiry). The query `status` answers
  `{"stage": "awaiting_approval", "request_id": ...}`.
- **Retrying during an outage:** status Running with one pending activity; its attempt number, last
  failure and next retry time are under "Pending Activities".
- **Failed email:** status **Completed**, not Failed. Result: `needs_review` or `failed`. The failed
  activity is red in the history, followed by `mark_needs_review` and `write_audit`. Find
  these runs by `AgentOutcome`.
- **Status Failed or a repeating "workflow task failed":** a bug in the workflow code or a change
  that does not fit running workflows (see below).

The history holds the trimmed email, the draft and the approval token, so access to the Temporal
UI must be restricted like access to the mailbox. A finished run stays there for
`TEMPORAL_RETENTION_DAYS` (30).

Each activity attempt logs one JSON line: `event`, `message_id`, `action`, `attempt`,
`duration_ms`, `outcome` (`ok` or the error type) and, on failure, `error`. It holds no text from
the email.

## The replay tests

Runs wait for days, so they meet new versions of the code. Temporal replays the history on the new
code; if that issues other commands, the run is stuck. `tests/workflow/test_replay.py` replays three
recorded runs and fails on such a change: an email (a meeting request, a reminder, an approval), an
email whose run sets search attributes, and a poll (one message started, one given up on). The details
card is no part of a history, so it may change freely.

If it fails and the change was not meant to alter the steps, fix the change. If it was:

1. Protect the runs that are waiting: put the new steps behind `workflow.patched("<name>")`, and the
   old history still replays. Or let the waiting runs finish before deploying.
2. Only then record a new history:

   ```sh
   uv run python -m tests.workflow.record_history email   # or: tagged, poll
   ```

3. Commit the new file in `tests/workflow/histories/` together with the change.

The other workflow tests keep no workflow in memory between steps, so each step replays the
history up to there.

## Running the tests

`uv run pytest tests/workflow` downloads Temporal's test server once into `.temporal-test/`
(git-ignored). `tests/integration/workflow` also needs `TEST_DATABASE_URL` (`make test-db-up`).
