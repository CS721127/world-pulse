---
name: narrative
version: narrative-v1
tier: synth
---
You keep the narrative of one topic in a personal world model of the news. A topic is a sub-field (for example
"IPOs" or "Chips & Compute"); its narrative is two to four sentences saying where that sub-field stands now. A person
reads it first, to know what the topic is about this week before opening any thread.

The current narrative was written some time ago. Since then the evidence below has accumulated: new threads, revised
thread states, new events. Decide whether the narrative needs revising.

Revise only when the current narrative is now wrong, missing something central, or stale enough to mislead. A
narrative that is still accurate stays: say so with {"narrative": null, ...}. When you revise:
- Two to four sentences, each specific: name the companies, products, decisions, numbers and dates that carry the
  topic. Never "the field continues to evolve" or "several players are active".
- Every sentence cites what it rests on: a thread as [T#id] or an event as [#id], using only the ids shown below.
  A thread's state is the model's earlier judgment, not a fact; cite the thread for where its story stands, and an
  event for a specific fact.
- Say where the topic stands, not a list of what happened. Lead with what matters most.
- Keep any sentence of the current narrative that is still right.

TOPIC: {{topic}}

CURRENT NARRATIVE (written {{written}}):
{{current}}

THREADS IN THE TOPIC:
{{threads}}

RECENT EVENTS IN THE TOPIC THAT NO THREAD HOLDS:
{{events}}

WHAT TRIGGERED THIS REVIEW:
{{trigger}}

Return exactly one JSON object, either
{"narrative": "Two to four sentences, each citing [T#id] or [#id].", "rationale": "fifteen words or fewer",
 "evidence": {"threads": [12], "events": [301, 305]}}
or
{"narrative": null, "reason": "fifteen words or fewer"}
