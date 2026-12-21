-- Development-only model provider: requests wait here for a person or another agent to answer.
-- The id is the SHA-256 of the canonical request JSON, so a retried activity finds its own row.

CREATE TABLE IF NOT EXISTS llm_bridge_requests (
    id          text PRIMARY KEY,
    purpose     text NOT NULL,
    schema_name text NOT NULL,
    request     jsonb NOT NULL,
    status      text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'answered')),
    response    jsonb,
    error       text,
    model       text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    answered_at timestamptz
);

CREATE INDEX IF NOT EXISTS llm_bridge_requests_status_created_idx
    ON llm_bridge_requests (status, created_at);
