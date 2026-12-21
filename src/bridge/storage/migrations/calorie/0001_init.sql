-- rollback-safe: the first schema; no older release runs on it.
CREATE TABLE users (
    telegram_id INTEGER PRIMARY KEY,
    name TEXT,
    daily_target_kcal INTEGER NOT NULL CHECK (daily_target_kcal > 0),
    tz TEXT NOT NULL
);

-- eaten_at and created_at are UTC ISO-8601 with a fixed format, so text order is time order.
CREATE TABLE meals (
    id INTEGER PRIMARY KEY,
    telegram_id INTEGER NOT NULL REFERENCES users (telegram_id),
    -- Telegram message ids are unique per chat only, and a supergroup migration changes the chat.
    chat_id INTEGER NOT NULL,
    eaten_at TEXT NOT NULL,
    items TEXT NOT NULL CHECK (json_valid(items)),
    -- Kept with the meal so a reply can be rendered again without another model call.
    assumptions TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(assumptions)),
    total_kcal REAL NOT NULL CHECK (total_kcal >= 0),
    protein_g REAL NOT NULL CHECK (protein_g >= 0),
    carbs_g REAL NOT NULL CHECK (carbs_g >= 0),
    fat_g REAL NOT NULL CHECK (fat_g >= 0),
    confidence REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    photo_file_id TEXT,
    source_message_id INTEGER NOT NULL,
    bot_message_id INTEGER,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'confirmed', 'deleted')),
    created_at TEXT NOT NULL,
    UNIQUE (chat_id, source_message_id)
);

CREATE INDEX meals_user_eaten_at ON meals (telegram_id, eaten_at);
CREATE INDEX meals_status_created_at ON meals (status, created_at);
