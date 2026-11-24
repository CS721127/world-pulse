-- M1: automated daily collection, triage and event merging.
-- Judgments about facts (triage, merge decisions, entity matches) live beside
-- the facts, never inside raw_items.

-- Per-source collection state and health.
CREATE TABLE source_state (
    source_id      INTEGER PRIMARY KEY REFERENCES sources(id),
    cursor         TEXT,            -- newest published_at seen
    last_ok_at     TEXT,
    last_error     TEXT,
    last_error_at  TEXT,
    fail_streak    INTEGER NOT NULL DEFAULT 0,   -- consecutive failed runs
    items_last_run INTEGER
);

-- Companies, products, people, institutions, with aliases for zero-token matching.
CREATE TABLE entities (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    kind        TEXT NOT NULL,      -- company | product | person | institution | model
    aliases     TEXT NOT NULL,      -- JSON list, matched case-sensitively on word boundaries
    origin      TEXT NOT NULL,      -- seed | triage
    run_id      INTEGER REFERENCES runs(id),
    created_at  TEXT NOT NULL
);
CREATE TABLE item_entities (
    raw_item_id INTEGER NOT NULL REFERENCES raw_items(id),
    entity_id   INTEGER NOT NULL REFERENCES entities(id),
    PRIMARY KEY (raw_item_id, entity_id)
);
CREATE INDEX item_entities_entity ON item_entities (entity_id);

CREATE TABLE item_vectors (
    raw_item_id INTEGER PRIMARY KEY REFERENCES raw_items(id),
    model       TEXT NOT NULL,
    vector      BLOB NOT NULL       -- float32, L2-normalised
);

-- Triage is a judgment about a fact, so it lives beside the fact, not in it.
CREATE TABLE item_triage (
    raw_item_id INTEGER PRIMARY KEY REFERENCES raw_items(id),
    is_event    INTEGER NOT NULL,
    topic_id    INTEGER REFERENCES topics(id),
    claim_type  TEXT,               -- official | reported | rumour | research | opinion
    cites       TEXT,               -- outlet this item says it got the story from
    title       TEXT,               -- proposed event title
    reason      TEXT,
    run_id      INTEGER NOT NULL REFERENCES runs(id),
    recorded_at TEXT NOT NULL
);

-- Judge-tier decisions on ambiguous pairs. b is a raw item; event_id is set
-- when b already backs an event.
CREATE TABLE merge_judgments (
    id          INTEGER PRIMARY KEY,
    item_a      INTEGER NOT NULL REFERENCES raw_items(id),
    item_b      INTEGER NOT NULL REFERENCES raw_items(id),
    similarity  REAL NOT NULL,
    same_event  INTEGER NOT NULL,
    reason      TEXT,
    run_id      INTEGER NOT NULL REFERENCES runs(id),
    recorded_at TEXT NOT NULL
);

-- New topics proposed by triage are suggestions for the user, never created.
CREATE TABLE topic_suggestions (
    id          INTEGER PRIMARY KEY,
    raw_item_id INTEGER NOT NULL REFERENCES raw_items(id),
    domain      TEXT,
    name        TEXT NOT NULL,
    reason      TEXT,
    run_id      INTEGER NOT NULL REFERENCES runs(id),
    recorded_at TEXT NOT NULL
);

CREATE TABLE llm_calls (
    id             INTEGER PRIMARY KEY,
    run_id         INTEGER REFERENCES runs(id),
    tier           TEXT NOT NULL,
    model          TEXT NOT NULL,
    prompt_name    TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    input_hash     TEXT NOT NULL,
    output         TEXT,
    input_tokens   INTEGER,         -- uncached + cache write + cache read
    output_tokens  INTEGER,
    cost_usd       REAL,            -- list-price estimate reported by the CLI (subscription is not billed per call)
    duration_ms    INTEGER,
    ok             INTEGER NOT NULL,
    error          TEXT,
    created_at     TEXT NOT NULL
);
CREATE INDEX llm_calls_cache ON llm_calls (prompt_name, prompt_version, model, input_hash);

-- One row per pipeline stage per run: counts, duration and failures for the report.
CREATE TABLE run_stages (
    run_id      INTEGER NOT NULL REFERENCES runs(id),
    stage       TEXT NOT NULL,      -- ingest | prepare | triage | merge | apply | report
    started_at  TEXT NOT NULL,
    ended_at    TEXT,
    counts      TEXT,               -- JSON
    error       TEXT,
    PRIMARY KEY (run_id, stage)
);

CREATE TRIGGER item_triage_no_update BEFORE UPDATE ON item_triage
BEGIN SELECT RAISE(ABORT, 'item_triage rows are judgments with a run; write a new run instead'); END;
CREATE TRIGGER merge_judgments_no_update BEFORE UPDATE ON merge_judgments
BEGIN SELECT RAISE(ABORT, 'merge_judgments are append-only'); END;
CREATE TRIGGER llm_calls_no_update BEFORE UPDATE ON llm_calls
BEGIN SELECT RAISE(ABORT, 'llm_calls are append-only'); END;
