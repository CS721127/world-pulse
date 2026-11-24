# WorldPulse — Product Document

First written 2 Nov 2026 · Revised 11 Nov 2026

This document says what WorldPulse is and why. How it gets built is in `IMPLEMENTATION_PLAN_M0_M1.md` and `IMPLEMENTATION_PLAN_M2_PLUS.md`; the engineering reasoning behind that plan is in `FEASIBILITY_AND_ARCHITECTURE.md`. The original Chinese version of this document is kept in `archive/`.

---

## 1. What WorldPulse is

WorldPulse is a structured picture of what is changing in the world, kept up to date by an AI.

It collects news, papers, filings and early signals, merges them into events, and arranges those events into a hierarchy you can open level by level. When you come back, it shows you first what changed while you were away. Next to the facts it shows what the AI itself makes of them, clearly marked as the AI's view, and it keeps score of how often that view turns out right.

It is built for one person for now. There is no business model and no paywall. The data and architecture are still shaped so that other users could be added later without starting again (section 15).

### Two goals

- **Product goal.** See what is happening across many fields at very low cost in attention, with the changes since your last visit up front.
- **Experiment goal.** Find out whether an AI can keep learning about the world over time: hold a world model outside itself, update it, correct its own mistakes, and get better at anticipating what comes next.

The two goals share one mechanism. The structure that makes the world easy to read is the same structure the AI uses as its long-term memory. That is why the product can be a living test of the AI and not just a reader.

### The core belief

Make a complicated world clear without making people read more.

WorldPulse arranges information and shows its own reading of it, but it does not decide for you what matters or what to believe. Everything it concludes can be traced back to events and original sources, and everything it chose to show comes with a reason.

## 2. The problem

1. **Information is scattered.** News, papers, company announcements, developer communities and social platforms each show a fragment.
2. **Information has no structure.** Feeds are ordered by time or popularity. Events appear alone, and the reader has to connect them.
3. **Keeping up costs too much.** Most of the time you only need to know what happened, what is shifting and where something new is appearing, not every detail.
4. **You don't know what you're missing.** People cannot follow what they don't know to look for. This is why WorldPulse keeps a wide view of the world and does not collapse into a single-field news product.

## 3. What using it looks like

The intended habit is one check-in a day, five to ten minutes, on a laptop.

1. **Open the home page.** It shows the domains, their topics, and the threads under each topic. Nothing else. Beside each topic and thread is a short, specific note of what changed since your last visit: *"+3 events · 1 rumour confirmed"*, or nothing if it has been quiet.
2. **See what deserves attention.** Changes are ranked by weight. A revised topic narrative or a brand-new thread stands out more than one more event in a familiar story, and anything the AI did not expect is marked as a surprise and placed first. Developments that went as expected need little attention.
3. **Open a thread.** You see where the story stands in a few points, each linked to the events behind it; what is driving it; what the AI expects next; and the events in time order, new ones marked.
4. **Open an event.** You see its sources: the original announcement, paper or filing, and the reports about it, with links out. Unverified events look visibly different from verified ones.
5. **Leave.** The visit is recorded, so tomorrow starts from here.

Two more things are available but secondary:

- **Flagging.** Anything that looks wrong (a bad merge, an event in the wrong thread, a hollow summary) can be flagged with a note, and you can report a story it missed. Corrections improve the structure and become test data for the AI.
- **Asking.** A question box answers in your own words ("what's going on with world models?") from what the world model already holds, with citations, and says so plainly when it does not know. It comes after the structure itself works.

**Between check-ins** the product stays quiet, with two exceptions:

- **Operational alerts.** You are told if collection failed or a daily run did not happen, so you never read a stale picture without knowing.
- **Content alerts, later and rare.** At most one notice after the daily run, and only when a topic narrative has a proposed revision waiting for you, or an event went against expectation. A quiet day sends nothing.

## 4. The structure

"Broad but shallow" describes the presentation: the top is simple enough to take in at a glance, and every level opens into something more specific.

