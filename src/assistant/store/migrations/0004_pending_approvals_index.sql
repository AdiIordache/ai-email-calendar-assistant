-- The dashboard and the poller list the pending requests, a handful among every request ever
-- made. A partial index keeps that list as cheap as it is short, already in listing order.

CREATE INDEX IF NOT EXISTS approvals_pending_newest_idx
    ON approvals (created_at DESC, request_id DESC)
    WHERE status = 'pending';
