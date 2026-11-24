-- Every verdict of the verifier on a model-written point, including those that kept a point out.
CREATE TABLE point_checks (
    id          INTEGER PRIMARY KEY,
    thread_id   INTEGER NOT NULL REFERENCES threads(id),
    text        TEXT NOT NULL,
    round       INTEGER NOT NULL CHECK (round IN (1, 2)),   -- 2: after the writer was shown the fault
    verdict     TEXT NOT NULL CHECK (verdict IN ('supported', 'overstated', 'unsupported', 'none')),
    problem     TEXT,
    outcome     TEXT NOT NULL CHECK (outcome IN ('written', 'sent back', 'left out')),
    verifier    TEXT NOT NULL,
    run_id      INTEGER NOT NULL REFERENCES runs(id),
    recorded_at TEXT NOT NULL
);
CREATE INDEX point_checks_thread ON point_checks (thread_id);
CREATE TRIGGER point_checks_no_update BEFORE UPDATE ON point_checks
BEGIN SELECT RAISE(ABORT, 'point_checks are append-only'); END;
CREATE TRIGGER point_checks_no_delete BEFORE DELETE ON point_checks
BEGIN SELECT RAISE(ABORT, 'point_checks are append-only'); END;
