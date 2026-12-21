-- Application store (DESIGN.md section 5.3). Applied by assistant.store.migrate.

-- Small named values, such as the Gmail history cursor.
CREATE TABLE kv (
    key   text PRIMARY KEY,
    value text NOT NULL
);

-- Every Gmail message ever routed to a run; outlives Temporal's workflow-id retention.
CREATE TABLE processed_messages (
    message_id    text PRIMARY KEY,
    first_seen_at timestamptz NOT NULL DEFAULT now()
);

-- One row per side effect: intent when the row is created, outcome when it is completed.
CREATE TABLE ledger (
    key          text PRIMARY KEY,
    kind         text NOT NULL,
    result       jsonb,
    started_at   timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    CONSTRAINT ledger_result_iff_completed CHECK ((result IS NULL) = (completed_at IS NULL))
);

-- Approval requests. Each value lives in one place: these columns hold their fields,
-- payload holds the rest of the request. "C" collation gives a byte-order tie-break.
CREATE TABLE approvals (
    request_id         text COLLATE "C" PRIMARY KEY,
    token              text NOT NULL UNIQUE,
    message_id         text NOT NULL,
    workflow_id        text NOT NULL,
    approval_thread_id text,
    status             text NOT NULL
        CONSTRAINT approvals_status_known
        CHECK (status IN ('pending', 'approved', 'rejected', 'expired')),
    payload            jsonb NOT NULL,
    created_at         timestamptz NOT NULL,
    expires_at         timestamptz NOT NULL,
    decided_at         timestamptz
);

CREATE INDEX approvals_thread_newest_idx
    ON approvals (approval_thread_id, created_at DESC, request_id DESC);

CREATE INDEX approvals_newest_idx ON approvals (created_at DESC, request_id DESC);

-- One audit entry per message; the columns hold their fields, payload the rest.
CREATE TABLE audit (
    message_id  text COLLATE "C" PRIMARY KEY,
    payload     jsonb NOT NULL,
    outcome     text NOT NULL,
    received_at timestamptz NOT NULL,
    updated_at  timestamptz NOT NULL
);

CREATE INDEX audit_newest_idx ON audit (updated_at DESC, message_id DESC);

-- When each address (lower-cased) last received an automatic reply.
CREATE TABLE auto_replies (
    address text PRIMARY KEY,
    last_at timestamptz NOT NULL
);
