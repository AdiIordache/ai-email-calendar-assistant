-- One row per automatic reply, so that the daily limit per sender can count them. ``key`` names
-- the reply (the message it answers): a repeated step counts once. The addresses are lower-cased.
-- This replaces auto_replies, which only knew the latest reply and is no longer read or written.

CREATE TABLE IF NOT EXISTS auto_reply_log (
    key     text PRIMARY KEY,
    address text NOT NULL,
    sent_at timestamptz NOT NULL
);

CREATE INDEX IF NOT EXISTS auto_reply_log_address_idx ON auto_reply_log (address, sent_at DESC);

INSERT INTO auto_reply_log (key, address, sent_at)
SELECT 'before 0006: ' || address, address, last_at FROM auto_replies
ON CONFLICT (key) DO NOTHING;
