-- Needs 0001: fails if the files are applied out of order.
ALTER TABLE widgets ADD COLUMN name text NOT NULL DEFAULT '';
