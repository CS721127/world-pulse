# WorldPulse

A personal, AI-maintained, structured model of what is changing in the world.
Read `docs/PRODUCT.md` (what and why), then `docs/IMPLEMENTATION_PLAN_M0_M1.md`
(what to build, in what order, how to know it is done). The Chinese feasibility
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
wp export-gold                     # curation/gold_v1.json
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
  10. human corrections go to `user.db.corrections` and are applied as new versions under a `human` run.
- Every model-written row points at a run recording the real model id and prompt version.
- Change labels in the UI are built from `change_log` by code, never written by a model.
- Only requests to sec.gov carry the contact address from `.env`. Never print it or commit `.env`.
- Never disable TLS verification (the system Python has no CA bundle; use httpx).
- Ask the user before `git init`, before every commit, before adding a paid service,
  and before changing a decision listed in plan section 2.
- When the plan turns out to be wrong (an endpoint moved, a flag was renamed), fix the plan in the same change.
