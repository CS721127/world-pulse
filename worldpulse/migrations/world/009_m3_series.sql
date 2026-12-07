-- M3-1 (plan 8.3, 5.5): the model that actually answered, the CLI version of a run,
-- series of scored judgments, and collection gaps.

-- The model id the CLI reports for a call (NULL when it reported none). `model` stays the one
-- requested, which is what the cache key uses.
ALTER TABLE llm_calls ADD COLUMN served_model TEXT;

-- `claude --version` at the start of a run.
ALTER TABLE runs ADD COLUMN cli_version TEXT;

-- A series: one judge model id and one set of versions of the scored prompts. Changing either
-- closes it and opens the next. At most one is open.
CREATE TABLE series (
    id               INTEGER PRIMARY KEY,
    judge_model      TEXT NOT NULL,
    prompt_versions  TEXT NOT NULL,      -- JSON object {prompt name: version}, sorted keys
    started_at       TEXT NOT NULL,
    ended_at         TEXT,
    started_run_id   INTEGER REFERENCES runs(id),
    note             TEXT
);
CREATE UNIQUE INDEX series_one_open ON series ((ended_at IS NULL)) WHERE ended_at IS NULL;
CREATE TRIGGER series_no_delete BEFORE DELETE ON series
BEGIN SELECT RAISE(ABORT, 'series are kept'); END;
CREATE TRIGGER series_frozen BEFORE UPDATE ON series
WHEN OLD.ended_at IS NOT NULL OR NEW.judge_model != OLD.judge_model OR NEW.prompt_versions != OLD.prompt_versions
     OR NEW.started_at != OLD.started_at
BEGIN SELECT RAISE(ABORT, 'a series only gains its end'); END;

-- More than 36 hours between successful daily runs. Written by code, by the run that closed it.
CREATE TABLE collection_gaps (
    id          INTEGER PRIMARY KEY,
    from_at     TEXT NOT NULL,      -- end of the last successful daily run
    to_at       TEXT NOT NULL,      -- start of the run that closed the gap
    hours       REAL NOT NULL,
    run_id      INTEGER NOT NULL UNIQUE REFERENCES runs(id)
);
CREATE TRIGGER collection_gaps_no_update BEFORE UPDATE ON collection_gaps
BEGIN SELECT RAISE(ABORT, 'collection gaps are facts'); END;
CREATE TRIGGER collection_gaps_no_delete BEFORE DELETE ON collection_gaps
BEGIN SELECT RAISE(ABORT, 'collection gaps are facts'); END;
