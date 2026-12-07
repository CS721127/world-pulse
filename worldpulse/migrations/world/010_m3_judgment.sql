-- M3-2 (plan 8.4, invariants 14-19): claims, expectations, predictions, their probabilities and
-- outcomes, surprise marks, market questions, patterns and record digests.
--
-- Statements are fixed when written. What happens to them later (confirmed, met, withdrawn...) is a
-- new row in `outcomes`, and every probability is a new row in `forecasts`: nothing scored is ever
-- updated or deleted (invariant 14). Store.py enforces the rest; the triggers back it up.

-- One per unverified live event: the unconfirmed statement it carries.
CREATE TABLE claims (
    id           INTEGER PRIMARY KEY,
    event_id     INTEGER NOT NULL UNIQUE REFERENCES events(id),
    statement    TEXT NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('launch_or_leak', 'funding_or_acquisition', 'policy', 'other')),
    named_date   TEXT,                -- a date the claim itself names, or NULL
    criteria     TEXT NOT NULL,
    close_after  TEXT NOT NULL,       -- computed by code from kind and named_date
    origins      INTEGER NOT NULL CHECK (origins >= 1),   -- independent origins when first seen
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    recorded_at  TEXT NOT NULL
);

-- One checkable statement about a thread's next step (the scored form of expected_next).
CREATE TABLE expectations (
    id           INTEGER PRIMARY KEY,
    thread_id    INTEGER NOT NULL REFERENCES threads(id),
    version_id   INTEGER REFERENCES thread_versions(id),  -- the version current when it was written
    statement    TEXT NOT NULL,
    due          TEXT NOT NULL,
    criteria     TEXT NOT NULL,
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    recorded_at  TEXT NOT NULL
);
CREATE INDEX expectations_thread ON expectations (thread_id);

-- Market questions fetched by code (M3-7).
CREATE TABLE market_questions (
    id           INTEGER PRIMARY KEY,
    source       TEXT NOT NULL,
    external_id  TEXT NOT NULL,
    question     TEXT NOT NULL,
    url          TEXT,
    close_at     TEXT NOT NULL,
    matched      TEXT NOT NULL,       -- JSON: entities or topics it matched
    recorded_at  TEXT NOT NULL,
    UNIQUE (source, external_id)
);

-- A forecast not tied to one thread's next step: a direction in a topic, or a market question.
CREATE TABLE predictions (
    id           INTEGER PRIMARY KEY,
    kind         TEXT NOT NULL CHECK (kind IN ('direction', 'market')),
    topic_id     INTEGER REFERENCES topics(id),
    market_question_id INTEGER UNIQUE REFERENCES market_questions(id),
    statement    TEXT NOT NULL,
    due          TEXT NOT NULL,
    criteria     TEXT NOT NULL,
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    recorded_at  TEXT NOT NULL,
    CHECK ((kind = 'market') = (market_question_id IS NOT NULL))
);

-- Every probability given to a claim, an expectation or a prediction. The first row per target and
-- arm is the commitment that calibration scores; later rows are revisions.
CREATE TABLE forecasts (
    id           INTEGER PRIMARY KEY,
    target_kind  TEXT NOT NULL CHECK (target_kind IN ('claim', 'expectation', 'prediction')),
    target_id    INTEGER NOT NULL,
    probability  REAL NOT NULL CHECK (probability >= 0.01 AND probability <= 0.99),
    rationale    TEXT,
    origins_seen INTEGER,             -- claims: independent origins when this probability was given
    market_price REAL,                -- market predictions: the price recorded after the blind probability
    blind        INTEGER NOT NULL DEFAULT 1,   -- 0 for a review that saw the market price
    series_id    INTEGER NOT NULL REFERENCES series(id),
    arm          TEXT NOT NULL CHECK (arm IN ('memory', 'no_memory')),
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    recorded_at  TEXT NOT NULL
);
CREATE INDEX forecasts_target ON forecasts (target_kind, target_id);

-- What became of a claim, an expectation or a prediction. Append-only; the latest row is the status.
-- A closed claim can reopen (a new 'open' row).
CREATE TABLE outcomes (
    id           INTEGER PRIMARY KEY,
    target_kind  TEXT NOT NULL CHECK (target_kind IN ('claim', 'expectation', 'prediction')),
    target_id    INTEGER NOT NULL,
    status       TEXT NOT NULL,
    reason       TEXT NOT NULL,
    event_id     INTEGER REFERENCES events(id),   -- the evidence, when an event decided it
    by_code      INTEGER NOT NULL DEFAULT 0,      -- 1 when code decided it (timeout, market API)
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    recorded_at  TEXT NOT NULL,
    CHECK ((target_kind = 'claim' AND status IN ('open', 'confirmed', 'denied', 'closed'))
        OR (target_kind = 'expectation' AND status IN ('open', 'met', 'missed', 'withdrawn', 'expired'))
        OR (target_kind = 'prediction' AND status IN ('open', 'true', 'false', 'void')))
);
CREATE INDEX outcomes_target ON outcomes (target_kind, target_id);

