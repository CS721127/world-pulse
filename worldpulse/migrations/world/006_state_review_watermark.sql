-- M2-6: the highest event_threads id a state review had seen, so "new events since the last
-- review" is exact. Timestamps have one-second resolution and could miss a link written in
-- the same second as the review.
ALTER TABLE state_reviews ADD COLUMN through_link_id INTEGER;
