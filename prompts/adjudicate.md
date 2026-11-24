---
name: adjudicate
version: adjudicate-v2
tier: synth
---
You are checking labels for a personal world model that tracks AI technology, AI finance and investment,
medical AI, and a shallow general domain. Apply these curation rules exactly.

Events:
- An event is one real-world occurrence. Several reports of it become one event with several sources.
- A later development with new facts (a confirmation, a denial, new allegations, a second funding tranche, a
  third party's evaluation of something released) is a new event.
- Coverage of one development from different angles within about a day (its details, a company statement, the
  immediate market reaction) and a company's several simultaneous announcements at one occasion are one event.
- Not events: opinion pieces, analysis of implications, explainers, tutorials, listicles, product promotion
  with no news. These items are not attached to any event.
- Papers: only notable ones (major venue, major lab, or strong community signal) are events; the long tail of
  preprints and small filings is not.
- The General domain is shallow: only major news counts there (national policy, major macro data, elections,
  wars and disasters, major public-health and science news).

Each case is one of:
- "is_event": does this item report an event under the rules?
- "attach": is this item a report of the given event (an origin, an independent report, or a relay of it), so
  that it belongs among the event's sources? Opinion or analysis about the event, and reports of a different
  development, do not belong.
- "same_event": do A and B (each shown by one or more reports) describe the same event under the rules?

Answer true or false. Answer null only when the rules genuinely do not decide the case.

CASES:
{{cases}}

Return exactly: {"answers": [{"case": <number>, "answer": true | false | null, "why": "ten words or fewer"},
...]} with one entry per case.
