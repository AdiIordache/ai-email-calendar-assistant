# Resilience: retries, circuit breakers, model failover

The assistant calls three outside systems: Gmail, Google Calendar and a language-model API.
Each call runs inside a Temporal activity. Three layers keep an outage of one of them from
turning into lost mail or a storm of requests. The code is the package
`src/assistant/resilience/`, one module per layer: `retries.py`, `circuit.py` (the breaker around a
call; its rules are in `rules.py`, the stores of its state in `src/assistant/store/breakers.py`) and
`failover.py`. `guarded.py` puts the ports behind their breakers. What is built from the settings is
in `src/assistant/wiring.py`; the research behind the choices is summarised at the end.

## The three layers

1. **Retries with exponential backoff, by the workflow engine.** Temporal retries a failed
   activity, waiting longer each time, until the step's time budget is used up. A step then gets one
   fresh budget (so a worker stop or an outage longer than the budget does not by itself send
   mail to manual review); when that is used up too, the message is labelled `NeedsReview`. The SDK clients' own retries are switched off, so
   this is the only retry layer. A `PermanentError` (bad request, missing permission,
   refused content) is never retried; anything else is. Built by `activity_retry_policy`
   and `activity_retry_budget`.
2. **A circuit breaker per dependency**: `gmail`, `calendar`, `llm` and `llm_fallback`. After
   `CIRCUIT_FAILURE_THRESHOLD` failures in a row the circuit *opens*: calls fail at once with
   `CircuitOpenError` (a `TransientError` that says how long until the next trial, so the
   retry can be timed to it) instead of reaching the failing service. When the open period
   ends, one *trial* call is let through; its success closes the circuit, its failure opens
   it again for twice as long. The state lives in PostgreSQL (table `circuit_breakers`), so
   every worker process shares it and it survives a restart.
3. **A failover model endpoint.** When `LLM_FALLBACK_PROVIDER` is set, a model call the
   primary cannot serve goes to the fallback, which has a breaker of its own.

A model call therefore goes: activity attempt, breaker `llm`, primary endpoint; when that
fails or its circuit is open, breaker `llm_fallback`, fallback endpoint. If both fail, the
attempt fails with the primary's error, the fallback's as its cause, and Temporal tries again
after the primary's wait: neither a request that only the fallback rejects nor the fallback's
open circuit ends or delays the retries. With both circuits open the wait is the shorter of the
two, because either endpoint may be tried again then. The exception is content the primary
refused: then only the fallback can help, so its error counts, and when both refuse the step
ends.

### Choosing the fallback

