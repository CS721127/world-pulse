-- M2: the AI maintains the structure (docs/IMPLEMENTATION_PLAN_M2_PLUS.md section 7.3).
-- Invariants 11-13. Rows that hold judgments are append-only; triggers back store.py up.

-- A thread's identifiable subject and its participants. Used for routing and for
-- invariant 11. A change of entities stamps the old row with removed_at and, for a
-- new role, writes a new row: nothing is deleted.
CREATE TABLE thread_entities (
    id          INTEGER PRIMARY KEY,
    thread_id   INTEGER NOT NULL REFERENCES threads(id),
    entity_id   INTEGER NOT NULL REFERENCES entities(id),
    role        TEXT NOT NULL CHECK (role IN ('subject', 'participant')),
    run_id      INTEGER NOT NULL REFERENCES runs(id),
    recorded_at TEXT NOT NULL,
    removed_at  TEXT
);
CREATE UNIQUE INDEX thread_entities_current ON thread_entities (thread_id, entity_id) WHERE removed_at IS NULL;
CREATE INDEX thread_entities_entity ON thread_entities (entity_id);

CREATE TRIGGER thread_entities_no_rewrite
BEFORE UPDATE OF thread_id, entity_id, role, run_id, recorded_at ON thread_entities
BEGIN SELECT RAISE(ABORT, 'thread_entities rows are append-only; remove and add instead'); END;
CREATE TRIGGER thread_entities_remove_once
BEFORE UPDATE OF removed_at ON thread_entities WHEN OLD.removed_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'a removed thread entity stays removed'); END;
CREATE TRIGGER thread_entities_no_delete BEFORE DELETE ON thread_entities
BEGIN SELECT RAISE(ABORT, 'thread_entities rows are append-only'); END;

-- Invariant 11: a formal link names the thread's subject entity.
ALTER TABLE event_threads ADD COLUMN subject_entity_id INTEGER REFERENCES entities(id);

-- An event's entities are those of its source items. A view, so it cannot drift.
CREATE VIEW event_entities AS
SELECT DISTINCT es.event_id, ie.entity_id
FROM event_sources es JOIN item_entities ie ON ie.raw_item_id = es.raw_item_id;

-- Every assignment decision, including "none", so it is not asked again and can be
-- audited. Accuracy is computed from these rows, never from corrected links.
CREATE TABLE assignment_judgments (
    id                INTEGER PRIMARY KEY,
    event_id          INTEGER NOT NULL REFERENCES events(id),
    candidates        TEXT NOT NULL,          -- JSON list: [{"thread_id": 7, ...routing scores}]
    decision          TEXT NOT NULL CHECK (decision IN ('attach', 'candidate', 'none')),
    thread_id         INTEGER REFERENCES threads(id),
    relation          TEXT,
    subject_entity_id INTEGER REFERENCES entities(id),
    confidence        TEXT CHECK (confidence IN ('high', 'low')),
    reason            TEXT,
    link_id           INTEGER REFERENCES event_threads(id),   -- the link written from this decision, if any
    run_id            INTEGER NOT NULL REFERENCES runs(id),
    recorded_at       TEXT NOT NULL
);
CREATE INDEX assignment_judgments_event ON assignment_judgments (event_id);

CREATE TRIGGER assignment_judgments_no_update BEFORE UPDATE ON assignment_judgments
BEGIN SELECT RAISE(ABORT, 'assignment_judgments are append-only'); END;
CREATE TRIGGER assignment_judgments_no_delete BEFORE DELETE ON assignment_judgments
BEGIN SELECT RAISE(ABORT, 'assignment_judgments are append-only'); END;

-- Invariant 12: the AI proposes, a person decides. Content is fixed at insert; the
-- decision columns are written once, by a human run.
CREATE TABLE narrative_proposals (
    id              INTEGER PRIMARY KEY,
    topic_id        INTEGER NOT NULL REFERENCES topics(id),
    narrative       TEXT NOT NULL,          -- every sentence cites [#event] or [T#thread] of the topic
    rationale       TEXT NOT NULL,
    evidence        TEXT NOT NULL,          -- JSON: event and thread ids that triggered it
    run_id          INTEGER NOT NULL REFERENCES runs(id),
    recorded_at     TEXT NOT NULL,
    decision        TEXT CHECK (decision IN ('accepted', 'edited', 'rejected')),
    decided_at      TEXT,
    decided_run_id  INTEGER REFERENCES runs(id),
    version_id      INTEGER REFERENCES topic_versions(id)
);
CREATE INDEX narrative_proposals_topic ON narrative_proposals (topic_id);

CREATE TRIGGER narrative_proposals_no_rewrite
BEFORE UPDATE OF topic_id, narrative, rationale, evidence, run_id, recorded_at ON narrative_proposals
BEGIN SELECT RAISE(ABORT, 'invariant 12: narrative proposals are append-only'); END;
CREATE TRIGGER narrative_proposals_decide_once
BEFORE UPDATE OF decision, decided_at, decided_run_id, version_id ON narrative_proposals
WHEN OLD.decision IS NOT NULL OR OLD.decided_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'invariant 12: a proposal is decided once'); END;
CREATE TRIGGER narrative_proposals_no_delete BEFORE DELETE ON narrative_proposals
BEGIN SELECT RAISE(ABORT, 'invariant 12: narrative proposals are append-only'); END;

-- Invariant 13: corrections that restructure write new rows and mark old ones.
ALTER TABLE events  ADD COLUMN retired_at  TEXT;
ALTER TABLE events  ADD COLUMN merged_into INTEGER REFERENCES events(id);
ALTER TABLE threads ADD COLUMN merged_into INTEGER REFERENCES threads(id);

CREATE TRIGGER events_retire_once
BEFORE UPDATE OF retired_at, merged_into ON events
WHEN OLD.retired_at IS NOT NULL OR OLD.merged_into IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'invariant 13: a retired event stays retired'); END;
CREATE TRIGGER threads_merge_once
BEFORE UPDATE OF merged_into ON threads WHEN OLD.merged_into IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'invariant 13: a merged thread stays merged'); END;

-- Benchmarks: two settings of one prompt (e.g. effort) never share cached answers.
ALTER TABLE llm_calls ADD COLUMN variant TEXT NOT NULL DEFAULT '';
DROP INDEX llm_calls_cache;
CREATE INDEX llm_calls_cache ON llm_calls (prompt_name, prompt_version, model, variant, input_hash);
