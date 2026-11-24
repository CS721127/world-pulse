-- M2-4: a thread's scope note, "what belongs here and what does not", read by the
-- assign prompt on the thread's card (EARLIER JUDGMENT section). It is an AI judgment
-- about the thread, so it is versioned like thread state: a new note supersedes the
-- current one, nothing is rewritten or deleted. `relation` is the formal relation an
-- event attached to the thread normally has (company | product | research_line |
-- policy_process); store.py checks the values.
CREATE TABLE thread_scopes (
    id            INTEGER PRIMARY KEY,
    thread_id     INTEGER NOT NULL REFERENCES threads(id),
    note          TEXT NOT NULL,
    relation      TEXT,
    run_id        INTEGER NOT NULL REFERENCES runs(id),
    recorded_at   TEXT NOT NULL,
    superseded_at TEXT
);
CREATE UNIQUE INDEX thread_scopes_current ON thread_scopes (thread_id) WHERE superseded_at IS NULL;

CREATE TRIGGER thread_scopes_no_rewrite
BEFORE UPDATE OF thread_id, note, relation, run_id, recorded_at ON thread_scopes
BEGIN SELECT RAISE(ABORT, 'thread_scopes rows are append-only; write a new version'); END;
CREATE TRIGGER thread_scopes_supersede_once
BEFORE UPDATE OF superseded_at ON thread_scopes WHEN OLD.superseded_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'a superseded scope note stays superseded'); END;
CREATE TRIGGER thread_scopes_no_delete BEFORE DELETE ON thread_scopes
BEGIN SELECT RAISE(ABORT, 'thread_scopes rows are append-only'); END;
