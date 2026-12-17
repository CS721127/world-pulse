# Contributing

## Scope of this repository

This repository holds the code, the prompts and the documentation. The two databases, the evaluation datasets and gold sets, and the invariant test suite are maintained outside it and are not distributed.

## Development setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .

cd web && npm install && cd ..
```

Useful while working:

```bash
wp fetch [keys...]        # run fetchers alone, print counts and samples, write nothing
wp daily --dry-run        # run the pipeline stages on a copy and print what would be written
wp check                  # re-verify every invariant over data/world.db
wp cost --days 7          # model use per day and stage
cd web && npm run dev     # front-end dev server, proxies /api to wp serve
```

CI checks that the package installs, imports and compiles, and that the web app type-checks and builds.

## Ground rules

These are what keep the world model trustworthy. A change that breaks one of them will be rejected.

- **`worldpulse/store.py` is the only module that writes to `world.db`.** SQLite triggers in `worldpulse/schema_world.sql` back it up. Never write SQL against `world.db` from anywhere else.
- **The invariants are not negotiable.** They are listed in `docs/ARCHITECTURE.md` and enforced in `store.py`; `wp check` re-verifies all of them over the whole database.
- **Schema changes are new numbered files** in `worldpulse/migrations/`. Never edit a migration that has been applied: a file named `NNN_*.sql` is applied to the real database on the next connect.
- **Every model-written row points at a run** that records the real model id and the prompt version.
- **All model calls go through `worldpulse/llm.py`.** Prompts live in `prompts/` with a version in their front matter. Change a prompt's text and you must bump its version, or the cache returns the old answers.
- **A model proposes; a person decides.** Narrative proposals and corrections that change the structure are applied under a run of kind `human`, never by a model run.
- **Judgments are never evidence.** Model inputs carry facts and earlier judgments in separately labelled sections, and a citation may point only at an event.
- **Unverified reports are kept, attributed and marked** — never dropped and never told as fact.
- **Never disable TLS verification.** Use `httpx`, which ships a CA bundle.

## Style

There is no formatter or linter configuration. Follow the surrounding code: standard library first, then third-party, then local imports; `from __future__ import annotations`; type hints on public functions; comments that say why, not what. Keep modules dependency-light — the package depends only on `httpx`, `feedparser`, `fastapi`, `uvicorn`, `numpy` and `fastembed`.

Documentation, comments and commit messages are in English.

## Commits

One logical change per commit, with an imperative subject line that says what changed and why (`Fix the state checker's citation parser`, not `fixes`). Reference the invariant number when a change touches one.

## Reporting a problem

Open an issue with the command you ran, what you expected, and the relevant excerpt of `data/logs/`. Redact world-model content — item titles, summaries and thread states — before pasting logs into a public issue.
