# Changelog

WorldPulse is developed in milestones. Each entry below corresponds to one commit in the history of `main`; the dates are the commit dates.

## 2026-12-10 — M3, judgment and anticipation

- **M3-12 · Content alerts.** One alert assembled in code from titles already in the database: marks against expectation, proposals waiting.
- **M3-11 · Asking.** `wp ask` answers a question from the world model alone, with citations; also `POST /api/ask`. Answers are stored in `user.db`, never in `world.db`.
- **M3-10 · Shadow arm.** A no-memory arm runs alongside the real one for scoring. Its output never writes state, never enters a model card and is never shown as the AI's view.
- **M3-9 · The AI's record and patterns.** `wp patterns` distils regularities from settled cases, with supporting and counter-example events; the record digest is what the memory arm reads.
- **M3-8 · Scoreboard.** `wp score` (and `GET /api/score`): calibration and hit rate by series.
- **M3-7 · Directions and market questions.** Weekly directions across a topic's threads; prediction-market questions on thread subjects, with a blind probability first, then the price, then a review when the two are far apart.
- **M3-6 · Deep path.** A capped deep review of surprises, likely claims and cross-thread events; state edits and an accounting of every open expectation.

## 2026-12-08 — M3, commitments and resolution

- **M3-5 · First expectations and surprise marks.** `wp expect` writes the first expectations with probabilities for threads that have none; `wp compare` marks new events that contradict an open expectation.
- **M3-4 · Blind resolution.** `wp resolve` decides whether a claim was confirmed or an expectation met without the prompt ever containing the probability being scored.

## 2026-12-07 — M3, foundations and sources

- **M3-3 · Origins, claims and first probabilities.** `wp claims` records a claim and a probability for each new unverified event.
- **M3-2 · Judgment tables and store rules.** Append-only scored judgments that belong to a series and an arm; store rules for invariants 8 and 14–19.
- **M3-1 · Run accounting.** The served model is recorded per run, scored prompts are pinned, judgments carry a series, collection gaps are recorded, and one run has a token budget.
- **Cloud sources.** Fall back on 403, WSJ Technology replaces CNBC, and a reply's corrected JSON is accepted.

## 2026-12-06

- `wp db-pull` creates `data/` before cloning, so a fresh cloud checkout works.

## 2026-12-04 — Running in the cloud

- The daily pipeline can run in a cloud session, with both databases on a `data` branch.
- The cloud run probes the `claude` CLI first and falls back to `WP_CLAUDE_OAUTH_TOKEN`.
- A run stops at once, before writing anything, when the `claude` CLI is not signed in.

## 2026-11-24 — M1 and M2, the daily pipeline and the structure

- `wp daily`: ingest, prepare, triage, merge, apply, assign, discover, state. Resumable, with a lock file and per-stage counts.
- Threads with state points, drivers and expectations; a second model checks every state point against its sources before it is written.
- Topic narratives as proposals: a model proposes with a citation in every sentence, a person makes one current.
- Corrections, audits and the gold-set export; evaluation commands for the assign and discover stages.

## 2026-11-13 — M0, the four-layer prototype

- Fetchers for the source registry, the fact and judgment schemas, `store.py` with its invariants, the HTTP API and the web app, built on two weeks of real data.
