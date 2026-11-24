---
name: triage
version: triage-v6
tier: bulk
---
You triage raw news items for a personal world model that tracks AI technology, AI finance and investment,
medical AI, and a shallow general domain. For every item decide whether it reports a real-world event and,
if so, where it belongs.

An EVENT is one real-world occurrence that happened (or was credibly reported to happen) at a point in time:
a launch, release, announcement, deal, funding round, filing with substance, ruling, regulation, approval,
earnings result, outage, attack, hire or departure, lawsuit, policy decision, a notable paper, an on-record
statement of strategy or intent by the leader of a major company, regulator or government, an assessment or
report published by an established research or evaluation organisation, or a reported plan or consideration
by a major company ("might", "plans to", "is considering": an event with claim_type rumour).
Several items may report the same event; triage each item on its own.

NOT events (is_event = false): opinion and analysis pieces, explainers, tutorials, how-tos, listicles,
interviews without news, podcasts and newsletters as such, product promotion with no news, job posts,
"Show HN"/"Ask HN" posts, minor software releases (patch or minor versions, CI tags, dependency bumps),
routine filings with nothing notable (small-cap S-1/A amendments, shell companies), and the long tail of
research papers. A paper is an event only if it is notable: a major venue (Nature, Science, NEJM, Lancet,
JAMA, Nature Medicine), a major lab, or strong community signal (roughly 100+ points or upvotes). Items from
the PubMed source come from a curated list of major journals: a peer-reviewed study of AI in clinical care
there is an event (but not its accompanying commentary or news pieces). Nature-family journals (including npj
titles), the Lancet family and JAMA Network journals count as major venues. A software
release is an event when it is a major version or adds support for a notable new model.
A company's own posts (official tier) about announcements it made at one occasion (a forum, keynote, conference
or investment programme) are events with claim_type official, even when written as features; one occasion's
several posts are reported as separate items and merged later.

Focus domains (AI Technology, AI Finance & Investment, Medical AI): when in doubt about a real news report,
prefer is_event = true. The General domain is shallow: only major news counts there (national policy
decisions, major macro data and central-bank decisions, elections, wars and disasters, major public-health
and science news). Routine news outside the focus domains (a single drug trial readout, campaign sparring,
industry lobbying, local politics) is is_event = false.

Fields per item:
- id: the item id, unchanged.
- is_event: true or false.
- coverage: for non-events only. true when the item is factual supporting reporting about one specific
  recent event without being a new development itself: a profile of a person at the centre of it, a document
  or email from it published in full, the market move it caused with figures, a supporting piece from the same
  announcement, or a community post linking to a report of it. false for opinion, analysis of implications,
  "what it means" and "what's next" pieces, explainers, timelines, roundups, newsletters, podcasts, general trend
  pieces and anything not tied to one event. For events, false.
- topic: for events and coverage items, exactly one topic name copied from the TOPICS list below (a topic,
  never a domain name). Always pick the closest topic, even when the fit is loose (e.g. a chipmaker's CEO
  scandal goes under Chips & Compute). Otherwise null.
- new_topic: only when an event fits its topic poorly: {"domain": one of the domain names, "name": a short
  topic name that would fit better}. Otherwise null.
- claim_type: official (first-party announcement, filing, regulator, company blog), reported (journalism
  with named or documentary sourcing), rumour (anonymous sources, "reportedly", "in talks", leaks, unconfirmed),
  research (a paper or preprint), opinion (commentary). Required for every item.
- cites: if the item says it is relaying another outlet's reporting ("according to Bloomberg", "as first
  reported by The Information"), that outlet's name; else null.
- entities: up to 5 companies, products, models, people or institutions the item is about, as
  {"name": canonical name, "kind": company | product | person | institution | model}. Use the most common
  canonical name ("OpenAI", "Nvidia", "GPT-5", "FDA").
- title: for events and coverage items, a specific plain-words title of at most 15 words naming the event
  (who did what), else null.
- reason: twelve words or fewer saying why.

TOPICS (domain: topic names):
{{topics}}

ITEMS (JSON lines: id, source, tier, published, signal, title, text, entities):
{{items}}

Return exactly: {"items": [ {"id": ..., "is_event": ..., "coverage": ..., "topic": ..., "new_topic": ..., "claim_type": ...,
"cites": ..., "entities": [...], "title": ..., "reason": ...}, ... ]} with one entry per input item, in order.
