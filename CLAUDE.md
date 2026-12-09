# WorldPulse

A personal, AI-maintained, structured model of what is changing in the world.
Read `docs/PRODUCT.md` (what and why), then `docs/IMPLEMENTATION_PLAN_M0_M1.md`
and `docs/IMPLEMENTATION_PLAN_M2_PLUS.md` (what to build, in what order, how to know it is done). The Chinese feasibility
document in `docs/` holds the architecture reasoning.

This file holds process only. Nothing about the state of the world belongs here,
in Claude Code memory, or in session context: the world model lives in `data/world.db`.

## Commands

```bash
source .venv/bin/activate          # Python 3.13 venv; package installed with pip install -e .
wp fetch [keys...]                 # run fetchers alone, print counts and samples (writes nothing)
wp ingest --since 2026-10-28       # fetch all sources, store raw items idempotently
wp export-items                    # review files for curation in curation/
wp import-curation FILE [--dry-run]
wp check                           # re-verify every invariant; must print 0 violations
wp stats                           # structure counts and per-source coverage
wp corrections                     # open corrections flagged in the UI
wp export-gold [--corrections F]   # gold set; with curation/gold_corrections_v1.json → curation/gold_v1.json
wp export-gold --v2                # live period from corrected and audited rows → curation/gold_v2.json
wp weekly                          # weekly review packet → curation/review/weekly-<year>-W<week>.md (Opus proposals)
wp review [accept|edit|reject ID ["text"]]  # list or decide narrative proposals (a human decision; the user's call)
wp correct ACTION ... [--correction ID] [--reason R]  # link, unlink [--revise-state], merge-events, split-event,
                                   # move-event, status, reject-thread, merge-threads, rename-thread, resolution (human runs only:
                                   # never apply one in the user's name without their say)
wp audit links|threads|state|missed [--sheet F]; wp audit import F; wp audit report  # the user's verdicts (M2-10): labels
                                   # only, never filled in by a model
wp verify-state                    # check every current state point against its sources (report only; model calls)
wp adjudicate                      # blind model judgment of every replay-vs-draft dispute → corrections file
wp daily [--dry-run|--skip-ingest] # M1 pipeline: ingest, triage, merge, apply, report (logs in data/logs/)
wp eval                            # replay the M0 window in data/eval/replay.db, score against the gold set
wp llm-probe                       # per-call token/time overhead of each model tier, cache check
wp cost [--all|--days N] [--budget T] [--db F]  # model use per day and stage (read-only, applies no migration)
wp seed-entities                   # load curation/entities_seed_v1.json, match all items
wp load-subjects [FILE] [--dry-run]   # thread subjects and new entities from curation/thread_subjects_v1.json
wp rematch-entities [--dry-run]    # recompute item entities with the current matcher (keeps what triage named)
wp bench STAGE [--estimate] [--repeat N] [--configs F]  # a stage under several model settings; --estimate calls no model
wp route-eval                      # routing recall on current thread links (read-only, no model)
wp assign [--write]                # assign events to threads; a dry run unless --write (part of wp daily since M2-4)
wp eval-assign [--rescore F]       # replay assign on the date split and score it (model calls; --rescore makes none)
wp discover [--write]              # new threads among events no thread holds; a dry run unless --write (part of wp daily):
                                   # proposed by one model, judged by another (prompts/gate.md), points checked
wp eval-discover [--db F]          # discovery from nothing on a scratch copy, scored against the threads (model calls)
wp claims [--write] [--all|--days N|--events IDS]  # M3-3: a claim and a probability per new unverified event;
                                   # a dry run unless --write (writes take events first seen in the last 3 days); not in wp daily yet
wp resolve [--write] [--days N] [--events IDS]  # M3-4: new verified events against open claims and expectations
                                   # (blind); closes what timed out; a dry run unless --write; not in wp daily yet
wp expect [--write]                # M3-5: first expectations (with probabilities) for active threads that have none
wp compare [--write] [--replay DATE [--until DATE]]  # M3-5: surprise marks for new events on threads with open
                                   # expectations; --replay marks a past period and writes nothing; not in wp daily yet
wp deep [--write]                  # M3-6: capped deep review of surprises, likely claims and cross-thread events;
                                   # state edits, accounting of every open expectation, new ones; not in wp daily yet
wp markets [--write]               # M3-7: Polymarket questions on thread subjects: blind probability, then the
                                   # price, a review when far apart, resolution by the market; not in wp daily yet
wp directions [--write] [--topics IDS]  # M3-7 (weekly): directions across a topic's threads, with probabilities
wp score [--series N] [--json]     # M3-8: the scoreboard by code (also GET /api/score); read-only
wp patterns [--write] [--all] [--memory T]  # M3-9 (weekly): patterns from settled cases; --memory shows what
                                   # the memory arm reads for thread T (record digest and patterns)
wp ask "QUESTION" [--json] [--no-save]  # M3-11: answer from the world model alone (sources and reading apart);
                                   # stored in user.db, nothing about it in world.db; also POST /api/ask
wp alert [--after RUN] [--send]    # M3-12: the one content alert (marks against expectation, waiting proposals);
                                   # prints it unless --send; not in wp daily yet
wp state [--write]                 # revise thread state from newly filed events; a dry run unless --write (part of wp daily)
                                   # dry runs of assign, discover and state keep their model answers in the cache
ops/install.sh [HH:MM]             # install the daily LaunchAgent (ask the user first)
wp db-pull [--force] / wp db-push [--note N] / wp db-status  # shared snapshot of both databases on the
                                   # `data` branch: pull before correcting on the Mac, push after (one writer at a time)
ops/cloud_daily.sh                 # the daily cloud run: install, db-pull, wp daily, db-push
WP_RUN_TOKEN_BUDGET=N wp daily      # token budget of one run (default in daily.py; 0 for none); spent → partial, resumes
wp serve                           # API + built web app on http://127.0.0.1:8420
python -m pytest -q tests          # invariant tests
cd web && npm run dev              # frontend dev server (proxies /api to wp serve)
cd web && npm run build            # build into web/dist, served by wp serve
```