```
Domain                AI Technology
└─ Topic (L1)           World Models
   │                    narrative: where this field stands right now
   └─ Thread (L2)         One lab's world model moving from research to product
      │                   state · drivers · expected next
      └─ Event (L3)         "Lab releases an interactive world model to developers"
         │                  happened once · verified or unverified
         └─ Source (L4)       the lab's announcement, the paper, three news reports
```

| Level | What it is | How often it changes |
| --- | --- | --- |
| Domain | The largest grouping. Four to begin with (section 9). Not counted as a layer. | Almost never |
| Topic (L1) | A sub-field of a domain, such as *World Models*, *Agents* or *IPOs*. Each carries a short **narrative**: where this sub-field stands. | The list changes rarely; a narrative is revised occasionally |
| Thread (L2) | One continuing story about an identifiable subject (a company, product, research line or policy process) where more is expected to happen. | Updated when its events arrive |
| Event (L3) | One thing that happened in the world. | Daily |
| Source (L4) | An original item: article, paper, filing, post. | Continuously |

The upper levels are stable so that a lasting picture can form. The lower levels move quickly and carry the specifics. The home page shows only topics and threads, with their change notes.

**Rules of the structure**

- **Abstract above, traceable below.** Every narrative and every thread summary can be followed down to specific events and original sources. A summary sentence with no event behind it is not allowed.
- **One event appears once.** When several outlets report the same thing, they become one event with several sources.
- **Threads unfold in time.** Inside a thread you can see the whole path, for example from research to experiment to company adoption to investment.
- **Nothing is forced.** An event that belongs to no thread stays under its topic by itself. A wrong connection is worse than no connection.
- **Each thread has one home topic.** Links to other topics are recorded as tentative, so the same event is never shown twice.

## 5. What changed since your last visit

Answering "what changed while I was away?" is the first thing the product does.

**Changes bubble up.** When something new appears at the bottom, the levels above are not rewritten. They show a note. You can tell where things moved without opening anything.

**Changes differ in weight.**

| Change | How often | Weight |
| --- | --- | --- |
| A new event | Most common | Normal |
| A status change (a rumour confirmed or denied) | Fairly common | Higher |
| A new thread appears | Less common | High |
| A topic narrative is revised | Rare | Highest |

**Surprises come first.** Each thread carries what the AI expected to happen next. Every new event is compared with that expectation using one test: did this event force a change to the thread's state or expectations?

| Mark | Meaning |
| --- | --- |
| Against expectation | It contradicts something the AI wrote down. |
| Beyond expectation | Same direction, but materially bigger, faster or sooner. |
| Unanticipated | The expectations said nothing about it, yet it changes the picture. |
| Expected | Everything else. |

The first three are surprises and are shown first. *Unanticipated* is kept separate so that vague expectations cannot pass as correct ones. The rubric is a written, versioned instruction, tuned through weekly review of what was marked. As a rough working guide, more than about a quarter of events marked as surprises suggests the bar is too low, and under about one in twenty suggests the expectations are too vague to fail.

**Notes are specific.** A change note is assembled from the recorded changes, never written freely by the AI, so it cannot be vague.

**You can skip what you know.** Because the system knows what you have already seen, it can show only what is new and leave out the background.

## 6. Facts, and the AI's view

Three kinds of content are stored separately and look different on screen.

| Kind | What it is | Rule |
| --- | --- | --- |
| **Fact** | What a source said and when. | Kept exactly as published. Never rewritten by the AI. |
| **Judgment** | What the AI thinks it means: which events belong together, how credible a claim is, where a story stands. | Every judgment records which model made it, when, and why. A changed judgment keeps its earlier versions. |
| **Projection** | What the AI expects: a thread's likely next step, a new direction it thinks is forming, "what happens if this rumour is true". | Written down with a time stamp before the outcome is known, so it can be checked later. |

They are kept apart so that an AI summary can never flow back into the system as if it were a fact and reinforce its own mistakes.

**How the AI's view appears.** Facts come first. The AI's judgments and projections sit beside them in a clearly different style, each with its reasoning and with the AI's track record on similar calls. You can read the facts alone and ignore the rest.

