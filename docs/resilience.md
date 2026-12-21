# Resilience: retries, circuit breakers, model failover

The assistant calls three outside systems: Gmail, Google Calendar and a language-model API.
Each call runs inside a Temporal activity. Three layers keep an outage of one of them from
turning into lost mail or a storm of requests. The code is `src/assistant/resilience.py`.

## The three layers

1. **Retries with exponential backoff, by the workflow engine.** Temporal retries a failed
   activity, waiting longer each time. The SDK clients' own retries are switched off, so this
   is the only retry layer. A `PermanentError` (bad request, missing permission, invalid
   output) is never retried; anything else is. Built by `activity_retry_policy(settings)`.
2. **A circuit breaker per dependency**: `gmail`, `calendar`, `llm` and `llm_fallback`. After
   `CIRCUIT_FAILURE_THRESHOLD` failures in a row the circuit *opens*: calls fail at once with
   `CircuitOpenError` (a `TransientError`, so Temporal keeps backing off) instead of reaching
   the failing service. After `CIRCUIT_RESET_SECONDS` one *trial* call is let through; its
   success closes the circuit, its failure keeps it open for another period. The state lives
   in PostgreSQL (table `circuit_breakers`), so every worker process shares it and it survives
   a restart: a second worker does not start hammering a service the first one found down.
3. **A failover model endpoint.** When `LLM_FALLBACK_PROVIDER` is set, a model call the
   primary cannot serve (a transient failure, or its circuit is open) goes to the fallback
   (another provider, or the same provider on another endpoint), which has a breaker of its
   own. The audit entry's model usage names the provider and model that answered. A
   `PermanentError` from the primary is not failed over: the request itself is the problem.

A model call therefore goes: activity attempt, primary breaker `llm`, primary provider; on a
transient failure or an open circuit, breaker `llm_fallback`, fallback provider; if both fail,
the activity fails with a `TransientError` and Temporal tries again after the next wait.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `RETRY_INITIAL_SECONDS` | 2 | Wait before the first retry |
| `RETRY_BACKOFF_COEFFICIENT` | 2 | Each wait is this many times the previous one (at least 1) |
| `RETRY_MAX_INTERVAL_SECONDS` | 300 | Longest single wait (at least the initial wait) |
| `RETRY_MAX_ATTEMPTS` | 8 | Attempts in total, the first one included (at least 1) |
| `CIRCUIT_FAILURE_THRESHOLD` | 5 | Failures in a row that open a circuit |
| `CIRCUIT_RESET_SECONDS` | 60 | How long an open circuit refuses calls before a trial |
| (derived) trial timeout | 2 x reset, at least 120 s | A trial holding its lease longer than this is presumed crashed; the next caller takes over |
| `LLM_FALLBACK_PROVIDER` | empty (no failover) | `anthropic`, `openai` or `azure_openai` |
| `LLM_FALLBACK_MODEL` | empty | Model (or Azure deployment) of the fallback |
| `LLM_FALLBACK_API_KEY` | empty | Key for the fallback; empty = the provider's usual key variable |
| `LLM_FALLBACK_ENDPOINT` | empty | Endpoint for the fallback; empty = the provider's usual endpoint variable |

With the defaults the waits between attempts are 2, 4, 8, 16, 32, 64 and 128 seconds
(`retry_schedule(settings)`): eight attempts spread over about four minutes. An invalid
value (zero, negative, not finite, a coefficient below 1, a maximum below the initial wait)
stops the worker at start-up with an error naming the variable. A misconfigured fallback
(unknown provider, missing key or model) also fails at start-up, not at the first outage.

## What counts as a failure

| The guarded call ends with | Counts as | Why |
|---|---|---|
| a result | success | |
| `PermanentError` | success, and the error propagates | The service answered; the request was the problem |
| `TransientError`, `TimeoutError`, `ConnectionError` | failure, and the error propagates | The service did not answer usefully. Adapters map SDK errors to `TransientError`; the two built-ins are what escapes from socket and `asyncio` timeouts |
| cancellation (`asyncio.CancelledError`) | nothing | Says nothing about the service. A cancelled trial gives its lease back |
| any other exception | nothing, and it propagates | A bug, not evidence about the service. A trial gives its lease back |

When the breaker's own database cannot be reached before a call, the call is not made and
the activity fails with a `TransientError` (the worker can do no useful work without its
database anyway). When it fails while recording the result of a call already made, the
call's own result or error is returned unchanged and a warning is logged.

## Cases

Each row is a test; the test function's name starts with the row's number. Rows 1 to 15 and
22 to 30 run against both the in-memory store and the PostgreSQL store (one parametrised
fixture, `tests/unit/resilience/test_breaker_cases.py`); rows 16 to 21 run against a real
PostgreSQL (`tests/integration/resilience/test_postgres_breakers.py`). Threshold 3, reset
60 s, trial timeout 120 s unless the row says otherwise.

