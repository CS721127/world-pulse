-- world.db: the shared world model. No user data lives here.
-- Rule: content rows are append-only. A change writes a new version row and
-- stamps the old one with superseded_at / invalidated_at.
-- Two clocks everywhere: when it happened in the world (occurred_at /
-- published_at) and when the system learned it (recorded_at / fetched_at).

-- ---------------------------------------------------------------- facts ----
CREATE TABLE IF NOT EXISTS sources (
    id            INTEGER PRIMARY KEY,
    key           TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL,
    tier          TEXT NOT NULL,          -- official | journal | filing | media | aggregator | community
    domain_hint   TEXT,
    fetch_method  TEXT NOT NULL,          -- rss | api:<name>
    url           TEXT NOT NULL,
    is_reference  INTEGER NOT NULL DEFAULT 0,  -- 1 = stands for "mainstream coverage" in lead-time and miss-rate measures
    active        INTEGER NOT NULL DEFAULT 1
);

-- One row per fetch attempt per source: coverage and failures stay visible.
CREATE TABLE IF NOT EXISTS fetch_log (
    id          INTEGER PRIMARY KEY,
    source_id   INTEGER NOT NULL REFERENCES sources(id),
    at          TEXT NOT NULL,
    since       TEXT,
    items_seen  INTEGER NOT NULL DEFAULT 0,
    items_new   INTEGER NOT NULL DEFAULT 0,
    error       TEXT
);

-- Raw items are stored as fetched and never rewritten by a model.
CREATE TABLE IF NOT EXISTS raw_items (
    id            INTEGER PRIMARY KEY,
    source_id     INTEGER NOT NULL REFERENCES sources(id),
    url           TEXT NOT NULL,
    title         TEXT NOT NULL,
    summary       TEXT,
    content       TEXT,
    author        TEXT,
    published_at  TEXT,
    fetched_at    TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    extra         TEXT,                   -- JSON: points, upvotes, journal ...
    UNIQUE (source_id, url)
);
CREATE INDEX IF NOT EXISTS raw_items_published ON raw_items (published_at);

-- ------------------------------------------------------------ structure ----
-- Every write belongs to a run, so each judgment is attributable to a model.
CREATE TABLE IF NOT EXISTS runs (
    id              INTEGER PRIMARY KEY,
    kind            TEXT NOT NULL,        -- backfill | daily | weekly | human
    model           TEXT NOT NULL,
    prompt_version  TEXT NOT NULL,
    started_at      TEXT NOT NULL,
    ended_at        TEXT,
    note            TEXT
);

CREATE TABLE IF NOT EXISTS domains (
    id        INTEGER PRIMARY KEY,
    name      TEXT NOT NULL UNIQUE,
    position  INTEGER NOT NULL
);

-- L1: a sub-field of a domain. Its "current narrative" lives in topic_versions.
CREATE TABLE IF NOT EXISTS topics (
    id          INTEGER PRIMARY KEY,
    domain_id   INTEGER NOT NULL REFERENCES domains(id),
    name        TEXT NOT NULL,
    position    INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    run_id      INTEGER NOT NULL REFERENCES runs(id),
    UNIQUE (domain_id, name)
);
CREATE TABLE IF NOT EXISTS topic_versions (
    id                  INTEGER PRIMARY KEY,
    topic_id            INTEGER NOT NULL REFERENCES topics(id),
    narrative           TEXT NOT NULL,
    rationale           TEXT,
    confirmed_by_human  INTEGER NOT NULL DEFAULT 0,
    run_id              INTEGER NOT NULL REFERENCES runs(id),
    recorded_at         TEXT NOT NULL,
    superseded_at       TEXT
);

