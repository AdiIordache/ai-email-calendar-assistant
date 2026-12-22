-- The report asks which emails have a run but no audit entry yet. The ledger holds every side
-- effect ever made; this index holds only its rows about a started run, by their time.

CREATE INDEX IF NOT EXISTS ledger_started_runs_idx
    ON ledger (started_at)
    WHERE kind = 'route' AND result->>'kind' = 'started';
