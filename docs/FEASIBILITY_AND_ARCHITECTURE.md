# WorldPulse — Feasibility and Implementation Approach

Written 11 November 2026, before implementation, as the engineering reasoning behind the product document. It records the decisions that were taken and why. Where it differs from the code, the code and `docs/ARCHITECTURE.md` win.

Based on the consolidated product proposal. The current product document is `docs/PRODUCT.md`; where the two disagree, `PRODUCT.md` is authoritative.

Confirmed premises: Phase 0 and Phase 1 start together; it runs on a local Mac; Python backend with a web front end; all AI work in Phases 0 and 1 — including bulk curation — is done by Claude Code, with a moderate Claude API budget only after the form is confirmed; content and interface are English-first, other languages later; the focus domains are AI technology, AI-related finance and investment, and medical AI, with every other domain kept shallow.

---

## 1. Feasibility

**Feasible overall, and the cost at the personal stage can be pushed close to zero.** No part of it needs technology that does not exist. The real uncertainty sits in two places: the accuracy of thread assignment (whether the product can be trusted), and how fast evaluation data accumulates (how soon the experiment yields a conclusion).

| Module | Feasibility | Notes |
| --- | --- | --- |
| Collection | High | Free, stable official APIs and RSS are enough for the first phase. X and paid databases are out for now. |
| Event dedup and merge | High | Local embedding model plus LLM review — a mature pattern. |
| Thread assignment and linking | Medium | The core technical risk. Needs the human standard from Phase 0 as a reference, and a human review entry point. |
| Four-layer summarisation (L1/L2) | Medium | It can be generated; the hard part is preventing hollow text. Solved by the hard constraint that every summary sentence must cite an event id. |
| Changes since the last visit | High | A change log plus a visit cursor is simpler and more precise than comparing full snapshots. |
| Rumour lifecycle | Medium | Recording and status transitions are easy; recognising automatically that "this new event confirms that rumour" needs LLM matching plus a human override. |
| Prediction and comparison with expectations | Medium | Recording is easy; it becomes measurable only if every prediction carries a deadline and a resolution criterion when it is written. |
| Evaluation metrics | Mixed | Link precision, calibration and prediction hit rate are doable. Lead time and miss rate need an external reference and are softly defined; they come later. |
| Personalisation | High (deferred) | At the personal stage only the separation of user-layer data is built; the feature itself belongs to Phase 3. |

**Three constraints to know about in advance:**

1. **Calibration needs two to three months before it means anything.** In a deep domain roughly 5–15 resolvable rumours arrive per week, with a 30–90 day resolution cycle; until 50 or more resolved cases accumulate, a calibration curve is noise. Public questions from prediction markets (Polymarket, Metaculus) are worth adding as a supplementary source: they resolve fast, their criteria are explicit, and they come with a market probability as a baseline.
2. **Evaluation requires a fixed judging model.** Calibration is a property of "one model plus one prompt version". If the judging layer rotates among several free models, the metrics are not comparable. Free tiers are therefore suitable for bulk curation, not for the Phase 2 judging layer.
3. **Running locally leaves collection gaps.** RSS usually keeps only the last few dozen items, and a Mac that is off for several days misses content. Acceptable at the personal stage; the data layer stays portable so it can move to a VPS when needed.

---

## 2. LLM approach: tiers, replaceable

All three routes proposed can work, but each fits a different place. The recommendation is to bind to no single provider, split the work into three tiers by task, and point each tier at a provider through configuration.

| Tier | Tasks | Character | Volume (estimate) |
| --- | --- | --- | --- |
| Bulk | classification, entity extraction, is-it-an-event, source tracing | high volume, simple per item, batchable | 300–800 raw items per day, 20–30 per request, about 20–40 requests |
| Judge | dedup review, thread assignment, credibility, comparison with expectations | medium volume, must be stable and consistent | 50–100 events per day |
| Synth | L2/L1 summaries, thread state updates, predictions | low volume, must be the strongest | once a day, plus one deep review per week |

**What each provider actually offers (verified 2026-11):**

