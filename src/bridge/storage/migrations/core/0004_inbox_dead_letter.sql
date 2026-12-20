-- Rows that cannot be parsed are kept for inspection but no longer replayed.
ALTER TABLE inbox ADD COLUMN failed_at TEXT;
