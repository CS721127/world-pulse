-- user.db: everything that belongs to a person, kept apart from the world model
-- so several users could later share one world.db.

CREATE TABLE IF NOT EXISTS visits (
    id              INTEGER PRIMARY KEY,
    user_id         TEXT NOT NULL DEFAULT 'me',
    visited_at      TEXT NOT NULL,
    last_change_id  INTEGER NOT NULL     -- change_log cursor at the time of the visit
);

-- Human corrections never overwrite the AI's judgment in world.db; they are
-- recorded here and double as labelled evaluation data.
CREATE TABLE IF NOT EXISTS corrections (
    id           INTEGER PRIMARY KEY,
    user_id      TEXT NOT NULL DEFAULT 'me',
    target_type  TEXT NOT NULL,          -- topic | thread | event | missing
    target_id    INTEGER,                -- NULL when target_type = 'missing' (a story the system did not capture)
    url          TEXT,                   -- optional link for a missed story
    note         TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    resolved_at  TEXT
);
