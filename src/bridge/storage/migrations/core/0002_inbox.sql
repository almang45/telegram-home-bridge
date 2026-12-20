-- Updates are stored here before the offset confirms them to Telegram, so a crash loses nothing.
CREATE TABLE inbox (
    update_id INTEGER PRIMARY KEY,
    payload TEXT NOT NULL
);

CREATE INDEX processed_updates_processed_at ON processed_updates (processed_at);
