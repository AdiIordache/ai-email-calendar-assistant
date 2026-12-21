-- Circuit breakers (docs/resilience.md): one row per guarded dependency, shared by every
-- worker process and kept across restarts. The times come from the workers' clocks, never
-- from now(), so the breaker logic is the same in PostgreSQL and in memory.

CREATE TABLE IF NOT EXISTS circuit_breakers (
    name                 text PRIMARY KEY,
    state                text NOT NULL
        CONSTRAINT circuit_breakers_state_known
        CHECK (state IN ('closed', 'open', 'half_open')),
    consecutive_failures integer NOT NULL DEFAULT 0
        CONSTRAINT circuit_breakers_failures_not_negative CHECK (consecutive_failures >= 0),
    opened_at            timestamptz,
    trial_started_at     timestamptz,
    updated_at           timestamptz NOT NULL,
    -- An open or half-open circuit knows when it opened; only a half-open one has a trial.
    CONSTRAINT circuit_breakers_open_since CHECK (state = 'closed' OR opened_at IS NOT NULL),
    CONSTRAINT circuit_breakers_trial_when_half_open
        CHECK (state = 'half_open' OR trial_started_at IS NULL)
);
