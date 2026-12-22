-- One row per notification to the manager about an urgent email, so that the daily limit per
-- sender can count them. ``key`` is the message it is about: a repeated step counts once. The
-- addresses are lower-cased. Kept apart from auto_reply_log: each has a limit of its own.

CREATE TABLE IF NOT EXISTS notice_log (
    key     text PRIMARY KEY,
    address text NOT NULL,
    sent_at timestamptz NOT NULL
);

CREATE INDEX IF NOT EXISTS notice_log_address_idx ON notice_log (address, sent_at DESC);