## Rules

- `worldpulse/store.py` is the only module that writes to `world.db`. SQLite
  triggers in `schema_world.sql` back it up. Never write SQL against world.db elsewhere.
- Invariants (plan section 4), in brief:
  1. raw items are immutable facts;
  2. topic narratives and thread states are append-only versions;
  3. a raw item backs at most one event;
  4. every event has at least one source;
  5. every thread state point cites an event of that thread as `[#id]`;
  6. formal thread links need an explicit relation (company, product, research line,
     policy process); anything inferred is `candidate`;
  7. backfill events carry `is_backfill = 1` and never count toward evaluation;
  8. expectations count only against events first seen after they were recorded;
  9. world state lives only in the database;
  10. human corrections go to `user.db.corrections` and are applied as new versions under a `human` run;
  11. a formal thread link also names the thread's subject entity (backfill runs exempt);
  12. a model writes narrative *proposals* with a citation in every sentence; only a `human` run
      makes a topic narrative current;
  13. corrections that merge or split write new rows and retire old ones; nothing is deleted, and
      the AI's original judgment rows are what accuracy is computed from.
  Invariants 14–20 (M3 and M4) are in the M2+ plan, section 6.2.
- Every model-written row points at a run recording the real model id and prompt version.
- All model calls go through `worldpulse/llm.py` (prompts in `prompts/`, versioned in front matter).
  Change a prompt's text → bump its version, or the cache returns the old answers.
- State points are checked by a separate model (`worldpulse/verify.py`) against their sources before they are written.
  It judges faithfulness, not truth. Unverified reports are kept, attributed and marked; never drop them or tell them as fact.
- A new thread is one story whose steps follow from each other with something pending; not a company theme (user, 2026-11-24).
- Read a model's edit against its sources, not its style, before calling it good.
- Schema changes are new numbered files in `worldpulse/migrations/`; never edit an applied one.
  A file named `NNN_*.sql` there is applied to the real database by the next connect, including
  the running `wp serve`: keep drafts under another name and back up before renaming.
- M2 is in progress (see "Found while building" in the M2+ plan). M2 assigns events to threads
  but writes no surprise mark, probability or prediction (that is M3).
- Change labels in the UI are built from `change_log` by code, never written by a model.
- Only requests to sec.gov carry the contact address from `.env`. Never print it or commit `.env`.
- Never disable TLS verification (the system Python has no CA bundle; use httpx).
- Ask the user before `git init`, before every commit, before adding a paid service,
  and before changing a decision listed in section 2 of either plan.
- The web UI is frozen until M5: keep it building and loading, add API fields without renaming,
  and expose new data through the API and the CLI.
- When the plan turns out to be wrong (an endpoint moved, a flag was renamed), fix the plan in the same change.
