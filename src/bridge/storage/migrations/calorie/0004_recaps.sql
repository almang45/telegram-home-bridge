-- Days whose recap reached the chat: a restart never sends one twice, a missed one goes out once.
CREATE TABLE recaps (
    -- Local date in the group's time zone, YYYY-MM-DD.
    day TEXT PRIMARY KEY,
    sent_at TEXT NOT NULL
);