- **Google Gemini free tier:** usable, but Google no longer publishes fixed free quotas, and third-party figures contradict each other (hundreds of requests per day at Flash-Lite level, possibly only dozens at Flash level; none verified). With batched requests the bulk tier is most likely covered. Note that free-tier inputs may be used for training — send only public news content, never personal preferences.
- **NVIDIA NIM (build.nvidia.com):** widely reported at about 40 requests per minute, enough throughput, several open models available. But the terms are "trial, non-production", NVIDIA may change or end it at any time, and the quota mechanism changed this year. Good as a fallback, not as the only dependency.
- **Claude Code:** Phase 0 curation is done directly in a session at no extra cost. Later, `claude -p` can run one "editing round" per day for the judge and synth tiers; it consumes subscription quota, and headless mode is reported to burn the 5-hour window faster, so it suits one or two runs a day on already-preprocessed input.
- **Claude API:** Haiku 5.5 at $0.10 / $0.50 per million tokens (input/output), Sonnet 5.5 at $2 / $10, Opus 5.5 at $4 / $20, halved again on the batch interface.

**One number that changes the judgement:** at the volumes above, running the whole bulk tier on Haiku 5.5 costs about $3 per month. The free tiers therefore save very little money; their real value is "no paid commitment before the form is confirmed", and the price is opaque quotas that can change at any time.

**Recommended configuration by phase:**

| Phase | Bulk tier | Judge / synth tier | Monthly cost |
| --- | --- | --- | --- |
| Phase 0 (prototype) | inside a Claude Code session | inside a Claude Code session | $0 |
| Phase 1 (AI maintains the structure) | Claude Code, Haiku | Claude Code, Sonnet for daily judgement, Opus 5.5 for the weekly review | $0 (subscription quota) |
| From Phase 2 (judgement and prediction) | Haiku 5.5 | Sonnet 5.5 (batch) plus Opus 5.5 weekly | about $25–35; under $10 if the judge tier drops to Haiku |

Once Phase 1 runs entirely on Claude Code, Gemini and NVIDIA are no longer needed; they stay as fallbacks for when subscription quota runs short.

### 2.1 What must hold for the experiment to be valid when Claude Code maintains the world model

The carrier of "the AI understands the world" is the external world model — not the model itself, and not any one session. Who calls the model does not change that; an agent that can read state, check original sources and write back is closer to "an AI maintaining a world model" than a fixed sequence of one-shot calls. But five rules must hold, or the result is a useful curation tool rather than a testable experiment:

1. **State exists only in the database.** Every run starts from nothing, reads the world model and writes the world model. Session context and Claude Code's own memory files hold workflow, never knowledge about the world.
2. **Writes go only through a restricted command-line interface.** Claude Code does not touch the database; it calls `wp` commands (add event, assign, judge, predict, revise). The interface enforces the three-layer separation, append-only writes, timestamps and reasons, and rejects anything that does not comply.
3. **Commit before reveal.** Credibility judgements and predictions must be stored before the outcome enters the system. The daily run processes in time order; what run N freezes is compared only with events that arrive in run N+1. Scoring a rumour must never involve searching for what happened next. Backfilled history — including the two weeks of Phase 0 — is used for the structural standard only, and counts toward neither calibration nor hit rate.
4. **Record and pin the model version.** Every run names its model, and the judgement rows record the model and the prompt version. Prompts live in the repository as versioned files.
5. **Separate AI judgements from human corrections.** A human edit goes to the corrections table and does not overwrite the original judgement. Metrics are computed from the AI's original judgements.

### 2.2 Making "continuous learning" actually happen

The five rules above give a system that reliably curates the world but does not understand it better over time. Learning happens in a feedback loop: every run must read its own track record back as input.

- **Reading the record:** resolved predictions and rumours, the current calibration bias (for example "those marked 70% came true only 50% of the time"), and the surprises this thread has produced before.
- **A pattern library:** a `patterns` table holding regularities the AI has distilled (for example "talent moves follow a large funding round within three months"), each with cited supporting and counter-example events and counts, revisable and retirable. It belongs to the judging layer and can never be used as factual evidence. This is where the "dynamics" of the product document lands, and it is what separates curation from understanding.
- **How to test it:** compare calibration and hit rate with the record and the pattern library against the same model without them. That difference is what measures the learning the external world model provides.

Whether it actually improves is the question the experiment answers, not something the design can guarantee.

### 2.3 Quota and how it runs

