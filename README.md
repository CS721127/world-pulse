# WorldPulse

**An AI-maintained, structured model of what is changing in the world.**

WorldPulse reads public feeds — news, papers, filings, community signals — merges what they report into events, and arranges those events into a hierarchy you can open level by level:

```
domain → topic → thread → event → source
```

Beside the facts it records what the AI makes of them, always marked as the AI's view and always traceable back to events and original sources. It also keeps score: claims, expectations and predictions are written down before the outcome is known, then resolved against what actually happened.

It runs on one machine, unattended, on a daily schedule. Everything it knows lives in two local SQLite files.

---

## Contents

- [Why](#why)
- [What it does](#what-it-does)
- [How it works](#how-it-works)
- [Design principles](#design-principles)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Running it](#running-it)
- [Model tiers](#model-tiers)
- [Configuration](#configuration)
- [Command reference](#command-reference)
- [Web app and HTTP API](#web-app-and-http-api)
- [Repository layout](#repository-layout)
- [Data and privacy](#data-and-privacy)
- [Quality](#quality)
- [Scope of this release](#scope-of-this-release)
- [Documentation](#documentation)
- [License](#license)

## Why

Information is scattered across news sites, papers, company newsrooms, filings and developer communities. Feeds are ordered by time or popularity, so events arrive alone and the reader has to connect them. Keeping up costs far more attention than the information is usually worth — and you cannot follow what you do not know to look for.

WorldPulse is built on one belief: **make a complicated world clear without making people read more.** It arranges information and shows its own reading of it, but it does not decide for you what matters or what to believe. Everything it concludes traces back to events and original sources, and everything it chose to show comes with a reason.

Two goals share one mechanism:

- **Product.** See what is changing across many fields at a very low cost in attention, with what changed since your last visit up front.
- **Experiment.** Find out whether an AI can keep learning about the world over time by holding a world model outside itself — updating it, correcting its own mistakes, and getting better at anticipating what comes next.

The structure that makes the world easy to read is the same structure the AI uses as its long-term memory. `docs/PRODUCT.md` has the full rationale.

## What it does

- **Collects** from 39 public sources — official blogs and newsrooms, journals, filings, aggregators, community feeds — across four domains: AI Technology, AI Finance & Investment, Medical AI, and a shallow General domain.
- **Merges** reports of the same occurrence into one event, keeping each source's role: origin, report or relay.
- **Maintains** the four-layer structure: which thread an event belongs to, what a thread's state is now, what a topic's narrative says. A second model checks every state point against its sources before it is written.
- **Shows what changed** since your last visit, ranked by weight, with change labels built in code rather than written by a model.
- **Records the AI's own view** separately from the facts: claims with probabilities, expectations, predictions, surprise marks, and the patterns it distils from settled cases.
- **Scores itself.** A probability is written before the outcome is known, resolution is blind to the probability being scored, and the scoreboard reports calibration and hit rate per series.
- **Keeps people in the loop.** A model proposes narrative revisions; a person makes one current. Corrections, audits and verdicts are the operator's, and the AI's original judgement is what accuracy is computed from.

## How it works

```
public feeds (RSS, official APIs)
   │  1 ingest    code    fetch, store raw items unchanged
   ▼
raw_items ─────────────────────────────── fact layer (immutable)
   │  2 prepare   code    exact dedup, entity match, local embeddings
   │  3 triage    bulk    is it an event? domain, entities, origin / report / rumour
   │  4 merge     judge   which reports describe the same event
   │  5 apply     code    write events and their sources through store.py
   ▼
events + event_sources
   │  6 assign    judge   attach an event to a thread, mark it candidate, or leave it
   │  7 discover  judge   propose a new thread; a second model gates it
   │  8 state     judge   revise a thread's state points; a second model checks them
   ▼
threads → topics → domains          judgment layer (append-only versions)
   │
   ▼
change_log → HTTP API → web app     what changed since your last visit
```

Everything a model writes goes through `worldpulse/store.py`, the only module allowed to write to `world.db`. It enforces twenty invariants, and a violating write raises rather than being silently repaired. `docs/ARCHITECTURE.md` describes the layers, the storage and the invariants in full.

## Design principles

1. **Facts and judgements are stored separately.** Raw items are immutable. Everything a model concluded sits in another layer, labelled as the AI's view.
2. **Nothing is overwritten.** A change writes a new version and stamps the old one. Corrections are new rows; the AI's original judgement is kept, and it is what accuracy is measured from.
3. **Every summary sentence cites an event.** A state point that cites nothing is rejected before it is stored. This is the guard against hollow summaries.
4. **Commit before reveal.** An expectation counts only against events first seen after it was recorded.
5. **Resolution is blind.** The prompt that decides whether a claim was confirmed never sees the probability it is scoring.
6. **A model proposes; a person decides.** Narrative proposals become current only when a human accepts them.
7. **Nothing is silently repaired.** `wp check` re-verifies every invariant over the whole database.

## Requirements

| | |
| --- | --- |
| Python | 3.11 or newer (developed on 3.13) |
| Node.js | 22 or newer, only to build the web app |
| Claude Code CLI | `claude` on `PATH`, signed in — the model backend |
| Network | outbound HTTPS to the feeds and APIs listed in `worldpulse/sources.py` |

WorldPulse runs from a source checkout: prompts and the web app live at the repository root, not inside the Python package.

## Quick start

```bash
git clone https://github.com/<owner>/worldpulse.git
cd worldpulse

python3 -m venv .venv
source .venv/bin/activate
pip install -e .

cp .env.example .env          # optional: contact address for SEC EDGAR requests

wp ingest --since 2026-12-01  # fetch everything published since a date
wp daily                      # one unattended pipeline run (calls the claude CLI)
wp check                      # re-verify every invariant; must print 0 violations
wp stats                      # what the model holds, and per-source coverage

cd web && npm install && npm run build && cd ..
wp serve                      # http://127.0.0.1:8420
```

`wp daily` is safe to re-run. A run that dies stays open and the next one resumes it; model answers that were already made come back from the cache. A run that hits a usage limit stops before writing anything half-judged.

## Running it

### The daily run

| # | Stage | Who | What it does |
| --- | --- | --- | --- |
| 1 | ingest | code | fetch every active source since its own cursor; record per-source failures |
| 2 | prepare | code | pending items, exact dedup, entity match, embeddings |
| 3 | triage | bulk model | one structured decision per item: event or not, domain, entities, origin / report / rumour |
| 4 | merge | judge model | only ambiguous groups: which reports describe the same event |
| 5 | apply | code | events and their sources, written through `store.py` |
| 6 | assign | judge model | attach each new event to a thread, mark it candidate, or leave it unassigned |
| 7 | discover | judge + synth | cluster unattached events into a proposed thread; a second model gates it |
| 8 | state | judge + synth | revise a thread's state points; a second model checks each point against its sources |

A lock file keeps runs from overlapping, a token budget bounds one run, and a gap longer than 36 hours is recorded as a collection gap. Operational alerts are local notifications and never carry world-model content.

### Judgment stages

Beyond the daily run, these commands record what the AI expects and then score it. Each is a dry run unless `--write`, and each is run on its own schedule.

| Command | What it records |
| --- | --- |
| `wp claims` | a claim and a first probability for each new unverified event |
| `wp resolve` | blind resolution of open claims and expectations against new evidence |
| `wp expect` | first expectations, with probabilities, for threads that have none |
| `wp compare` | surprise marks for events that contradict an open expectation |
| `wp deep` | capped deep review of surprises, likely claims and cross-thread events |
| `wp markets` | a blind probability on a prediction-market question, then the market price, then a review when the two are far apart |
| `wp directions` | weekly: directions forming across a topic's threads |
| `wp patterns` | weekly: regularities distilled from settled cases |
| `wp score` | the scoreboard: calibration and hit rate by series |
| `wp ask` | an answer to a question, from the world model alone, with citations |
| `wp alert` | the one content alert: marks against expectation, proposals waiting |

Human decisions stay human. `wp correct`, `wp review` and `wp audit` record the operator's verdicts, and a model's narrative proposal becomes current only when a person accepts it.

### Scheduling and shared databases

- `ops/install.sh [HH:MM]` installs a macOS LaunchAgent that runs `wp daily` once a day; a job missed during sleep runs when the machine wakes.
- `ops/cloud_daily.sh` runs the same pipeline on a second machine: install, pull the databases, run, check, push.
- `wp db-pull`, `wp db-push` and `wp db-status` keep one shared snapshot of both databases on a `data` branch of the repository's own origin, with a lease on the head so only one writer at a time can replace it.

## Model tiers

All model calls go through `worldpulse/llm.py`; nothing outside that module knows which backend runs. The default backend is the Claude Code CLI in print mode, with no tools, no MCP servers and a replaced system prompt.

| Tier | Default model | Used for | Override |
| --- | --- | --- | --- |
| bulk | `claude-haiku-5-5` | triage, classification | `WP_MODEL_BULK` |
| judge | `claude-sonnet-5-5` | merge, assign, state, claims, expectations | `WP_MODEL_JUDGE` |
| synth | `claude-opus-5-5` | narrative proposals, verification, adjudication, weekly review | `WP_MODEL_SYNTH` |

Prompts are versioned files in `prompts/`; the front matter carries `name`, `version`, `tier` and an optional `effort`. Answers are cached by prompt name, prompt version, model, variant and a hash of the rendered input, so a replay or a resumed run costs nothing. Changing a prompt's text means bumping its version, or the cache keeps returning the old answers.

## Configuration

| Variable | Purpose |
| --- | --- |
| `SEC_CONTACT_EMAIL` | contact address sent only in the `User-Agent` of sec.gov requests, which SEC requires |
| `WP_CLAUDE_BIN` | path to the `claude` binary when it is not on `PATH` |
| `WP_MODEL_BULK`, `WP_MODEL_JUDGE`, `WP_MODEL_SYNTH` | model id per tier |
| `WP_RUN_TOKEN_BUDGET` | token budget of one `wp daily` run (`0` for none) |
| `WP_CLAUDE_OAUTH_TOKEN` | used by `ops/cloud_daily.sh` when the CLI is not signed in |
| `WP_SYNC_BY` | label recorded in a `wp db-push` snapshot |

Settings are read from the environment, falling back to `.env` in the repository root. `.env` is never committed.

## Command reference

`wp --help` lists every command with its flags. Grouped:

| Group | Commands |
| --- | --- |
| Ingest and inspect | `fetch`, `ingest`, `stats`, `check`, `cost`, `llm-probe` |
| Daily pipeline | `daily` |
| Structure | `assign`, `discover`, `state`, `verify-state`, `seed-entities`, `load-subjects`, `rematch-entities` |
| Judgment | `claims`, `resolve`, `expect`, `compare`, `deep`, `markets`, `directions`, `patterns`, `score` |
| Human decisions | `correct`, `review`, `weekly`, `audit`, `corrections` |
| Evaluation | `eval`, `eval-assign`, `eval-discover`, `route-eval`, `bench`, `adjudicate`, `export-items`, `import-curation`, `export-gold` |
| Reading | `ask`, `alert`, `serve` |
| Shared databases | `db-pull`, `db-push`, `db-status` |

## Web app and HTTP API

`wp serve` runs a FastAPI server on `127.0.0.1:8420` and serves the built web app from `web/dist`. The app has five views — overview, thread, topic, timeline and pipeline — plus a flag dialog that files a correction.

Read endpoints: `/api/overview`, `/api/threads/{id}`, `/api/topics/{id}/events`, `/api/events/{id}`, `/api/timeline`, `/api/stats`, `/api/score`, `/api/runs`, `/api/corrections`, `/api/health`.
Write endpoints: `/api/visits`, `/api/corrections`, `/api/ask`.

The server binds to localhost and has no authentication. Do not expose it to a network you do not control.

## Repository layout

```
worldpulse/          the package: fetchers, store, pipeline stages, judgment stages, API, CLI
  migrations/        numbered SQL migrations for world.db and user.db
  schema_*.sql       base schemas
prompts/             versioned model prompts, one file per stage
web/                 Vite + React + TypeScript front end
ops/                 daily scheduling (macOS LaunchAgent) and the cloud run script
docs/                product, architecture and design rationale
```

## Data and privacy

- Everything WorldPulse knows lives in two local SQLite files: `data/world.db` (the world model) and `data/user.db` (visits, corrections, audits, questions). Both are git-ignored, and `data/` is created on first use.
- Only public feeds are read. There is no account, no telemetry and no analytics; nothing leaves the machine except requests to those feeds and to the model backend you configure.
- Model inputs are the titles and summaries of public items plus the world model's own rows. Preferences and reading history stay in `user.db` and never enter a prompt.
- Fetched text is stored locally for personal use. Every item keeps its source, link and fetch method.

Not distributed in this repository: the two databases, the evaluation datasets and gold sets, and the invariant test suite.

## Quality

- **Twenty invariants**, enforced in `worldpulse/store.py` and backed by SQLite triggers, re-verified over the whole database by `wp check`.
- **Provenance on every row.** Each model-written row points at a run that records the real model id and the prompt versions, and every call is logged with tokens and cost.
- **Deterministic replays.** Answers cached by prompt version, model and input hash make a replay or a resumed run free and repeatable.
- **CI** installs the package, compiles and imports every module, and type-checks and builds the web app on every push and pull request.

## Scope of this release

Version 0.1 covers the full loop: collect, structure, judge, read.

- **In:** unattended daily collection and curation; thread assignment, discovery and state; claims, expectations, surprise marks, deep review, market questions, directions and patterns; the scoreboard; asking; the web app and its API; scheduling and shared databases.
- **Deliberately out:** a redesigned interface (the current one is kept stable and working), multiple users, and cross-domain candidate links.

## Documentation

| Document | What it covers |
| --- | --- |
| `docs/PRODUCT.md` | what WorldPulse is and why |
| `docs/ARCHITECTURE.md` | layers, storage, invariants, pipeline, model seam |
| `docs/FEASIBILITY_AND_ARCHITECTURE.md` | the design rationale written before implementation |
| `CONTRIBUTING.md` | how to work in this repository |
| `SECURITY.md` | what to report and where |
| `CHANGELOG.md` | milestones |

## License

MIT. See `LICENSE`.