**Organise, don't adjudicate.** Showing a view is different from deciding for you. WorldPulse does not hide or drop information because the AI thinks little of it. Choosing what to show first is itself a judgment, so each thread can say why it is on your home page: it is in a field you follow, it is a major change, or it is a new signal across fields.

## 7. Credibility and the life of a rumour

Anything can be collected, including leaks and unconfirmed reports. They are kept on purpose: they are where new directions first show up, and they are the best material for testing the AI's judgment. But each item must show how well supported it is, and that must be tracked as it changes.

- **Verified.** There is something checkable behind it: an official announcement, a public filing, a confirmed event, a paper that exists. *Verified* means the fact or record is confirmed. It does not mean a paper's findings, a company's forecast or everything a source claims is correct.
- **Unverified.** The key claim has no adequate independent confirmation yet: anonymous leaks, unfinished negotiations, community rumour, speculation.

Every rumour has a life: unverified, then confirmed, denied, or closed for lack of follow-up. The system keeps the source, the time, and each change of status with its reason.

- **Closing for lack of follow-up.** By default 60 days for product launches and leaks, 90 days for funding and acquisition talks, 180 days for policy and regulation. If the rumour names its own date, that date plus 30 days. A closed rumour reopens if new evidence arrives.
- **Repeated is not confirmed.** One leak repeated by ten outlets is one origin. Credibility counts independent origins, not reports.
- **Used, and marked.** An unverified report may be true or false, so it is kept and helps build the picture, but anything the AI writes from it names it as a report, carries a mark that it may be wrong, and loses the mark only if it is confirmed. Conflicting reports are shown together.
- **Checked before it is written.** A second model compares each new sentence of the AI's view with the reports it cites, and sends back what says more than they do. It checks that the AI is faithful to its sources; whether the source was right is decided later, when the outcome is known.
- **High-risk claims.** Accusations against individuals, major market rumours and similar items that could cause real harm can be kept in full while this is a personal tool. If WorldPulse is ever opened to others, an "unverified" label will not be enough and such items will need display limits.

When a rumour is recorded, the AI states how likely it thinks the claim is. When the outcome is known, that estimate is scored. The life of a rumour is a built-in exam for the AI (section 11).

## 8. The world model: how the AI "understands"

Today's models do not change their own weights while being used. "Continuous learning" here therefore means something specific: the AI maintains a world model **outside itself**, the structure in section 4, and reads and revises it every day. That structure is its long-term memory and its current state of belief, which is why it can be inspected and corrected.

### What understanding means here

Collecting and sorting is not understanding. We say the AI understands a story to the extent that:

- its expectations about what happens next turn out right;
- it knows how sure to be, so that claims it calls 70% likely come true about 70% of the time;
- it changes its mind properly when the evidence turns, without clinging or flip-flopping;
- what it learned from one story helps it with the next.

Each of these can be measured, and section 11 does.

### Borrowed from physical world models

A physical world model does not record frames. It learns how the world moves, so it can predict what comes next. WorldPulse carries that idea over to companies, technologies, policies and people.

| Physical world model | In WorldPulse |
| --- | --- |
| Holds a state, not a string of frames | Each thread has a state: its stage, who is involved, its momentum |
| Dynamics: how actions change the state | How events lead to events, e.g. a large funding round is often followed by hiring moves, rival responses and regulatory attention |
| Learns from prediction error | Each thread holds an expected next step; a new event is compared with it, and the gap is what drives revision |
| Predicts in an abstract space, not pixel by pixel | Predicts direction (accelerating, slowing, turning) at the thread and topic level, not exact details |
| Counterfactual simulation | "If this rumour is true, which threads are affected?" — so unconfirmed information has value before it is resolved |

### The learning loop

1. **Expect.** For each thread the AI writes down what it expects next.
2. **Observe.** New events arrive.
3. **Compare.** Each is marked expected, beyond expectation, against expectation or unanticipated (section 5).
4. **Revise.** A surprise means the AI's picture was off. It updates the thread's state and expectations, and on accumulated evidence proposes a revised topic narrative.
5. **Generalise.** Recurring regularities are written down as explicit **patterns** ("after X, Y tends to follow within about three months"), each with the cases that support and contradict it. Patterns can be revised and retired.
6. **Read its own record.** Before judging, the AI is shown how its past judgments turned out: what it got right and wrong, and where it has been overconfident.