-- The comparison of a new event with a thread's expectations.
CREATE TABLE surprise_marks (
    id             INTEGER PRIMARY KEY,
    event_id       INTEGER NOT NULL REFERENCES events(id),
    thread_id      INTEGER NOT NULL REFERENCES threads(id),
    version_id     INTEGER NOT NULL REFERENCES thread_versions(id),   -- the version compared against
    mark           TEXT NOT NULL CHECK (mark IN ('expected', 'beyond', 'against', 'unanticipated')),
    expectation_id INTEGER REFERENCES expectations(id),
    reason         TEXT NOT NULL,
    after_gap      INTEGER NOT NULL DEFAULT 0,
    series_id      INTEGER NOT NULL REFERENCES series(id),
    run_id         INTEGER NOT NULL REFERENCES runs(id),
    recorded_at    TEXT NOT NULL,
    UNIQUE (event_id, thread_id),
    CHECK ((mark IN ('against', 'beyond')) = (expectation_id IS NOT NULL) OR mark = 'expected')
);

-- Filled in by code after the deep path: whether a mark forced a new thread version.
CREATE TABLE mark_outcomes (
    mark_id        INTEGER PRIMARY KEY REFERENCES surprise_marks(id),
    forced_change  INTEGER NOT NULL CHECK (forced_change IN (0, 1)),
    version_id     INTEGER REFERENCES thread_versions(id),
    run_id         INTEGER NOT NULL REFERENCES runs(id),
    recorded_at    TEXT NOT NULL
);

-- Patterns: a regularity in the AI's words, its versions, the cases for and against, and the
-- judgments where a pattern and a thread's history disagreed.
CREATE TABLE patterns (
    id           INTEGER PRIMARY KEY,
    recorded_at  TEXT NOT NULL,
    run_id       INTEGER NOT NULL REFERENCES runs(id)
);
CREATE TABLE pattern_versions (
    id           INTEGER PRIMARY KEY,
    pattern_id   INTEGER NOT NULL REFERENCES patterns(id),
    statement    TEXT NOT NULL,
    scope        TEXT NOT NULL,       -- JSON: topic, domain or kind of entity
    status       TEXT NOT NULL CHECK (status IN ('active', 'retired')),
    reason       TEXT,
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    recorded_at  TEXT NOT NULL,
    superseded_at TEXT
);
CREATE TABLE pattern_evidence (
    id           INTEGER PRIMARY KEY,
    pattern_id   INTEGER NOT NULL REFERENCES patterns(id),
    thread_id    INTEGER REFERENCES threads(id),
    event_id     INTEGER REFERENCES events(id),
    verdict      TEXT NOT NULL CHECK (verdict IN ('supports', 'contradicts')),
    note         TEXT,
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    recorded_at  TEXT NOT NULL,
    CHECK (thread_id IS NOT NULL OR event_id IS NOT NULL)
);
CREATE TABLE pattern_uses (
    id           INTEGER PRIMARY KEY,
    pattern_id   INTEGER NOT NULL REFERENCES patterns(id),
    forecast_id  INTEGER NOT NULL REFERENCES forecasts(id),
    pattern_said TEXT NOT NULL,
    history_said TEXT NOT NULL,
    chose        TEXT NOT NULL CHECK (chose IN ('pattern', 'history')),
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    recorded_at  TEXT NOT NULL
);

-- The AI's own record as given to the memory arm in a run: what it read is itself on record.
CREATE TABLE record_digests (
    id           INTEGER PRIMARY KEY,
    series_id    INTEGER NOT NULL REFERENCES series(id),
    text         TEXT NOT NULL,
    figures      TEXT NOT NULL,       -- JSON
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    recorded_at  TEXT NOT NULL
);