- Collection, dedup by link and hash, and local vector clustering are done by code and consume no model quota. Claude Code reads only the preprocessed work package.
- At 300–800 raw items per day, the content a model must read after preprocessing is in the hundreds of thousands of tokens per day — visible but affordable against subscription quota; the real number is measured in the first week of M1.
- One headless run per day (`claude -p`), triggered by launchd; one interactive review per week for L1 revision proposals and human verification.

Safeguards for the switch to the Claude API in Phase 2: all calls go through one interface, so changing provider is a configuration change; results are cached by "prompt version plus input hash"; tokens and cost are recorded with a hard monthly ceiling.

### 2.4 Efficiency: understanding happens at write time, compute follows surprise

Efficiency and understanding come from the same mechanism. A thread's "expected next" is reasoning computed in advance: when an event matches expectations nothing needs to be rethought, and only a wrong prediction deserves compute. That is what a world model is for, and it is the main source of token savings.

**Reading calls no model.** The interface reads state already computed in the database and shows it immediately. An ad-hoc question ("what happened to this thread lately") hands the relevant thread cards to a model and is answered in one call.

**Writing goes through a four-level funnel, and each level hands only a little to the more expensive next one:**

| Level | Who | What it does | Expected survival |
| --- | --- | --- | --- |
| 1 | code, zero tokens | collect, dedup by link and hash, local vector clustering, entity dictionary matching | 30–50% of raw items |
| 2 | Haiku | reads only title and first paragraph, about 30 items per request: is it an event, which direction, which entities, official / report / rumour | the part that constitutes an event |
| 3 | Sonnet, routine path | the event clearly matches an existing thread and matches expectations: attach and write one line, without reading the full text | 80–90% of events end here |
| 4 | Sonnet, deep path | reads full text, thread history and related patterns; updates state, expectations and predictions | 10–20% of events |
| — | Opus 5.5, weekly | consolidation: revise the pattern library, propose L1 revisions, check calibration bias | — |

**Conditions for the deep path (any one is enough):** contrary to or clearly beyond expectations; a high-impact unverified rumour; no matching thread, so possibly a new one; touching several threads at once.

**Other constraints:**

- **A model never reads the whole world model.** Each judgement receives only a few "thread cards" (state, drivers, expected next, the five most recent events, related patterns), each about 300–600 tokens. Narrow by domain and direction first, then take the top few by vector and entity match.
- **State is edited incrementally, never rewritten wholesale.** Only individual points are added, removed or changed. That saves output tokens and prevents detail from being sanded away by repeated rewrites.
- **Every run is bounded.** The deep path has a daily cap; the rest queues by importance to the next run, so run time stays bounded.
- **arXiv is not read in full.** The relevant categories publish hundreds of papers a day; only Hugging Face's daily selection and papers matching tracked entities or thread keywords are taken.

Estimate: with the focus domains narrowed, about 150–400 raw items per day, and after the funnel 200–300 thousand tokens per day in total, most of it Sonnet's routine path. This is an estimate; the first week of M1 measures it and tunes the thresholds.

### 2.5 Is an external world model the best available approach?

Given that model weights cannot be updated, yes. Comparing the alternatives:

| Approach | Problem |
| --- | --- |
| Fine-tuning or continual training | Claude cannot be fine-tuned; on open models it is expensive, forgets old knowledge, and the result cannot be inspected or corrected |
| Retrieval only (RAG) | Every question re-derives from the source text; judgements do not accumulate; it is search, not a world model |
| Stuffing everything into a long context | Pays the full token cost every time, accumulates nothing, and works against the efficiency goal |
| A structured external world model (this design) | State, judgements and predictions persist and can be inspected; learning comes from the feedback loop |

Research over the past two years on "agents that learn from experience without weight updates, through external memory" points in the same direction. Three directly usable ideas are already in the design: distilling reusable strategy entries from successes and failures (the pattern library); evolving memory by incremental edits rather than rewrites (2.4); moving expensive consolidation offline (the weekly review).

The best-performing prediction systems today ensemble several models with a review pass, and re-examine when they disagree strongly with market prices. Phase 2 can borrow the latter: for questions taken from prediction markets, a large gap between the AI's probability and the market price triggers one review, and both numbers — before and after — are recorded.

The honest boundary: these methods make the system more accurate and better calibrated in situations it has seen before, but the model's own reasoning ability does not improve. Finding out where that boundary lies is exactly what WorldPulse can test.

