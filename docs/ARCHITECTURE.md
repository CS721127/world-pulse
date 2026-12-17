# Architecture

This document describes how WorldPulse is built: what the model holds, how rows are written, what the pipeline does, and where the model calls happen. `docs/PRODUCT.md` says what the product is for; `docs/FEASIBILITY_AND_ARCHITECTURE.md` records the reasoning behind the design.

## 1. The shape of the model

```
domain ──► topic (L1) ──► thread (L2) ──► event (L3) ──► source (L4)
```

| Level | What it is | Notes |
| --- | --- | --- |
| domain | the widest grouping, effectively fixed | AI Technology, AI Finance & Investment, Medical AI, General |
| topic (L1) | a sub-field, with a current narrative | the AI proposes narrative revisions with a citation in every sentence; a person makes one current |
| thread (L2) | one continuing story about one subject | state points, drivers, expected next; every state point cites an event of the thread |
| event (L3) | one real-world occurrence | status `verified`, `unverified`, `denied` or `stale`; carries both when it happened and when the system first saw it |
| source (L4) | a raw item attached to an event | role `origin`, `report` or `relay`; a raw item backs at most one event |

A thread has one topic. An event belongs formally to at most one thread; anything inferred is a `candidate` link. Threads, topics and events are identified by entities (companies, products, people, institutions) so that routing can be done without a model call.

Every row carries two times: when the thing happened, and when the system learned of it. That difference is what makes "what changed since my last visit" and "did the AI know this when it made the call" answerable.

## 2. Two databases

| File | Holds | Written by |
| --- | --- | --- |
| `data/world.db` | facts, judgments, runs, the change log, model calls | `worldpulse/store.py` only |
| `data/user.db` | visits, corrections, audits, questions | `worldpulse/api.py` and `store.add_audit` |

The separation is physical, not conventional: preferences and reading history cannot leak into the world model or into a prompt, because they are in another file. Nothing about the world is stored outside these two files — not in a session, not in a memory file.

The main groups of tables in `world.db`:

| Group | Tables |
| --- | --- |
| Facts | `sources`, `source_state`, `fetch_log`, `raw_items`, `events`, `event_sources`, `event_status_history` |
| Structure | `domains`, `topics`, `topic_versions`, `threads`, `thread_versions`, `thread_entities`, `thread_scopes`, `event_threads`, `entities`, `item_entities`, `item_vectors` |
| Pipeline | `item_triage`, `merge_judgments`, `assignment_judgments`, `discovery_judgments`, `state_reviews`, `point_checks`, `collection_gaps` |
| Judgment and scoring | `claims`, `expectations`, `predictions`, `forecasts`, `surprise_marks`, `mark_outcomes`, `outcomes`, `series`, `resolution_checks`, `deep_reviews`, `deep_review_events`, `market_questions`, `market_prices` |
| The AI's record | `record_digests`, `patterns`, `pattern_versions`, `pattern_evidence`, `pattern_uses`, `narrative_proposals`, `topic_suggestions` |
| Provenance and cost | `runs`, `run_stages`, `llm_calls`, `change_log` |

The schemas are `worldpulse/schema_world.sql` and `worldpulse/schema_user.sql`; every later change is a numbered file under `worldpulse/migrations/`, applied on connect and tracked in `PRAGMA user_version`.

## 3. Provenance

Nothing a model writes is anonymous.

- A **run** (`runs`) records its kind — `backfill`, `daily`, `weekly` or `human` — the real model id, the prompt versions in use, its start and end, and a note. A run that dies stays open and is resumed.
- A **stage** (`run_stages`) records what one pipeline stage did: counts, tokens, seconds.
- A **model call** (`llm_calls`) records the prompt, its version, the model, the variant, a hash of the rendered input, the tokens and the list price. The same row is the cache: an identical call is answered from it and costs nothing.
- Every judgment row points at the run that wrote it, so "which model, which prompt, on what evidence" is always answerable, and accuracy is computed from the AI's original rows rather than from corrected ones.

## 4. The twenty invariants

They are enforced in `worldpulse/store.py`, backed by SQLite triggers where a trigger can help, and re-verified over the whole database by `wp check`. A violating write raises `InvariantError`; nothing is silently repaired.

