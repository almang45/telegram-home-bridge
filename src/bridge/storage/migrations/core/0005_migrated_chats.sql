-- Supergroups upgraded from a configured group: never left, even across restarts.
CREATE TABLE migrated_chats (
    new_chat_id INTEGER PRIMARY KEY,
    old_chat_id INTEGER NOT NULL
);
