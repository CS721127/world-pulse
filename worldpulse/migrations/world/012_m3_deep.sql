-- M3-6 deep path (plan 8.2, 8.5): every thread the deep path took, what it decided, and the queued
-- events it covered, so an item leaves the queue once and what waits carries over.

CREATE TABLE deep_reviews (
    id           INTEGER PRIMARY KEY,
    thread_id    INTEGER NOT NULL REFERENCES threads(id),
    decision     TEXT NOT NULL CHECK (decision IN ('change', 'no_change')),
    version_id   INTEGER REFERENCES thread_versions(id),   -- the version written, for 'change'
    rationale    TEXT,
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    recorded_at  TEXT NOT NULL,
    CHECK ((decision = 'change') = (version_id IS NOT NULL))
);
CREATE TABLE deep_review_events (
    review_id    INTEGER NOT NULL REFERENCES deep_reviews(id),
    event_id     INTEGER NOT NULL REFERENCES events(id),
    thread_id    INTEGER NOT NULL REFERENCES threads(id),
    reason       TEXT NOT NULL CHECK (reason IN ('surprise', 'claim', 'several_threads')),
    UNIQUE (event_id, thread_id)
);
CREATE TRIGGER deep_reviews_no_update BEFORE UPDATE ON deep_reviews
BEGIN SELECT RAISE(ABORT, 'deep reviews are append-only'); END;
CREATE TRIGGER deep_reviews_no_delete BEFORE DELETE ON deep_reviews
BEGIN SELECT RAISE(ABORT, 'deep reviews are append-only'); END;
CREATE TRIGGER deep_review_events_no_update BEFORE UPDATE ON deep_review_events
BEGIN SELECT RAISE(ABORT, 'deep review events are append-only'); END;
CREATE TRIGGER deep_review_events_no_delete BEFORE DELETE ON deep_review_events
BEGIN SELECT RAISE(ABORT, 'deep review events are append-only'); END;