-- Invariant 14: scored judgments and their outcomes are never updated or deleted.
CREATE TRIGGER claims_no_update BEFORE UPDATE ON claims BEGIN SELECT RAISE(ABORT, 'invariant 14: claims are append-only'); END;
CREATE TRIGGER claims_no_delete BEFORE DELETE ON claims BEGIN SELECT RAISE(ABORT, 'invariant 14: claims are append-only'); END;
CREATE TRIGGER expectations_no_update BEFORE UPDATE ON expectations BEGIN SELECT RAISE(ABORT, 'invariant 14: expectations are append-only'); END;
CREATE TRIGGER expectations_no_delete BEFORE DELETE ON expectations BEGIN SELECT RAISE(ABORT, 'invariant 14: expectations are append-only'); END;
CREATE TRIGGER predictions_no_update BEFORE UPDATE ON predictions BEGIN SELECT RAISE(ABORT, 'invariant 14: predictions are append-only'); END;
CREATE TRIGGER predictions_no_delete BEFORE DELETE ON predictions BEGIN SELECT RAISE(ABORT, 'invariant 14: predictions are append-only'); END;
CREATE TRIGGER forecasts_no_update BEFORE UPDATE ON forecasts BEGIN SELECT RAISE(ABORT, 'invariant 14: forecasts are append-only'); END;
CREATE TRIGGER forecasts_no_delete BEFORE DELETE ON forecasts BEGIN SELECT RAISE(ABORT, 'invariant 14: forecasts are append-only'); END;
CREATE TRIGGER outcomes_no_update BEFORE UPDATE ON outcomes BEGIN SELECT RAISE(ABORT, 'invariant 14: outcomes are append-only'); END;
CREATE TRIGGER outcomes_no_delete BEFORE DELETE ON outcomes BEGIN SELECT RAISE(ABORT, 'invariant 14: outcomes are append-only'); END;
CREATE TRIGGER surprise_marks_no_update BEFORE UPDATE ON surprise_marks BEGIN SELECT RAISE(ABORT, 'invariant 14: surprise marks are append-only'); END;
CREATE TRIGGER surprise_marks_no_delete BEFORE DELETE ON surprise_marks BEGIN SELECT RAISE(ABORT, 'invariant 14: surprise marks are append-only'); END;
CREATE TRIGGER mark_outcomes_no_update BEFORE UPDATE ON mark_outcomes BEGIN SELECT RAISE(ABORT, 'invariant 14: mark outcomes are append-only'); END;
CREATE TRIGGER mark_outcomes_no_delete BEFORE DELETE ON mark_outcomes BEGIN SELECT RAISE(ABORT, 'invariant 14: mark outcomes are append-only'); END;
CREATE TRIGGER pattern_evidence_no_update BEFORE UPDATE ON pattern_evidence BEGIN SELECT RAISE(ABORT, 'pattern evidence is append-only'); END;
CREATE TRIGGER pattern_evidence_no_delete BEFORE DELETE ON pattern_evidence BEGIN SELECT RAISE(ABORT, 'pattern evidence is append-only'); END;
CREATE TRIGGER pattern_uses_no_update BEFORE UPDATE ON pattern_uses BEGIN SELECT RAISE(ABORT, 'pattern uses are append-only'); END;
CREATE TRIGGER pattern_uses_no_delete BEFORE DELETE ON pattern_uses BEGIN SELECT RAISE(ABORT, 'pattern uses are append-only'); END;
CREATE TRIGGER record_digests_no_update BEFORE UPDATE ON record_digests BEGIN SELECT RAISE(ABORT, 'record digests are append-only'); END;
CREATE TRIGGER record_digests_no_delete BEFORE DELETE ON record_digests BEGIN SELECT RAISE(ABORT, 'record digests are append-only'); END;
CREATE TRIGGER pattern_versions_no_delete BEFORE DELETE ON pattern_versions BEGIN SELECT RAISE(ABORT, 'pattern versions are append-only'); END;
CREATE TRIGGER pattern_versions_only_superseded BEFORE UPDATE ON pattern_versions
WHEN OLD.superseded_at IS NOT NULL OR NEW.statement != OLD.statement OR NEW.scope != OLD.scope OR NEW.status != OLD.status
BEGIN SELECT RAISE(ABORT, 'a pattern version only gains its superseded time'); END;

-- The scoreboard reads only this view: every probability with the outcome of its target.
CREATE VIEW scored_forecasts AS
SELECT f.id, f.target_kind, f.target_id, f.probability, f.series_id, f.arm, f.blind, f.run_id,
       f.recorded_at AS committed_at,
       (SELECT COUNT(*) FROM forecasts g WHERE g.target_kind = f.target_kind AND g.target_id = f.target_id
          AND g.arm = f.arm AND g.id < f.id) = 0 AS is_commitment,
       o.status AS outcome_status, o.recorded_at AS resolved_at, o.by_code,
       CASE WHEN o.status IN ('confirmed', 'met', 'true') THEN 1
            WHEN o.status IN ('denied', 'missed', 'false', 'closed') THEN 0 END AS outcome
FROM forecasts f
LEFT JOIN outcomes o ON o.id = (SELECT MAX(id) FROM outcomes x WHERE x.target_kind = f.target_kind
                                 AND x.target_id = f.target_id);