1. **Facts are immutable.** `raw_items` rows are stored as fetched and never edited by a model; the stored hash still matches the stored text.
2. **Append-only versions.** Changing a topic narrative or a thread state writes a new version row and stamps the previous one's `superseded_at`. Content columns are never updated.
3. **One event per raw item.** A raw item backs at most one event.
4. **Every event has at least one source.**
5. **Every thread state point cites an event of that thread**, written as `[#<event_id>]`. A point with no valid citation is rejected. This is the guard against hollow summaries.
6. **Formal versus candidate links.** An event is linked to a thread as `formal` only for an explicit relation — same company, same product, same research line, same policy process. Anything inferred is `candidate`.
7. **Backfill never counts toward evaluation.** Events imported from history carry `is_backfill = 1`, get no scored judgment and are excluded from every metric.
8. **Commit before reveal.** An expectation counts only against events whose `first_seen_at` is later than the version's `recorded_at`.
9. **State lives in the database.** Nothing about the world is stored in a session, in a memory file or in any document.
10. **Human corrections never overwrite AI judgments.** They go to `user.db.corrections`; applying one writes a new version in `world.db` under a run of kind `human`.
11. **A formal link names its subject.** It records the relation and the thread's subject entity. Tightens 6.
12. **The AI proposes narratives; a person makes them current.** A model run writes a proposal; only a `human` run writes a current topic version.
13. **Corrections are new rows.** A correction invalidates a link or retires an event and writes a new one. The AI's original judgment row is kept, and it is what accuracy is computed from.
14. **Scored judgments are append-only and belong to a series.** A probability, a surprise mark, an expectation or a prediction records its series and its arm and is never updated or deleted; a revised probability is a new row.
15. **No scored judgment on history.** None is written for a backfill event, for a claim whose resolving event arrived in the same run, or in a replay database later read as evidence.
16. **Resolution is blind.** The prompt that decides whether a claim was confirmed or an expectation met never contains the probability being scored.
17. **Every open expectation is accounted for.** When a thread version replaces another, each open expectation of the old version is kept, marked met, marked missed, or withdrawn with a cited reason.
18. **Judgments are never evidence.** Model inputs carry facts and earlier judgments in separately labelled sections, and a citation may point only at an event.
19. **The shadow arm changes nothing.** Output of the no-memory arm is stored for scoring; it never writes state, never enters a model card and is never shown as the AI's view.
20. **Personal data stays out of the world model and out of its prompts.** Preferences and reading history live in `user.db` and affect ranking in code only.

## 5. The write path

`worldpulse/store.py` is the only module allowed to write to `world.db`. Every write goes through one of its functions, inside a transaction, and each structural write also appends the matching `change_log` row with the ancestor ids (domain, topic, thread) filled in — so aggregating a change upward is a `GROUP BY`, not a model call.

Triggers in `schema_world.sql` are a second line of defence for invariants 1 and 2 (no `UPDATE` or `DELETE` of facts, versions or the change log), and migration `003` adds the same guard for the M2 judgment tables.

Change types carry a weight, which is what ranks the home page: `event_added` 1, `event_linked` 1, `thread_revised` 2, `status_changed` 3, `thread_created` 5, `narrative_revised` 8. Change labels are built from `change_log` by code; a model never writes them.

## 6. The daily pipeline

`wp daily` runs eight stages. Each is resumable: decisions are written per item, per event or per thread, so a rerun asks only for what is missing.

| # | Stage | Who | What it does |
| --- | --- | --- | --- |
| 1 | ingest | code | fetch every active source since its own cursor; store raw items unchanged; record per-source failures |
| 2 | prepare | code | collect pending items, drop exact duplicates by link and hash, match entities from the dictionary, embed titles and summaries locally |
| 3 | triage | bulk | one structured decision per item: is it an event, which domain and topic, which entities, origin / report / rumour, relayed from whom |
| 4 | merge | judge | for ambiguous groups only: which reports describe the same event |
| 5 | apply | code | write events and their source links through `store.py` |
| 6 | assign | judge | for each new event: attach to a thread, mark as candidate, or leave it unassigned. Events with no candidate thread skip the model |
| 7 | discover | judge + synth | cluster events no thread holds into a proposed thread; a second model (`prompts/gate.md`) decides whether the group is one story |
| 8 | state | judge + synth | revise a thread's state points from its new events, as point-level edits; a second model (`prompts/verify.md`) checks each point against its sources before it is written |

Operational properties:

- A lock file (`data/daily.lock`) keeps runs from overlapping.
- One run has a token budget (`WP_RUN_TOKEN_BUDGET`, default 1,500,000). When it is spent the run stops before writing anything half-judged, stays open, and resumes next time.
- A run also stops at once when the `claude` CLI is not signed in or a usage limit is reached. Answers already made are cached.
- A gap longer than 36 hours since the last successful run is recorded as a collection gap.
- Operational alerts are macOS notifications and never carry world-model content. The single content alert (`wp alert`) is assembled in code from titles already in the database.