Steps 5 and 6 are what separate learning from tidying. The experiment's central test is whether the same model, given its patterns and its own record, predicts better than it does without them.

**When a pattern and a thread's own history disagree.** The AI starts from the pattern as a base rate and adjusts for the specifics of the thread. A young thread with few events leans on the pattern; a thread with a long history leans on itself. A pattern with fewer than about five supporting cases is mentioned but not leaned on. Each disagreement is recorded — what the pattern said, what the history said, what the AI chose — so that over time the scoreboard shows which was right more often.

### Why this is also efficient

A thread's expected next step is reasoning already done. When an event matches it, nothing needs to be rethought. Effort goes where the expectation failed. So the cost of running WorldPulse follows the amount of surprise in the world, not the amount of news, and opening the product costs nothing because everything shown was worked out beforehand.

### Rules for connections

- Linking two things does not claim one caused the other.
- Only explicit relations enter a thread formally: the same company, the same product, the same research line, the same policy process.
- Possible links across fields start as tentative, are marked as the AI's inference, and can be withdrawn.
- Original events, sources and the history of every link are kept, so an error can be traced and fixed and does not grow through repeated summarising.

### Where this differs from the physical world, and its limits

The social world has no conservation laws. Its regularities are weak and depend on context. Observations are sparse and noisy and rarely repeat. Feedback can take months. People react to predictions about them. So the dynamics here are expressed as tendencies and probabilities, never as fixed rules, and calibration matters a great deal.

There is also a limit to what an external memory can do. It can make the AI better informed and better calibrated on the kinds of situation it has seen. It does not make the underlying model reason better. Finding where that boundary lies — which changes in the world can be handled by external structure and which would need the model itself to change — is part of what the experiment is for.

## 9. What it covers

The first stage narrows how much is built, not how far the product looks. Breadth can start shallow; depth grows over time.

| Domain | Depth at the start | Examples of topics |
| --- | --- | --- |
| **AI Technology** | Deep | Foundation Models & LLMs, Agents, World Models, Robotics & Embodied AI, Chips & Compute, Open Source & Tooling, Safety & Governance |
| **AI Finance & Investment** | Deep | Venture Funding, IPOs, M&A, Big Tech Capex & Earnings |
| **Medical AI** | Deep | Regulation, Clinical & Diagnostic AI, Drug Discovery, Health System Deployment |
| **General** | Shallow | Science, Macro & Markets, Policy |

The topic list is a starting point. The AI proposes additions and removals as the world changes, and a person confirms them.

**Sources.** Each domain starts with a small number of stable, trusted sources so that every part of the map is real and updates. Sources are official feeds and public interfaces: lab and company announcements, journals and preprints, regulatory filings and notices, established tech and health media, and developer communities. Expensive or gated sources (X, paid databases, sites behind login) are left out for now.

**Early signals are kept on purpose.** Developer activity, code releases, small leaks and market rumour are not ignored because they are not yet big news or because the party involved is small.

**Language.** English, for both sources and what the product shows. Chinese may be added later.

## 10. Asking questions

Browsing is the main experience. Asking comes second, in both priority and timing.

- A question is answered from the world model: the relevant topics, threads and events, cited so every statement can be followed to its sources.
- The answer keeps the same separation as everything else: what sources reported, and what the AI makes of it.
- When the world model does not hold the answer, it says so. It does not improvise from general knowledge and present that as part of the world model.
- An answer should arrive in seconds, because it draws on a few pre-digested thread summaries, not on raw articles.

## 11. How we know it works

Success is not measured by clicks or articles read. Each measure maps to one of the two goals.

