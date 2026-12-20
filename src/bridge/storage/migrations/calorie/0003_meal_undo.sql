-- The /undo message that deleted a meal, so a replay of that /undo answers from it
-- instead of deleting the next meal.
ALTER TABLE meals ADD COLUMN undone_by_message_id INTEGER;
