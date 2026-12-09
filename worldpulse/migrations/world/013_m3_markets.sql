-- M3-7 directions and market questions (plan 8.5).
-- market_prices: every price code read from a market, after the blind probability was committed
-- (the list fetch carries prices too; code drops them unread). A forecast that saw a price
-- (blind = 0) carries it in forecasts.market_price.
-- resolution_checks widens to predictions: a direction is resolved by the blind resolver
-- ("true" or "false"); a market question only by its market, in code.

CREATE TABLE market_prices (
    id                  INTEGER PRIMARY KEY,
    market_question_id  INTEGER NOT NULL REFERENCES market_questions(id),
    price               REAL NOT NULL CHECK (price >= 0 AND price <= 1),   -- of "Yes"
    fetched_at          TEXT NOT NULL,
    run_id              INTEGER NOT NULL REFERENCES runs(id)
);
CREATE INDEX market_prices_question ON market_prices (market_question_id);
CREATE TRIGGER market_prices_no_update BEFORE UPDATE ON market_prices
BEGIN SELECT RAISE(ABORT, 'invariant 14: market prices are append-only'); END;
CREATE TRIGGER market_prices_no_delete BEFORE DELETE ON market_prices
BEGIN SELECT RAISE(ABORT, 'invariant 14: market prices are append-only'); END;

CREATE TRIGGER market_questions_no_update BEFORE UPDATE ON market_questions
BEGIN SELECT RAISE(ABORT, 'market questions are append-only'); END;
CREATE TRIGGER market_questions_no_delete BEFORE DELETE ON market_questions
BEGIN SELECT RAISE(ABORT, 'market questions are append-only'); END;

CREATE TABLE resolution_checks_new (
    id            INTEGER PRIMARY KEY,
    event_id      INTEGER NOT NULL REFERENCES events(id),
    target_kind   TEXT NOT NULL CHECK (target_kind IN ('claim', 'expectation', 'prediction')),
    target_id     INTEGER NOT NULL,
    through_item  INTEGER NOT NULL,     -- the event's highest raw item id when it was judged
    outcome       TEXT NOT NULL CHECK (outcome IN ('confirmed', 'denied', 'met', 'missed', 'true', 'false',
                                                   'unrelated')),
    reason        TEXT NOT NULL,
    run_id        INTEGER NOT NULL REFERENCES runs(id),
    recorded_at   TEXT NOT NULL,
    UNIQUE (event_id, target_kind, target_id, through_item)
);
INSERT INTO resolution_checks_new SELECT * FROM resolution_checks;
DROP TABLE resolution_checks;
ALTER TABLE resolution_checks_new RENAME TO resolution_checks;
CREATE INDEX resolution_checks_target ON resolution_checks (target_kind, target_id);
CREATE TRIGGER resolution_checks_no_update BEFORE UPDATE ON resolution_checks
BEGIN SELECT RAISE(ABORT, 'invariant 14: resolution checks are append-only'); END;
CREATE TRIGGER resolution_checks_no_delete BEFORE DELETE ON resolution_checks
BEGIN SELECT RAISE(ABORT, 'invariant 14: resolution checks are append-only'); END;