| Measure | What it tells us | Goal |
| --- | --- | --- |
| Calibration | Of the rumours the AI called 70% likely, do about seven in ten come true? | AI understanding |
| Projection hit rate | How many of the AI's proposed directions and expectations came about? | AI understanding |
| Surprise rate | How often, and by how much, events contradict the AI's expectations, and whether that falls over time | AI understanding |
| Revision quality | Faced with counter-evidence, does it adjust properly, neither clinging nor swinging? | AI understanding |
| Gain from memory | Does the AI predict better with its patterns and its own record than without them? | AI understanding |
| Lead time | For a thread: the gap between the AI creating it and the first report on it by a reference outlet | AI understanding |
| Connection accuracy | Are events merged, and assigned to threads, correctly? | Both |
| Miss rate | The share of reference-outlet stories each week with no matching event, plus stories you report as missed | Both |
| Cognitive efficiency | In the same time, how many fields' changes can you take in? | Product |
| New directions found | Did it show you a field or direction you had not been following? | Product |
| Background reuse | With long use, do you need less and less re-explaining of what you already know? | Product |

**Reference outlets.** "Mainstream coverage" means a fixed list per domain, taken from sources already collected: Techmeme and CNBC for AI technology and finance, STAT for medical AI, BBC for general. Lead time is measured per thread, not per event: WorldPulse reads the same outlets it is compared with, so it can only be early on stories it assembled from early signals such as papers, code releases and filings.

Three honest caveats:

- The understanding measures need months. A rumour may take 30 to 90 days to resolve, and fewer than about fifty resolved cases is noise. Public prediction-market questions can supplement them: they resolve faster, have clear criteria, and provide the market's own probability as a baseline.
- A score belongs to one model and one version of its instructions. Changing either starts a new series.
- History imported in bulk does not count. The AI must commit to a judgment before the outcome exists in the system.

## 12. Personalisation without a bubble

Personalisation changes how information is arranged, ranked and explained. It does not narrow what you can reach.

- You can set the domains, topics, companies and technologies you follow, your reading time, and how much depth you want.
- Over time the system learns what you already know: familiar fields show only what is new; unfamiliar ones get a short explanation.
- Important global changes and new cross-field signals stay visible even when they fall outside your past interests.
- Two views are always one switch apart: your personalised overview, and the complete structure.
- Each thread can say why it is being shown.
- Preferences can be changed or reset at any time.

While there is one user, this stays light. Preferences and reading history are still stored apart from the world model, so that several users could one day share the same world.

## 13. Principles

1. **Collect widely, present simply.** Coverage grows behind the scenes; the front does not get heavier.
2. **Structure before lists.** Information is arranged in levels and storylines, not stacked as articles.
3. **Connection before isolation.** Show how events relate and how they continue.
4. **Change before totality.** Show what is new since the last visit first.
5. **Abstract above, specific below.** Every summary reaches down to events and sources; every change note is concrete.
6. **Credibility in the open.** Verified and unverified are distinguished, and status is tracked over time.
7. **Facts apart from views.** Sources, AI judgments and AI projections are stored and shown separately, traceable and correctable.
8. **Organise, don't adjudicate.** The system arranges and offers its view; it does not decide for you what has value, and it explains what it chose to show.
9. **Personal, not closed.** It learns preferences while keeping other fields and unknown directions in reach.
10. **Effort follows surprise.** Thinking is done ahead of time and spent where expectations failed, so reading is instant and running it stays cheap.
11. **Minimal throughout.** Every feature exists to lower the cost of understanding the world.

## 14. What it is not, for now

- Not a news reader or a feed. There is no endless list to scroll.
- Not a single-field product. The wide view is the point, even where it is shallow.
- Not an oracle. Its projections are labelled, scored, and often wrong; the score is shown.
- Not a chat assistant. Asking is a secondary way into the same structure.
- Not multi-user, commercial or public. No accounts, payments, licensing or legal risk controls yet.

## 15. Roadmap

Each stage tests one assumption. The next begins only when the previous one holds.