---

## 3. Overall architecture

```
sources (RSS / official APIs)
   │  ① collect (no LLM): stored as fetched, immutable
   ▼
raw_items ─────────────────────────────── fact layer
   │  ② curate (bulk tier): domain, entities, is-it-an-event, official / report / rumour, relayed from whom
   │  ③ dedup (local vectors + judge-tier review): several sources merged into one event
   ▼
events (L3) + source links (L4)
   │  ④ assign (judge tier): to an existing thread / propose a new thread / leave unassigned
   │  ⑤ compare with expectations: against the thread's "expected next" → as expected / beyond / contrary
   ▼
threads (L2) ──► topics (L1, with the current narrative; AI proposes, a person confirms) ──► domains
   │  ⑥ every change is written to the change log
   ▼
change_log ──► HTTP API ──► web front end
                              (user layer: preferences, visit cursor, read state, corrections)
```

**Technology choices:**

| Part | Choice | Why |
| --- | --- | --- |
| Backend | Python 3.13 + FastAPI | Python 3.13 is already on the machine; the fetching, LLM and evaluation ecosystem is the most mature |
| Storage | SQLite, two files: `world.db` and `user.db` | zero operations; physically enforces the separation of world model and user data; can move to Postgres as a whole later |
| Vectors | a local multilingual embedding model, vectors stored in SQLite | enough for M2 on 16 GB; brute-force search is fine at tens of thousands of rows, at zero API cost |
| Front end | Vite + React + TypeScript | Node 24 is already on the machine; it takes data only through the HTTP API |
| Scheduling | macOS launchd | a job missed during sleep runs when the machine wakes |
| Dependency management | uv | needs installing; not present on the machine |

**On Graphiti:** the product document suggested it as the Phase 1 foundation. The recommendation here is not to use it, and to borrow only its bi-temporal idea. Three reasons: every write triggers several LLM calls, which conflicts with free quotas; it needs an extra graph database; and its automatic entity and relation extraction mixes "what the source said" with "what the model thinks" in one graph, which contradicts the principle of storing facts, judgements and predictions separately. The four-layer structure is essentially a tree with a few lateral relations, which SQLite expresses comfortably. Revisit it in Phase 3 when cross-domain candidate relations open up.

---

## 4. Data model

**Hierarchy:** domain → L1 topic → L2 thread → L3 event → L4 source.

- A **domain** is the widest grouping and is not counted as a layer; it is essentially fixed: AI Technology, AI Finance & Investment, Medical AI, General.
- An **L1 topic** is a direction inside a domain — LLMs, Agents, World Models, Robotics, Chips & Compute under AI Technology; Venture Funding, IPOs, M&A, Big Tech Capex under AI Finance. Each carries a "current narrative": what this direction looks like right now. "The upper-level narrative was revised" in the product document means a revision of this text.
- The topic list is proposed by the AI and confirmed by a person. The initial list is settled during M0 while curating real data.
- A thread has exactly one primary topic; links to other topics are recorded as candidate relations, so an event appears only once.

All content rows are append-only: a change means writing a new version and marking the old one superseded. Every record carries two times — when the thing happened, and when the system learned of it.

**Fact layer (`world.db`, kept as fetched, never rewritten by the AI)**

| Table | Content |
| --- | --- |
| `sources` | source, type, fetch method, independent-origin grouping |
| `raw_items` | original text, link, publication time, fetch time, content hash, relayed from which item |
| `events` | events (L3): title, time of occurrence, time first seen, domain |
| `event_sources` | links between events and raw items (L4), marked as origin or relay |

**Judgment layer (`world.db`, every row with model, prompt version, timestamp and reason)**

| Table | Content |
| --- | --- |
| `threads` / `thread_versions` | threads (L2): current state, drivers, expected next; every change leaves a version |
| `domains` | domains |
| `topics` / `topic_versions` | topics (L1) and their current narrative, including whether a person confirmed it |
| `entities` | companies, products, people, institutions and their aliases; used for zero-token candidate matching |
| `relations` | relations from events to threads, threads to topics, and thread to thread; formal versus candidate; with effective and expiry times |
| `claims` / `claim_status_history` | rumour claims and their status transitions: unverified → confirmed / denied / no follow-up |
| `judgments` | credibility probabilities, assignment judgements, expected / beyond / contrary marks |
| `patterns` / `pattern_evidence` | dynamics the AI distilled, with cited supporting and counter-example events and counts; revisable and retirable |
| `runs` | the model, prompt versions, start and end, and the record summary read in, for each run |

