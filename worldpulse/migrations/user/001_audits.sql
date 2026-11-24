-- M2: the user's verdict on sampled judgments (docs/IMPLEMENTATION_PLAN_M2_PLUS.md section 7.3).
-- Labelled data, like corrections. A changed verdict is a new row; the latest one counts.
CREATE TABLE audits (
    id          INTEGER PRIMARY KEY,
    user_id     TEXT NOT NULL DEFAULT 'me',
    kind        TEXT NOT NULL CHECK (kind IN ('link', 'thread', 'state_point', 'candidate_link', 'missed_story')),
    target_id   INTEGER NOT NULL,
    verdict     TEXT NOT NULL CHECK (verdict IN ('right', 'wrong', 'hollow', 'unsure')),
    note        TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX audits_target ON audits (kind, target_id);

CREATE TRIGGER audits_no_update BEFORE UPDATE ON audits
BEGIN SELECT RAISE(ABORT, 'audits are append-only; record a new verdict instead'); END;
CREATE TRIGGER audits_no_delete BEFORE DELETE ON audits
BEGIN SELECT RAISE(ABORT, 'audits are append-only'); END;