## 7. Judgment and scoring

The daily run maintains the structure. A second family of commands records what the AI expects and then scores it; each is a dry run unless `--write`.

| Step | Command | What it writes |
| --- | --- | --- |
| claim | `wp claims` | a claim and a first probability for each new unverified event |
| resolve | `wp resolve` | blind resolution of open claims and expectations against new evidence; closes what timed out |
| expect | `wp expect` | first expectations, with probabilities, for active threads that have none |
| compare | `wp compare` | a surprise mark for each new event that contradicts an open expectation |
| deep | `wp deep` | a capped review of surprises, likely claims and cross-thread events: state edits and an accounting of every open expectation |
| markets | `wp markets` | a blind probability on a prediction-market question, then the market price, then a review when the two are far apart; resolution comes from the market |
| directions | `wp directions` | weekly: directions forming across a topic's threads, with probabilities |
| patterns | `wp patterns` | weekly: regularities distilled from settled cases, with supporting and counter-example events |
| score | `wp score` | the scoreboard by series: calibration, hit rate |

How scoring stays honest:

- **Commit before reveal.** A probability is written before the outcome is known, and counts only against events first seen after it was recorded.
- **Blind resolution.** The resolving prompt never sees the probability it is judging (invariant 16).
- **Series and arms.** Every scored judgment belongs to a series and an arm, so a memory arm and a no-memory shadow arm can be compared on the same cases (invariants 14 and 19).
- **The record is input, not evidence.** `record_digests` and `patterns` are the AI's own track record, read back into later runs in a separately labelled section; they can never be cited as fact (invariant 18).
- **Human verdicts are labels.** `wp audit` collects the operator's verdicts on sampled judgments; they are never filled in by a model.

## 8. The model seam

`worldpulse/llm.py` is the only place that calls a model.

- **Tiers.** `bulk`, `judge` and `synth` map to `claude-haiku-5-5`, `claude-sonnet-5-5` and `claude-opus-5-5`, overridable with `WP_MODEL_BULK`, `WP_MODEL_JUDGE`, `WP_MODEL_SYNTH`.
- **Prompts.** One file per stage in `prompts/`, with `name`, `version`, `tier` and an optional `effort` in the front matter. Changing a prompt's text requires bumping its version.
- **Cache.** Keyed by prompt name, prompt version, model, variant and a hash of the rendered input. Cache hits write no `llm_calls` row.
- **Backend.** The Claude Code CLI in print mode, with no tools, no MCP servers, no settings files and a replaced system prompt — measured at roughly 940 tokens of overhead per call against about 33,800 with the default setup. Nothing outside this module knows which backend runs.
- **Checking.** A second model verifies state points against their sources. It judges faithfulness to the sources, not truth; unverified reports are kept, attributed and marked.

## 9. The read path

`wp serve` runs a FastAPI app on `127.0.0.1:8420` and serves the built front end from `web/dist`. The API is read-mostly: overview, thread, topic events, event, timeline, stats, score, runs, corrections, health; writes are visits, corrections and questions. The front end is Vite + React + TypeScript and takes everything through the API.

"Since your last visit" is a cursor: a visit records the last change-log id it saw, and the next visit reads everything after it, aggregated along event → thread → narrative by code.

## 10. Scheduling and shared databases

- `ops/install.sh` installs a macOS LaunchAgent that runs `wp daily` once a day; launchd starts a missed calendar job when the machine wakes.
- `ops/cloud_daily.sh` runs the same pipeline on a second machine: install, pull the databases, run, check, push.
- `wp db-pull`, `wp db-push` and `wp db-status` keep one shared snapshot of both databases on a `data` branch of the repository's own origin, with a lease on the head so that only one writer at a time can replace it. That branch holds everything the model has collected and must stay private.

## 11. Evaluation

Accuracy is measured against gold sets and replays rather than against the model's own opinion:

- `wp export-items` and `wp import-curation` move a review file between the database and a human editor; `wp export-gold` writes the gold set.
- `wp eval`, `wp eval-assign` and `wp eval-discover` replay a window on a scratch copy and score it against the gold set; `wp route-eval` measures routing recall without a model call.
- `wp adjudicate` has a model judge each replay-versus-draft disagreement blind, and writes the result as corrections.
- `wp bench` runs one stage under several model settings; `wp cost` reports model use per day and stage.

The datasets these commands read are not distributed with this repository.