**Prediction layer (`world.db`)**

| Table | Content |
| --- | --- |
| `predictions` | statement, probability, deadline, resolution criterion, outcome |

**System and user layers**

| Table | Content |
| --- | --- |
| `change_log` (`world.db`) | every change: type, level, thread and narrative, weight |
| `llm_calls` (`world.db`) | call record, tokens, cost, cache key |
| `visits`, `preferences`, `read_state`, `corrections` (`user.db`) | visit cursor, preferences, read state, human corrections (which are also evaluation labels) |

**Key design decisions:**

- **Changes are presented from a change log, not by comparing snapshots.** Each visit records the id of the last change it saw; the next visit takes everything after it and aggregates along event → thread → narrative, which is the bubble ("world model thread +3 events, 1 rumour confirmed"). Four change types map directly to weights, and surprises are weighted further. A lightweight structural snapshot is still stored per visit for audit.
- **Expectations must be written before the events.** A mark of expected or contrary cites the specific expectation version, and that version's recorded time must be earlier than the event's first-seen time, or it does not count — which prevents hindsight rationalisation.
- **Credibility is computed over independent origins.** Curation recognises "according to X" and folds a relay chain back to one origin; the input to a credibility judgement is the number of independent origins, not the number of reports.
- **No back-flow.** Model context labels facts and earlier judgements in separate sections; a thread summary can never be evidence for another judgement — only events and original sources can.
- **No hollow text.** Every sentence of an L2 summary must cite at least one event id, and a sentence that cites none is rejected before it is stored. Change labels are generated from the change log by code, never written freely by a model.

---

## 5. Sources for the first phase

All are free, official or public APIs and RSS feeds. The 35 sources below were tested on 2026-11-11 and returned content.