| # | Case | Starting state | Event | Expected state and outcome |
|---|---|---|---|---|
| 1 | Success while closed | closed, 0 failures | call succeeds | closed, 0 failures; result returned |
| 2 | Failures below the threshold | closed, 0 failures | 2 failures, a success, 2 failures | closed; count 1, 2, then 0 after the success, then 1, 2 |
| 3 | The failure that reaches the threshold | closed, 2 failures | third failure | open, `opened_at` = now; the next call is refused with `CircuitOpenError` and the service is not called |
| 4 | Open, 1 ms before the reset time | open since T | call at T + 60 s - 1 ms | refused, `retry_after_seconds` = 0.001, still open |
| 5 | Open, at and after the reset time | open since T | call at T + 60 s (and at T + 90 s) | half-open; this caller is admitted as the trial |
| 6 | Trial succeeds | half-open, trial in flight | trial succeeds | closed, 0 failures; the next calls flow |
| 7 | Trial fails | half-open, trial in flight | trial fails at time F | open, `opened_at` = F: refused until F + 60 s |
| 8 | Second caller during the trial | half-open, trial in flight | another call | refused; the service is not called |
| 9 | Trial cancelled | half-open, trial in flight | the trial is cancelled | lease given back, still half-open; the next caller becomes the trial |
| 10 | Trial holder crashed | half-open, lease taken at L | call at L + 120 s | admitted as the new trial (lease taken over) |
| 11 | `PermanentError` from the service | closed, 2 failures | call raises `PermanentError` (any number of times) | error propagates unchanged; counts as success: closed, 0 failures |
| 12 | Late result from a call admitted before the circuit opened | closed; call A in flight; other failures open the circuit | A then fails, or succeeds | no change: still open, same count, `opened_at` unchanged |
| 13 | State-change callback | closed | open, half-open, close the circuit | `on_change` called once per transition, in order; a raising `on_change` does not break the call |
| 14 | Breaker database unavailable or broken | any | call | `TransientError`; the service is not called |
| 15 | Unknown breaker name | no row | call | admitted as closed; the row is created, closed with 0 failures |
| 16 | Shared state between workers | two pools (two workers), closed | threshold failures through worker 1 | worker 2's next call is refused without calling the service |
| 17 | Survives a restart | open since T | pool closed, new pool and breaker, call at T + 20 s | still open, refused with 40 s left: the reset counts from the original opening |
| 18 | Exactly one trial under concurrency | half-open with no lease, or open past the reset time | 50 concurrent admits on separate connections, 30 rounds | exactly one admitted, as the trial, in every round |
| 19 | Concurrent failures at the threshold | closed, 0 failures | 20 concurrent failures from separate connections | opened exactly once; count = threshold; later failures ignored |
| 20 | Memory store and PostgreSQL store agree | fresh breaker | random sequences of admits, results, releases and clock steps (Hypothesis) | same admissions, same states, same snapshot |
| 21 | Migration | empty schema, then migrated | apply `0003_circuit_breakers.sql` with the others, then again | no error; the table exists once |
| 22 | `TimeoutError` or `ConnectionError` from the service | closed, 2 failures | call raises one | counted as a failure: open; the error propagates unchanged |
| 23 | Any other exception (a bug) | closed with 2 failures, or half-open with a trial | call raises `ValueError` | nothing counted; a trial gives its lease back; the error propagates |
| 24 | Ordinary call cancelled | closed, 2 failures | call cancelled | nothing reported: closed, 2 failures |
| 25 | Trial cancelled again while giving its lease back | half-open, trial in flight | cancelled twice, the second time during the release | the release still completes; the next caller becomes the trial |
| 26 | Stale trial cancelled after its lease was taken over | half-open; trial A's lease taken over by trial B | A is cancelled | B keeps the lease: a third caller is refused |
| 27 | Late trial result | half-open; trial A's lease taken over by B; B succeeds (closed) | A then fails | ignored: closed, 0 failures |
| 28 | Breaker database fails while recording a result | closed | call succeeds, or fails, then the record fails | the call's own result, or its own error, is returned unchanged; a warning is logged |
| 29 | Refusal message | open | call refused | message names the dependency and the seconds until the next trial, nothing else |
| 30 | Naive timestamps | any | a store operation with a naive time; a clock returning naive times | store: `PermanentError`; breaker: `ValueError` before the store is asked |

Also tested: a Hypothesis state machine (`test_breaker_state_machine.py`) runs random
interleavings of calls, results, cancellations and clock steps and checks that no call is
admitted while the circuit is open before its reset time and that two trials never hold a
lease at once; the guarded ports and the failover client (`test_guarded_ports.py`,
`test_failover.py`); the retry policy (`test_retry_policy.py`).

## Seeing and changing the breaker state

The state is the table `circuit_breakers` in the application database:

```sql
SELECT name, state, consecutive_failures, opened_at, trial_started_at, updated_at
FROM circuit_breakers ORDER BY name;
```

`state` is `closed`, `open` or `half_open`; `opened_at` is when the circuit last opened;
`trial_started_at` is set while a trial call holds the lease. A breaker without a row is
closed. Every worker logs a line when it sees a breaker change state. To close a circuit by
hand once the service is known to be back:

```sql
UPDATE circuit_breakers
SET state = 'closed', consecutive_failures = 0, opened_at = NULL, trial_started_at = NULL,
    updated_at = now()
WHERE name = 'llm';
```
