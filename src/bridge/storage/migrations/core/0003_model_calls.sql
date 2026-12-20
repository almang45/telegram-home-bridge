CREATE TABLE model_calls (
    group_name TEXT NOT NULL,
    day TEXT NOT NULL,
    calls INTEGER NOT NULL,
    PRIMARY KEY (group_name, day)
);
