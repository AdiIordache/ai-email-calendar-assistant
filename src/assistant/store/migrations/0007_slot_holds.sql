-- The time proposed for a meeting, from its decision until its approval request is saved, so
-- that two requests handled together are not offered the same time. A hold ends by itself.

CREATE TABLE IF NOT EXISTS slot_holds (
    message_id text COLLATE "C" PRIMARY KEY,
    start_at   timestamptz NOT NULL,
    end_at     timestamptz NOT NULL,
    held_until timestamptz NOT NULL
);

CREATE INDEX IF NOT EXISTS approvals_message_idx ON approvals (message_id);