| Domain | Depth | Sources |
| --- | --- | --- |
| AI Technology | deep | Hugging Face daily papers API, arXiv API (filtered by entity and keyword), OpenAI News, Google AI Blog, Microsoft Research, NVIDIA Blog, Import AI, GitHub releases (tracked repositories), Hacker News front-page API, TechCrunch AI, The Verge AI, Ars Technica AI, MIT Technology Review, Techmeme |
| AI Finance & Investment | deep | TechCrunch Venture, Crunchbase News, CNBC Technology, NVIDIA Newsroom (other listed companies' newsrooms are added the same way) |
| Medical AI | deep | FDA press releases, NEJM AI, npj Digital Medicine, Nature Medicine, medRxiv API, PubMed API, ClinicalTrials.gov API, STAT News, Fierce Healthcare |
| General | shallow | Federal Reserve press releases, Federal Register API (AI-related items), Nature, Science News, BBC Business / Technology / World |
| Evaluation supplement | — | Polymarket API |

**Tested and found unavailable, with the handling:**

| Source | Situation | Handling |
| --- | --- | --- |
| SEC EDGAR | 403; SEC requires a contact address in the request headers | an address the operator is willing to use here is needed, otherwise IPO and financing filings can only come from news reports |
| Anthropic, Meta AI, Google DeepMind official blogs | no usable RSS address | find the right address during M0 or parse the news listing page; until then Techmeme and the tech press cover them |
| Fierce Biotech, MobiHealthNews | 403, automated access refused | not used |
| Metaculus | 403, needs a token | Polymarket only for now; request a token when needed |

Techmeme also serves as the reference for "mainstream coverage", used later to compute lead time and miss rate.

Not used for now: X (expensive API), paid databases, sites that require a logged-in scrape.

Implementation note: the system Python 3.13 has no CA bundle, so HTTPS requests from the standard library fail. The project uses `httpx`, which ships certificates, and never disables certificate verification.

---

## 6. Implementation steps

Each step verifies one thing; only after it passes does the next begin.

**M0 · clickable prototype (Phase 0)**

- Write the fetchers, pull the last two weeks of real content from the sources above, and store it in the real tables.
- Claude Code curates those two weeks into the four-layer structure in-session; the operator reviews and edits it line by line. The result is the human standard for "what a good thread looks like" — expected to be 150–300 events and 20–40 threads.
- Build the backend API and the front end: a page that expands the four layers level by level, and a chronological comparison list.
- Verify: in the same reading time, which presentation lets you state more of the main changes of those two weeks.
- The output is reused in every later phase; it is not a throwaway prototype.

**M1 · automatic collection and curation**

- Fetchers run on a launchd schedule, with catch-up and retry on failure.
- The `wp` command-line write interface enforces the three-layer separation, append-only writes and commit-before-reveal.
- Code does dedup preprocessing and work-package generation; a daily headless Claude Code run does bulk curation and event merging. Measure subscription quota consumption in the first week.
- Verify against the human standard: dedup precision at least 95%, recall at least 85%.

**M2 · the AI maintains the structure (Phase 1)**

- Thread assignment, thread state updates, L2 summaries, L1 proposals.
- Change log, visit cursor, the "since your last visit" home page and its bubbles.
- Human review entry points: change an assignment, split or merge events, reject a thread — all written to the corrections table.
- Verify: thread-assignment precision of at least 90% in the deep domains. A wrong assignment is worse than none, so "leave unassigned" is allowed. If it cannot be reached, stop here and improve it; do not start the next step.

**M3 · judgement and prediction (Phase 2)**

- Switch to the Claude API and pin the judging model.
- Rumour lifecycle, credibility probabilities, comparison with expectations, the prediction log, closing cases on timeout.
- Feed the record and the pattern library into every run, and run the with/without comparison.
- Evaluation panel: calibration curve, Brier score, prediction hit rate, surprise frequency; add prediction markets as a question source.
- Verify: whether the metrics improve over time. This needs two to three months of continuous running before it yields a conclusion.

**M4 · extension (Phase 3):** more sources and domains, cross-domain candidate relations, personalisation, lead-time and miss-rate evaluation.

---

## 7. Recommendations on the four open questions

| Open question | Recommendation |
| --- | --- |
| Who writes the L1 narrative, and how often is it rewritten | The AI proposes, a person confirms. It is not rewritten on a schedule but triggered by evidence: when several contrary events have accumulated under a narrative, the AI submits a revision proposal with its reasons, and the weekly review handles them together. Every revision leaves a version. |
| Probability or grade for prediction confidence | Store probabilities internally (calibration and Brier score need numbers); show grades in the interface, with the number on hover. |
| Which domains and sources in the first phase | See section 5; the deep domains are AI and technology finance. |
| When does a rumour count as "no follow-up" | Defaults by type: 60 days for product launches and leaks, 90 days for funding and M&A talks, 180 days for policy and regulation; a rumour that carries its own date gets that date plus 30 days. New evidence after closing can reopen a case. In calibration statistics "no follow-up" counts as "did not come true" and is flagged separately, so it can be excluded for comparison. |

---

## 8. Main risks and countermeasures

| Risk | Countermeasure |
| --- | --- |
| Wrong links accumulate and manufacture trends that do not exist | Only explicit relations (same company, product, research, policy process) become formal; leaving an event unassigned is allowed; there is a human review entry point; every relation can be revoked with its history kept |
| Hollow summaries | Every summary sentence cites an event id; where sources are thin, show only the event list rather than forcing a thread |
| A free quota changes or is withdrawn | Replaceable providers, a fallback chain, cached results; the paid backstop costs a few dollars a month |
| Changing models makes metrics incomparable | Every judgement records model and prompt version; the judging model is pinned in Phase 2, and a model change is compared by replaying cached inputs |
| Collection gaps | launchd catch-up; record each source's last success and surface it in the interface; move to a VPS when needed |
| Content copyright | Only official APIs and RSS; full text is kept locally for personal use; every item keeps its source, link and fetch method, so a future licensing review has the evidence |
| Scope too large to ever be usable | Advance strictly through the M0–M3 gates, and make each step produce something usable every day |

---

## 9. Open items

Confirmed: the hierarchy definitions (section 4), English-first, subscription quota can support tiered use of Haiku / Sonnet / Opus 5.5, and the source list decided by this document (section 5).

Confirmed on 2026-11-11: SEC EDGAR uses the contact address the operator provided (kept in the local `.env`, used only in SEC request headers); all four recommendations in section 7 were adopted.

Nothing is outstanding. M0 begins.