| Stage | What is built | What it tests |
| --- | --- | --- |
| **M0 · Prototype on real data** | Two weeks of real events from all domains, arranged by the AI and corrected by hand into the full structure; a clickable view of it beside a plain chronological list. | Does the layered structure really let you grasp the main changes faster? It also yields a hand-checked standard for "what a good thread looks like". |
| **M1 · Collection runs by itself** | Daily automatic collection; reports of the same thing merged into events; events filed under topics; alerts when collection fails. | Are events captured and merged correctly, at an acceptable cost? |
| **M2 · The AI maintains the structure** | Events assigned to threads; thread state and topic narratives kept current; live "since your last visit" with bubbling notes; a way to correct mistakes. | Is the accuracy of the connections good enough to trust? |
| **M3 · Judgment and projection** | Rumour lifecycle; credibility estimates; expectations and surprise marks; projections log; patterns and the AI reading its own record; the scoreboard. Asking questions and content alerts arrive here. | Do calibration, hit rate and lead time improve over time? |
| **M4 · Widening** | More sources in the existing domains; tentative cross-field links; the data behind personalisation. New domains follow once this is shown to work. | Long-term value, and discovery of new directions. |
| **M5 · Interface** | The redesign of the display, postponed until the world model behind it is settled. Until then the existing interface is kept working and unchanged. | Does the finished product deliver the five-to-ten-minute check-in? |
| **M6 · Opening up (optional)** | Multiple users. | Decided by how well personal use has gone. |

M0 and M1 are specified in `IMPLEMENTATION_PLAN_M0_M1.md`; M2 onward in `IMPLEMENTATION_PLAN_M2_PLUS.md`. (Roadmap revised 16 Nov 2026: the interface phase was added and opening up moved from M5 to M6.)

**How it runs for now.** On the owner's Mac, once a day, with the AI work done through Claude Code. From M3, judgments need to come from one fixed model for the scores to mean anything; that is done by pinning the model. Whether a paid model service replaces Claude Code is decided at the end of M3, from measured cost and reliability.

## 16. Built so it can grow

These cost little now and avoid a rebuild later.

| Kept open | What we do now | What it enables later |
| --- | --- | --- |
| World model apart from user data | The structure is a shared layer; preferences, reading history and visits are a user layer | Many users sharing one world model |
| Complete source records | Every item keeps its source, link, fetch time and how it was obtained | Copyright and licence review; replacing sources |
| Written credibility rules | The criteria for verified and unverified are explicit | Responsibility boundaries and display limits when public |
| Judgments and projections on record | Each has a time stamp, a model and a reason | Showing credibility to others; accumulating evaluation data |
| Explainable display | Each thread records why it is on the home page | Transparent personalisation for many users |
| Interface between data and display | The front end talks to the data only through an interface | Web, app, notifications, external access |

Things that would be needed for a public version and can wait: paywalls and content licensing, legal risk controls for unverified information, proof of a business model.

## 17. Where this sits in AI research

The experiment goal lies where several research directions meet. WorldPulse can be a product and, at the same time, a living evaluation of how well an AI understands the real world.