-- L2: a thread. State / drivers / expected-next are versioned judgments.
CREATE TABLE IF NOT EXISTS threads (
    id          INTEGER PRIMARY KEY,
    topic_id    INTEGER NOT NULL REFERENCES topics(id),
    title       TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'active',   -- active | dormant | rejected
    created_at  TEXT NOT NULL,
    run_id      INTEGER NOT NULL REFERENCES runs(id)
);
CREATE TABLE IF NOT EXISTS thread_versions (
    id             INTEGER PRIMARY KEY,
    thread_id      INTEGER NOT NULL REFERENCES threads(id),
    state_points   TEXT NOT NULL,   -- JSON list; every point cites >=1 event as [#id]
    drivers        TEXT NOT NULL,   -- JSON list
    expected_next  TEXT NOT NULL,   -- JSON list; written BEFORE the events it is judged against
    rationale      TEXT,
    run_id         INTEGER NOT NULL REFERENCES runs(id),
    recorded_at    TEXT NOT NULL,
    superseded_at  TEXT
);

-- L3: an event. One real-world event exists once, however many outlets report it.
-- topic_id is the event's home topic. An event not linked to any thread sits
-- directly under it ("unattached"); a formally linked event's thread has the same topic.
CREATE TABLE IF NOT EXISTS events (
    id             INTEGER PRIMARY KEY,
    topic_id       INTEGER NOT NULL REFERENCES topics(id),
    title          TEXT NOT NULL,
    summary        TEXT,
    occurred_at    TEXT NOT NULL,   -- when it happened in the world
    first_seen_at  TEXT NOT NULL,   -- earliest fetched_at among its sources
    recorded_at    TEXT NOT NULL,   -- when the event row was written
    status         TEXT NOT NULL,   -- verified | unverified | denied | stale
    is_backfill    INTEGER NOT NULL DEFAULT 0,   -- backfill never counts toward evaluation
    run_id         INTEGER NOT NULL REFERENCES runs(id)
);
CREATE INDEX IF NOT EXISTS events_occurred ON events (occurred_at);
CREATE INDEX IF NOT EXISTS events_topic ON events (topic_id);

CREATE TABLE IF NOT EXISTS event_status_history (
    id           INTEGER PRIMARY KEY,
    event_id     INTEGER NOT NULL REFERENCES events(id),
    status       TEXT NOT NULL,
    reason       TEXT,
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    recorded_at  TEXT NOT NULL
);

-- L4: sources hang off the event. A raw item can back only one event.
CREATE TABLE IF NOT EXISTS event_sources (
    event_id     INTEGER NOT NULL REFERENCES events(id),
    raw_item_id  INTEGER NOT NULL UNIQUE REFERENCES raw_items(id),
    role         TEXT NOT NULL DEFAULT 'report',   -- origin | report | relay
    PRIMARY KEY (event_id, raw_item_id)
);

-- Event -> thread links. 'formal' needs an explicit same-company / same-product /
-- same-research relation; anything inferred is 'candidate' and revocable.
CREATE TABLE IF NOT EXISTS event_threads (
    id              INTEGER PRIMARY KEY,
    event_id        INTEGER NOT NULL REFERENCES events(id),
    thread_id       INTEGER NOT NULL REFERENCES threads(id),
    kind            TEXT NOT NULL DEFAULT 'formal',  -- formal | candidate
    relation        TEXT,   -- formal only: company | product | research_line | policy_process
    rationale       TEXT,
    run_id          INTEGER NOT NULL REFERENCES runs(id),
    recorded_at     TEXT NOT NULL,
    invalidated_at  TEXT
);
CREATE INDEX IF NOT EXISTS event_threads_thread ON event_threads (thread_id);

-- ----------------------------------------------------------- change log ----
-- "Since last visit" is this table filtered by a cursor and grouped upward.
CREATE TABLE IF NOT EXISTS change_log (
    id           INTEGER PRIMARY KEY,
    at           TEXT NOT NULL,   -- world time of the change (occurred_at for backfill)
    change_type  TEXT NOT NULL,   -- event_added | event_linked | status_changed | thread_created
                                  -- | thread_revised | narrative_revised
    weight       INTEGER NOT NULL,
    domain_id    INTEGER,
    topic_id     INTEGER,
    thread_id    INTEGER,
    event_id     INTEGER,
    detail       TEXT,
    run_id       INTEGER NOT NULL REFERENCES runs(id)
);
CREATE INDEX IF NOT EXISTS change_log_at ON change_log (at);

-- ----------------------------------------------------- database guards ----
-- Second line of defence behind store.py: facts, versions and the change log
-- cannot be rewritten or deleted, whoever holds the connection.
CREATE TRIGGER IF NOT EXISTS raw_items_no_update BEFORE UPDATE ON raw_items
BEGIN SELECT RAISE(ABORT, 'invariant 1: raw_items are immutable'); END;
CREATE TRIGGER IF NOT EXISTS raw_items_no_delete BEFORE DELETE ON raw_items
BEGIN SELECT RAISE(ABORT, 'invariant 1: raw_items are immutable'); END;

CREATE TRIGGER IF NOT EXISTS topic_versions_no_rewrite
BEFORE UPDATE OF topic_id, narrative, rationale, confirmed_by_human, run_id, recorded_at ON topic_versions
BEGIN SELECT RAISE(ABORT, 'invariant 2: topic versions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS topic_versions_supersede_once
BEFORE UPDATE OF superseded_at ON topic_versions WHEN OLD.superseded_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'invariant 2: a superseded version stays superseded'); END;
CREATE TRIGGER IF NOT EXISTS topic_versions_no_delete BEFORE DELETE ON topic_versions
BEGIN SELECT RAISE(ABORT, 'invariant 2: topic versions are append-only'); END;

CREATE TRIGGER IF NOT EXISTS thread_versions_no_rewrite
BEFORE UPDATE OF thread_id, state_points, drivers, expected_next, rationale, run_id, recorded_at ON thread_versions
BEGIN SELECT RAISE(ABORT, 'invariant 2: thread versions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS thread_versions_supersede_once
BEFORE UPDATE OF superseded_at ON thread_versions WHEN OLD.superseded_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'invariant 2: a superseded version stays superseded'); END;
CREATE TRIGGER IF NOT EXISTS thread_versions_no_delete BEFORE DELETE ON thread_versions
BEGIN SELECT RAISE(ABORT, 'invariant 2: thread versions are append-only'); END;

CREATE TRIGGER IF NOT EXISTS change_log_no_update BEFORE UPDATE ON change_log
BEGIN SELECT RAISE(ABORT, 'change_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS change_log_no_delete BEFORE DELETE ON change_log
BEGIN SELECT RAISE(ABORT, 'change_log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS status_history_no_update BEFORE UPDATE ON event_status_history
BEGIN SELECT RAISE(ABORT, 'event_status_history is append-only'); END;
