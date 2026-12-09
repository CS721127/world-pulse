-- M3-11 asking: each question, what was retrieved, the answer and its citations. In user.db only:
-- a question says what the user wants to know, so it never enters world.db.
CREATE TABLE questions (
    id              INTEGER PRIMARY KEY,
    user_id         TEXT NOT NULL DEFAULT 'me',
    question        TEXT NOT NULL,
    retrieved       TEXT NOT NULL,      -- JSON: threads, narratives, events with their scores
    answer          TEXT NOT NULL,      -- JSON: reported, ai_view, not_held
    citations       TEXT NOT NULL,      -- JSON: events, threads
    held            INTEGER NOT NULL CHECK (held IN (0, 1)),
    model           TEXT NOT NULL,      -- '' when nothing was retrieved and no model was called
    prompt_version  TEXT NOT NULL,
    created_at      TEXT NOT NULL
);
CREATE TRIGGER questions_no_update BEFORE UPDATE ON questions
BEGIN SELECT RAISE(ABORT, 'questions are append-only'); END;
