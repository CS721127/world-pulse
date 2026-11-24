-- M2-6: every look the state stage takes at a thread, including "no change", so the same
-- new events are not offered again and the share of no-change answers can be measured.
CREATE TABLE state_reviews (
    id           INTEGER PRIMARY KEY,
    thread_id    INTEGER NOT NULL REFERENCES threads(id),
    decision     TEXT NOT NULL CHECK (decision IN ('change', 'no_change')),
    version_id   INTEGER REFERENCES thread_versions(id),   -- the version written, when decision = 'change'
    new_events   TEXT NOT NULL,                             -- JSON list of the event ids the review covered
    note         TEXT,
    hollow_lint  TEXT,                                      -- JSON list of point numbers the lint flagged (warning only)
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    recorded_at  TEXT NOT NULL
);
CREATE INDEX state_reviews_thread ON state_reviews (thread_id);

CREATE TRIGGER state_reviews_no_update BEFORE UPDATE ON state_reviews
BEGIN SELECT RAISE(ABORT, 'state_reviews are append-only'); END;
CREATE TRIGGER state_reviews_no_delete BEFORE DELETE ON state_reviews
BEGIN SELECT RAISE(ABORT, 'state_reviews are append-only'); END;
