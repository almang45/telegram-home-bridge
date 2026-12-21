-- rollback-safe: the DEFAULT, which the previous release's inserts get, passes the CHECK.
-- Values a meal had before each correction, oldest first, so a correction never loses data.
ALTER TABLE meals ADD COLUMN history TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(history));