| Direction | State of the field | Where WorldPulse fits |
| --- | --- | --- |
| Continual learning | July 2026 work frames continual learning as improving as the world changes, and finds that different kinds of change need different kinds of update, some in the weights and some not ([arXiv 2607.07847](https://arxiv.org/abs/2607.07847)) | Takes the external-memory route and can show which changes in the world it suffices for |
| Agents learning from experience without retraining | Systems that distil reusable strategies from past successes and failures into a memory the agent consults ([ReasoningBank](https://arxiv.org/abs/2509.25140)) | The patterns store and the AI reading its own record (section 8) |
| Long-term agent memory, temporal knowledge graphs | Relations carry validity periods; two clocks record when something happened and when the system learned it ([The Neural Maze](https://theneuralmaze.substack.com/p/building-agent-memory-with-knowledge)) | The same two-clock idea underlies sources, rumour status and visits. We borrow the idea, not the graph database |
| AI forecasting evaluation | ForecastBench asks only about events that have not happened yet; leading systems are now reported as roughly level with expert forecasters on some question types, with wide uncertainty and open disputes ([FRI](https://forecastingresearch.substack.com/p/ai-models-have-likely-reached-parity)) | The rumour lifecycle and projections log are a private version of this. The difference: WorldPulse also asks the AI to find the questions worth predicting |
| World models | Usually means models that simulate physical environments, for video and robotics | WorldPulse is a cognitive world model of human affairs: related, not the same. Physical world models are also one of the threads it follows |
| Automated science, hypothesis generation | Work on AI proposing and testing scientific hypotheses | The projection layer proposes checkable directions from cross-field signals, about the world at large and not one discipline |

In this document "world model" means the cognitive world model WorldPulse maintains, unless stated otherwise.

## 18. Risks

- **Wrong connections piling up.** Stringing unrelated events together manufactures trends that don't exist. This is the most serious technical risk. Answer: the connection rules in section 8, permission to leave events unattached, and keeping facts apart from views.
- **Hollow summaries.** With few sources the AI tends to produce statements that are true and useless ("several countries are adjusting policy"). Answer: every summary point must rest on events; change notes are assembled from recorded changes.
- **Trust in familiar fields.** You will spot errors and gaps first where you know the most. Every field needs a minimum standard: fewer threads are acceptable; wrong or empty ones are not.
- **The AI reinforcing itself.** A judgment treated as a fact, or repetition mistaken for confirmation. Answer: three kinds of content stored apart; credibility counted by independent origin.
- **Judging with hindsight.** If the AI can see an outcome before recording its view, its scores are meaningless. Answer: judgments are committed before outcomes enter the system; imported history never counts.
- **Cost of running.** Reading everything deeply would be slow and expensive. Answer: effort follows surprise; most items are handled cheaply or by plain code.
- **Cost of sources.** Some communities and databases are expensive or closed. Answer: start with free, stable sources.

## 19. Decisions and open questions

**Decided**

| Question | Decision |
| --- | --- |
| Who writes topic narratives, and how often? | The AI proposes, a person confirms. Not on a schedule: a revision is proposed when evidence against the current narrative has accumulated, and handled in a weekly review. Every version is kept. |
| Probability or levels for credibility and projections? | Stored as a probability, which scoring requires. Shown as a level, with the number available on demand. |
| Which domains and sources first? | Section 9; the verified source list is in the implementation plan. |
| When is a rumour closed for lack of follow-up? | Section 7. |
| How visible is the AI's view? | Shown beside the facts, clearly labelled, with reasoning and track record (section 6). |
| Can you ask it questions? | Yes, second to browsing, answered only from the world model (section 10). |
| How is it used? | One check-in a day, five to ten minutes, laptop first (section 3). |
| Language? | English; Chinese possibly later. |
| What counts as mainstream coverage? | A fixed list of reference outlets per domain; lead time measured per thread (section 11). |
| What counts as a surprise? | A written rubric built on one test: did the event force a change to the thread's state or expectations? Four marks (section 5). |
| Pattern or the thread's own history? | Pattern as base rate, adjusted for the thread; every disagreement recorded and scored (section 8). |
| Notifications between check-ins? | Operational alerts from M1. Content alerts from M3, at most one a day, only for heavy changes (section 3). |

**Still open**

None at present. New questions are added here as they come up.

## 20. Glossary

| Term | Meaning |
| --- | --- |
| Domain | The largest grouping of the map, above the layers. |
| Topic (L1) | A sub-field of a domain, with a narrative. |
| Narrative | A topic's short account of where that sub-field stands. |
| Thread (L2) | One continuing story about an identifiable subject. |
| Event (L3) | One thing that happened, stored once. |
| Source (L4) | An original item supporting an event. |
| Fact / Judgment / Projection | What a source said / what the AI thinks it means / what the AI expects. |
| Expected next | A thread's recorded expectation, written before the events it is compared with. |
| Surprise | An event that forces a change to a thread's state or expectations: against, beyond, or unanticipated. |
| Reference outlet | An outlet on the fixed per-domain list that stands for mainstream coverage. |
| Pattern | A regularity the AI has written down, with supporting and contradicting cases. |
| Verified / Unverified | Whether the fact or record itself is confirmed. |
| Bubbling | A change low in the structure showing as a note on the levels above. |
| World model | The whole maintained structure, serving as the AI's external memory. |
