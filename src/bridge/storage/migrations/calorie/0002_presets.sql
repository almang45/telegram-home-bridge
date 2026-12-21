-- rollback-safe: constraints on the new table only; the previous release never writes presets
-- and never deletes users.
-- A user's saved menu: a copy of a meal's items and totals, logged again by /eat without a model call.
CREATE TABLE presets (
    telegram_id INTEGER NOT NULL REFERENCES users (telegram_id),
    name TEXT NOT NULL,
    items TEXT NOT NULL CHECK (json_valid(items)),
    assumptions TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(assumptions)),
    total_kcal REAL NOT NULL CHECK (total_kcal >= 0),
    protein_g REAL NOT NULL CHECK (protein_g >= 0),
    carbs_g REAL NOT NULL CHECK (carbs_g >= 0),
    fat_g REAL NOT NULL CHECK (fat_g >= 0),
    confidence REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    created_at TEXT NOT NULL,
    PRIMARY KEY (telegram_id, name)
);

-- /undo and replies look meals up by their bot message within a chat.
CREATE INDEX meals_chat_bot_message ON meals (chat_id, bot_message_id);
