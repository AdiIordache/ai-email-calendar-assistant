-- Why a circuit opened, in a few words of our own (never provider text), so that a step which
-- only meets the open circuit, and the dashboard, can say it. NULL while closed.

ALTER TABLE circuit_breakers ADD COLUMN IF NOT EXISTS open_reason text;
