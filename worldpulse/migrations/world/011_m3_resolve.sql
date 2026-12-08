-- M3-4 resolve (plan 8.5): every pairing of an event with a claim or expectation that the resolver
-- judged, including "unrelated", so a pair is asked again only when the event gains sources; and
-- when the deciding evidence was first fetched, so a forecast given after its evidence existed
-- is not scored (invariant 15).

ALTER TABLE outcomes ADD COLUMN evidence_at TEXT;   -- earliest fetch of the evidence shown; NULL when code decided

CREATE TABLE resolution_checks (
    id            INTEGER PRIMARY KEY,
    event_id      INTEGER NOT NULL REFERENCES events(id),
    target_kind   TEXT NOT NULL CHECK (target_kind IN ('claim', 'expectation')),
    target_id     INTEGER NOT NULL,
    through_item  INTEGER NOT NULL,     -- the event's highest raw item id when it was judged
    outcome       TEXT NOT NULL CHECK (outcome IN ('confirmed', 'denied', 'met', 'missed', 'unrelated')),
    reason        TEXT NOT NULL,
    run_id        INTEGER NOT NULL REFERENCES runs(id),
    recorded_at   TEXT NOT NULL,
    UNIQUE (event_id, target_kind, target_id, through_item)
);
CREATE INDEX resolution_checks_target ON resolution_checks (target_kind, target_id);
CREATE TRIGGER resolution_checks_no_update BEFORE UPDATE ON resolution_checks
BEGIN SELECT RAISE(ABORT, 'invariant 14: resolution checks are append-only'); END;
CREATE TRIGGER resolution_checks_no_delete BEFORE DELETE ON resolution_checks
BEGIN SELECT RAISE(ABORT, 'invariant 14: resolution checks are append-only'); END;

-- Outcome 1: confirmed, met, true. 0: denied, missed, false, and the timeouts (closed, expired;
-- by_code marks them so they can be left out for comparison). NULL: open, withdrawn, void.
-- scored: the outcome counts toward calibration only when code decided it or its evidence was
-- first fetched after the probability was given.
DROP VIEW scored_forecasts;
CREATE VIEW scored_forecasts AS
SELECT f.id, f.target_kind, f.target_id, f.probability, f.series_id, f.arm, f.blind, f.run_id,
       f.recorded_at AS committed_at,
       (SELECT COUNT(*) FROM forecasts g WHERE g.target_kind = f.target_kind AND g.target_id = f.target_id
          AND g.arm = f.arm AND g.id < f.id) = 0 AS is_commitment,
       o.status AS outcome_status, o.recorded_at AS resolved_at, o.by_code, o.evidence_at,
       CASE WHEN o.status IN ('confirmed', 'met', 'true') THEN 1
            WHEN o.status IN ('denied', 'missed', 'false', 'closed', 'expired') THEN 0 END AS outcome,
       CASE WHEN o.status IN ('confirmed', 'met', 'true', 'denied', 'missed', 'false', 'closed', 'expired')
             AND (o.by_code = 1 OR o.evidence_at > f.recorded_at) THEN 1 ELSE 0 END AS scored
FROM forecasts f
LEFT JOIN outcomes o ON o.id = (SELECT MAX(id) FROM outcomes x WHERE x.target_kind = f.target_kind
                                 AND x.target_id = f.target_id);