Prefer **the same model on a second endpoint** (for example a second Azure OpenAI deployment
in another region). A different model is a different classifier: it may label some mail
differently, so run the eval suite against the fallback configuration before relying on it.
Either way the audit entry records, per model call, the provider and model that answered,
so mail handled during a failover can be found and reviewed. With a fallback at another
provider, email text goes to that second provider during an outage.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `RETRY_INITIAL_SECONDS` | 2 | Wait before the first retry |
| `RETRY_BACKOFF_COEFFICIENT` | 2 | Each wait is this many times the previous one (at least 1) |
| `RETRY_MAX_INTERVAL_SECONDS` | 300 | Longest single wait (at least the initial wait) |
| `RETRY_BUDGET_SECONDS` | 3600 | How long one step may keep retrying in total |
| `RETRY_MAX_ATTEMPTS` | 30 | Safety cap on attempts; the budget is the real limit |
| `CIRCUIT_FAILURE_THRESHOLD` | 5 | Failures in a row that open a circuit |
| `CIRCUIT_FAILURE_WINDOW_SECONDS` | 600 | A failure more than this after the previous one starts a new count |
| `CIRCUIT_RESET_SECONDS` | 60 | First open period |
| `CIRCUIT_RESET_MAX_SECONDS` | 900 | Longest open period after repeated failed trials |
| `CIRCUIT_ENDPOINT_ERROR_RESET_SECONDS` | 900 | Open period after an endpoint error (rejected key, missing model, no quota) |
| (derived) trial lease | 75 s + the call timeout | A trial holding its lease longer is presumed crashed; the next caller takes over. The call timeout is `LLM_TIMEOUT_SECONDS` for the model breakers and 60 s (the Google client's) for Gmail and Calendar |
| `LLM_FALLBACK_PROVIDER` | empty (no failover) | `anthropic`, `openai` or `azure_openai` |
| `LLM_FALLBACK_MODEL` | empty | Model (or Azure deployment) of the fallback |
| `LLM_FALLBACK_API_KEY` | empty | Key for the fallback; empty = the provider's usual key variable |
| `LLM_FALLBACK_ENDPOINT` | empty | Endpoint for the fallback; empty = the provider's usual endpoint variable |

With the defaults the waits between attempts are 2, 4, 8, 16, 32, 64, 128 and 256 seconds,
then 300 seconds ten times (`retry_schedule(settings)`): 19 attempts within the hour. An
invalid value (zero, negative, not finite, over 30 days, a coefficient below 1, a maximum below the
initial wait) stops the worker at start-up with an error naming the variable. A
misconfigured fallback (unknown provider, missing key or model) also fails at start-up, not
at the first outage.

The breaker compares times taken from each worker's own clock, so **workers on different
hosts need synchronised clocks** (NTP); a skew of a few seconds only shifts the open period.
A clock that is far ahead cannot block the other workers for long: an opening from the future
counts from the first call that meets it, so for one open period at most, and a trial lease
from the future by its own length or more is void.

## What a call's outcome does to the breaker

| The guarded call ends with | Breaker | Model failover |
|---|---|---|
| a result | success: closes a half-open circuit, resets the count | none needed |
| `PermanentError` (bad request, not found) | success: the service answered | no: the request itself is the problem |
| `ContentRefusedError` (content filter, refusal) | success | once, to the fallback |
| `TransientError`, `TimeoutError`, `ConnectionError` | failure: counts toward the threshold | yes |
| `TransientError` with a wait the server asked for (`Retry-After`) | not counted; no calls before now + that wait (at most 3600 s); on a failed trial at least the doubled open period | yes |
| `EndpointUnavailableError` (rejected key, missing model or deployment, no quota) | opens at once, for `CIRCUIT_ENDPOINT_ERROR_RESET_SECONDS` | yes |
| cancellation | nothing; a cancelled trial gives its lease back | none |
| any other exception (a bug) | nothing; a trial gives its lease back | none |

A failure counts toward the threshold only if the previous failure was at most
`CIRCUIT_FAILURE_WINDOW_SECONDS` ago, so a few failures spread over a quiet day never open
a circuit. Each failed trial doubles the open period, up to `CIRCUIT_RESET_MAX_SECONDS`
(after an endpoint error, up to the larger of that and the endpoint-error period); closing
the circuit resets it. A result only counts in the state its call was admitted in: an
ordinary call's while closed, a trial's while it holds the lease; a late result changes nothing.

**When the breaker's own database fails, the breaker steps aside (fails open).** If its
query fails or takes longer than 2 s, the call is made as if the circuit were closed,
nothing is recorded, and one warning per breaker per minute is logged. A database error is
never counted as a failure of the dependency: the breaker must not cause an outage.
The 2 s hold even when the server goes silent in the middle of a query, and the server ends
a breaker transaction left idle for 2 s, so a worker that loses its network in the middle of
one does not keep the row locked for the others.

### Errors of the Google APIs

Gmail and Calendar share one table, `port_error` in `src/assistant/google/errors.py`;
`tests/unit/google/test_errors.py` checks every row through both adapters. "Wait" is a
`Retry-After` header: it is kept on every error that is tried again, whatever the status.

| Google answers | Reason in the body | Error | Wait | Source |
|---|---|---|---|---|
| 401, after google-auth refreshed the token | any | `EndpointUnavailableError` | kept | [G], [C] |
| 403 or 429 | `dailyLimitExceeded`, `quotaExceeded` | `EndpointUnavailableError` | kept | [G], [C]: documented with 403 only |
| 403 | `accessNotConfigured`, `SERVICE_DISABLED` (the API is not enabled in the project) | `EndpointUnavailableError` | kept | [E], [S] |
| 403 | `rateLimitExceeded`, `userRateLimitExceeded`, `RATE_LIMIT_EXCEEDED` | `TransientError` | kept | [G], [C], [P] |
| 429 | any other, or none | `TransientError` | kept | [G], [C] |
| 408 | any | `TransientError` | kept | [RFC 9110](https://httpwg.org/specs/rfc9110.html#status.408), [T]; neither guide mentions it |
| 500 and above | any | `TransientError` | kept | [G], [C] |
| any other: 400, 403, 404, 409, 410, 412 | any other, or none | `PermanentError` | none | [G], [C] |
| the token refresh is refused (`invalid_grant`, `invalid_client`) | | `EndpointUnavailableError` | none | [G], [C]: repeat the sign-in |
| the token refresh fails but may be repeated, or the network fails | | `TransientError` | none | |

[G]: https://developers.google.com/workspace/gmail/api/guides/handle-errors
[C]: https://developers.google.com/workspace/calendar/api/guides/errors
[E]: https://developers.google.com/youtube/v3/docs/core_errors
[S]: https://docs.cloud.google.com/service-health/docs/troubleshooting
[P]: https://github.com/googleapis/googleapis/blob/master/google/api/error_reason.proto
[T]: https://docs.cloud.google.com/storage/docs/retry-strategy

- If a body names several reasons, one that stops every request wins over a rate limit.
- The adapters handle some answers themselves: 404 and 410 when they ask whether an event exists,
  409 for an event or label that exists already, 404 for a history cursor Gmail has forgotten
  (`CursorExpiredError`) and for a deleted message (`NotFoundError`).
- **Two answers are permanent here on purpose,** although one could expect otherwise:
  - 404 from the Calendar. The guide [C] suggests a backoff for it. But the id does not exist or the
    calendar is not shared with the account, and waiting changes neither.
  - 403 with the reason `domainPolicy`. The domain does not allow the app, so every request fails, as
    with an API that is not enabled. But only an administrator of the domain can change that, and no
    retry helps.
- `Retry-After` belongs to 503 in RFC 9110 and to 429 in
  [RFC 6585](https://www.rfc-editor.org/rfc/rfc6585#section-4). It is read as [RFC 9110](https://httpwg.org/specs/rfc9110.html#field.retry-after)
  defines it, whole seconds or a date, and counts for one day at most. Neither guide names the
  header. The Gmail guide says that a 429 comes with a retry time, but not where; only the header
  is read.
- **Not verified against the live APIs:** the reasons and their statuses come from the
  documentation. Three things were never seen live: which reason a project without the API enabled
  gets, whether a quota reason ever comes with 429, and whether Google sends `Retry-After` at all.

## Cases

Each row is a test; the test function's name starts with the row's number. Breaker rows run
against both the in-memory store and the PostgreSQL store through one parametrised fixture
(`tests/unit/resilience/test_breaker_cases.py`, rows 49 to 52 in `test_breaker_cancellation_and_clocks.py`); rows 16 to 21 and 40 run against a real
PostgreSQL only (`tests/integration/resilience/test_postgres_breakers.py`); failover rows
are in `tests/unit/resilience/test_failover.py`. Unless the row says otherwise: threshold 3,
failure window 600 s, first open period 60 s (at most 900 s), endpoint-error period 900 s,
trial lease 120 s.

| # | Case | Starting state | Event | Expected state and outcome |
|---|---|---|---|---|
| 1 | Success while closed | closed, 0 failures | call succeeds | closed, 0 failures; result returned |
| 2 | Failures below the threshold | closed, 0 failures | 2 failures, a success, 2 failures | closed; count 1, 2, then 0 after the success, then 1, 2 |
| 3 | The failure that reaches the threshold | closed, 2 failures | third failure | open until now + 60 s; the next call is refused with `CircuitOpenError` and the service is not called |
| 4 | Open, 1 ms before the open period ends | open since T | call at T + 60 s - 1 ms | refused; `retry_after_seconds` = 0.001, also on the error; still open |
| 5 | Open, at and after the end of the open period | open since T | call at T + 60 s (and at T + 90 s) | half-open; this caller is admitted as the trial |
| 6 | Trial succeeds | half-open, trial in flight | trial succeeds | closed, 0 failures; the next calls flow |
| 7 | Trial fails | half-open, trial in flight | trial fails at time F | open again, for 120 s from F |
| 8 | Second caller during the trial | half-open, trial in flight | another call | refused; the service is not called |
| 9 | Trial cancelled | half-open, trial in flight | the trial is cancelled | lease given back, still half-open; the next caller becomes the trial |
| 10 | Trial holder crashed | half-open, lease taken at L | call at L + 120 s | admitted as the new trial (lease taken over); the default lease is 75 s + the call timeout |
| 11 | `PermanentError` from the service | closed, 2 failures | call raises `PermanentError` (any number of times) | error propagates unchanged; counts as success: closed, 0 failures |
| 12 | Late result from a call admitted before the circuit opened | closed; call A in flight; other failures open the circuit | A then fails, or succeeds | no change: still open, same count, `opened_at` unchanged |
| 13 | State-change callback | closed | open, half-open, close the circuit | `on_change(name, old, new, reason)` once per transition, in order, with reasons `threshold`, `trial_started`, `trial_succeeded`; a raising `on_change` does not break the call |
| 14 | Breaker database unavailable or broken | any | call | fails open: the call is made and its outcome returned, nothing is recorded (a failure does not count), one warning per minute |
| 15 | Unknown breaker name | no row | call | admitted as closed; the row is created, closed with 0 failures |
| 16 | Shared state between workers | two pools (two workers), closed | threshold failures through worker 1 | worker 2's next call is refused without calling the service |
| 17 | Survives a restart | open since T | pool closed, new pool and breaker, call at T + 20 s | still open, refused with 40 s left: the period counts from the original opening |
| 18 | Exactly one trial under concurrency | open past its period, or half-open with an expired or a returned lease | 50 concurrent admits on separate connections, 30 rounds | exactly one admitted, as the trial, in every round |
| 19 | Concurrent failures at the threshold | closed, 0 failures | 50 concurrent failures on separate connections, 30 rounds | opened exactly once; count = threshold; later failures ignored |
| 20 | Memory store and PostgreSQL store agree | fresh breaker | random sequences of admits, results of every kind, releases, forced modes and clock steps (Hypothesis) | same admissions, same transitions, same snapshot |
| 21 | Migration | empty schema, then migrated | apply `0003_circuit_breakers.sql` with the others, then again | no error; the table exists once |
| 22 | `TimeoutError` or `ConnectionError` from the service | closed, 2 failures | call raises one | counted as a failure: open; the error propagates unchanged |
| 23 | Any other exception (a bug) | closed with 2 failures, or half-open with a trial | call raises `ValueError` | nothing counted; a trial gives its lease back; the error propagates |
| 24 | Ordinary call cancelled | closed, 2 failures | call cancelled | nothing reported: closed, 2 failures |
| 25 | Trial cancelled again while giving its lease back | half-open, trial in flight | cancelled twice, the second time during the release | the release still completes; the next caller becomes the trial |
| 26 | Stale trial cancelled after its lease was taken over | half-open; trial A's lease taken over by trial B | A is cancelled | B keeps the lease: a third caller is refused |
| 27 | Late trial result | half-open; A's lease taken over by B; B succeeds (closed) | A then fails | ignored: closed, 0 failures |
| 28 | Breaker database fails while recording a result | closed | call succeeds, or fails, then the record fails | the call's own result, or its own error, is returned unchanged; a warning is logged |
| 29 | Refusal error | open | call refused | `CircuitOpenError` is a `TransientError`; its message names the dependency, why the circuit opened and the seconds until the next trial, nothing else; `retry_after_seconds` and `reason` carry them |
| 30 | Naive timestamps | any | a store operation with a naive time; a clock returning naive times | store: `PermanentError`; breaker: `ValueError` before the store is asked |
| 31 | Stale streak restarts | closed, 2 failures, the last at T | failure at T + 601 s (and, separately, at T + 600 s) | count restarts at 1, closed (at T + 600 s: count 3, open) |
| 32 | Each failed trial doubles the open period, up to the maximum | opened by the threshold | trials keep failing | open periods 60, 120, 240, 480, 900, 900 s |
| 33 | Closing resets the open period | open period doubled to 240 s | a trial succeeds, then the threshold is reached again | the new open period is 60 s |
| 34 | Endpoint error opens at once | closed, 0 failures | call raises `EndpointUnavailableError` | open for 900 s, reason `endpoint_error`; failed trials then keep 900 s (the cap is the larger of 900 and 900) |
| 35 | Server-stated wait blocks without counting | closed, 2 failures | call raises `TransientError(retry_after_seconds=30)` | count still 2; open until now + 30 s, reason `retry_after`; calls refused with the time left; after 30 s one trial, whose success closes |
| 36 | Server-stated wait is capped | closed | `TransientError(retry_after_seconds=86400)` | open for 3600 s |
| 37 | Forced open | `mode = forced_open`, closed | calls | every call refused; the service is never called; the state is not changed |
| 38 | Forced closed | `mode = forced_closed`, open | calls that fail past the threshold | every call admitted; nothing recorded; back in `auto` the stored state is unchanged |
| 39 | Store unavailable never counts | closed, store fails | many failing calls | every call reaches the service; nothing counted; one warning in the first minute, one more after a minute |
| 40 | Breaker query slower than the timeout | another connection holds the breaker's row lock | call | fails open after the timeout: the service is called; the same when the server never answers at all |
| 49 | Stale trial result | half-open; A's lease taken over by B, B in flight | A fails, or succeeds | ignored; B's result decides |
| 50 | Service that always asks for a short wait | closed | every call and trial ends with `Retry-After: 1` | open periods 1, 60, 120, 240, 480, 900, 900 s; a longer stated wait is honoured |
| 51 | A worker's clock a day ahead | opened, or trial started, by that worker | another worker calls | refused for one open period at most; a lease that far ahead does not count, one ahead by less than its length does |
| 52 | Why the circuit is open | opened by each kind of failure, or forced | call refused | `reason` on the error and in its message, `open_reason` in the row; cleared on closing; never the text of the error |

Failover (the `llm` and `llm_fallback` breakers around the two model clients):

| # | Case | Primary | Fallback | Expected |
|---|---|---|---|---|
| 41 | Primary answers | answers | not called | primary's answer |
| 42 | Transient failure, rate limit, endpoint error or open circuit | raises it | answers | fallback's answer; its usage names the fallback provider and model; `on_failover` reason `transient`, `rate_limited`, `endpoint_error` or `circuit_open` |
| 43 | Primary's circuit open | not called at all | answers | fallback's answer |
| 44 | Content refused | `ContentRefusedError` | answers, or refuses too | fallback's answer, reason `content_refused`; if the fallback refuses too, its error with the primary's as cause; asked exactly once |
| 45 | Other `PermanentError` | raises it | not called | the primary's error, unchanged |
| 46 | Both fail | transient failure | any `TransientError` or `PermanentError` | the primary's error and its wait, with the fallback's as `__cause__` |
| 46 | Refused, then the fallback fails | `ContentRefusedError` | transient failure | the fallback's error and its wait, with the refusal as `__cause__` |
| 47 | Both circuits open | open, 300 s left (or 40 s) | open, 40 s left (or 300 s) | `CircuitOpenError` of `llm`, with its reason and the shorter wait (40 s); neither endpoint is called |
| 48 | No prompt text | any failover | | the reason passed to `on_failover` and every error message contain no prompt text |

Also tested: a Hypothesis state machine (`test_breaker_state_machine.py`) runs random
interleavings of calls from two workers, outcomes of every kind and clock steps, and checks
that no call is admitted while the circuit is open before its period ends, that two trials
never hold a lease at once, that no lease leaks and that the stored row stays consistent;
a database that goes silent mid-operation (`test_silent_database.py`); a call cancelled
while the breaker admits it or records its result (`test_breaker_cancellation_and_clocks.py`: no lease leaks);
the guarded ports (`test_guarded_ports.py`); building the clients and breakers from the
settings (`test_build.py`, `test_breaker_policy.py`); the retry policy (`test_retry_policy.py`).

## Seeing and changing the breaker state

The dashboard's overview lists the breakers under "Connections" ("unknown" when they cannot
be read). The state is the table `circuit_breakers` in the application database:

```sql
SELECT name, mode, state, consecutive_failures, last_failure_at, opened_at, open_until,
       open_reason, open_seconds, trial_started_at, updated_at
FROM circuit_breakers ORDER BY name;
```

`state` is `closed`, `open` or `half_open`; `open_until` is when the next trial may start;
`open_reason` says why it opened: `5 failures in a row`, `asked to wait 30 s`, or `endpoint
unavailable` with what has to be repaired, for example `endpoint unavailable: authentication`. The
adapter that raises the error states that (`EndpointProblem` in `src/assistant/ports.py`); the
provider's text is never stored;
`open_seconds` is the current open period (it doubles on failed trials);
`trial_started_at` is set while a trial call holds the lease. A breaker without a row is
closed. Each transition is reported once, by the worker whose call caused it, through the
`on_change` callback with a reason (`threshold`, `endpoint_error`, `trial_failed`,
`retry_after`, `trial_started`, `trial_succeeded`); `endpoint_error` needs a person.

`mode` is `auto` unless an operator overrides it. To stop all calls to a dependency (for
example during a known provider incident), or to let every call through whatever the
state (for example when the breaker misjudges a service that is up):

```sql
INSERT INTO circuit_breakers (name, state, mode, updated_at)
VALUES ('llm', 'closed', 'forced_open', now())          -- or 'forced_closed'
ON CONFLICT (name) DO UPDATE SET mode = EXCLUDED.mode, updated_at = EXCLUDED.updated_at;
```

and to hand control back to the breaker:

```sql
UPDATE circuit_breakers SET mode = 'auto', updated_at = now() WHERE name = 'llm';
```

While forced open, refused calls say "next trial in" the first open period, so waiting
steps look again at that pace. While forced closed nothing is counted.

## Background

The choices follow a review of published practice (2026-12-21): priority-ordered failover inside one attempt with one breaker per endpoint
(what the major gateways do for primary plus backup); a consecutive count bounded by a time
window rather than a failure rate (rate-based breakers need more calls than this service
makes); growing open periods against flapping; honouring a server-stated wait instead of
counting it; opening at once on errors only a person can fix; failing open when the
breaker's own store is down; a manual override. Not adopted: failure-rate windows, a
minimum number of distinct workflows per opening, two successes to close, a steady share of
traffic on the fallback, and the database clock for comparisons.
