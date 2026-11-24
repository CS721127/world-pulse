-- Every group discovery proposed as a thread, with the judge's answer: kept for audit, and so a
-- refused proposal can be counted.
CREATE TABLE discovery_judgments (
    id          INTEGER PRIMARY KEY,
    events      TEXT NOT NULL,          -- JSON: the events proposed as members
    title       TEXT NOT NULL,          -- the proposer's title
    outcome     TEXT NOT NULL CHECK (outcome IN ('created', 'refused', 'unsupported')),
    thread_id   INTEGER REFERENCES threads(id),
    answer      TEXT NOT NULL,          -- JSON: the judge's answer, or the checker's findings
    judge       TEXT NOT NULL,
    run_id      INTEGER NOT NULL REFERENCES runs(id),
    recorded_at TEXT NOT NULL
);
CREATE TRIGGER discovery_judgments_no_update BEFORE UPDATE ON discovery_judgments
BEGIN SELECT RAISE(ABORT, 'discovery_judgments are append-only'); END;
CREATE TRIGGER discovery_judgments_no_delete BEFORE DELETE ON discovery_judgments
BEGIN SELECT RAISE(ABORT, 'discovery_judgments are append-only'); END;
