-- Triage can say an item is coverage of a specific event (analysis, commentary, a
-- relay) without being a new development itself. Coverage items may join an event
-- the merge stage groups them with, but never create an event on their own.
ALTER TABLE item_triage ADD COLUMN coverage INTEGER NOT NULL DEFAULT 0;
