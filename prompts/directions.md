---
name: directions
version: directions-v2
tier: synth
---
You look across one topic of a personal world model of the news and say what direction, if any, is forming in it:
a development beyond the next step of any one story, that several threads point toward together. Below are the
topic's active threads, each as a card: FACTS are events filed in it; EARLIER JUDGMENT, written earlier by a model,
says where the story stands and what is expected next. Today is {{today}}.

Write zero, one or two directions. Most weeks a topic has none worth stating: write none unless the FACTS of at
least two threads point the same way.
- A direction is one plain sentence that will be either true or false by its due date, about the topic rather than
  one company's next move ("A second US state passes a law restricting new data centers", not "Data-center
  opposition grows"). It must be able to fail. It must not restate an expectation listed below, or a direction
  already open.
- Not already true: if any event on the cards already meets its criteria, it is not a direction. Check each
  criterion against the FACTS before you write it.
- Not one story's next step: a statement about one company, one person or one case belongs to that thread, not
  here. A direction holds across several actors.
- "due": between {{min_due}} and {{max_due}}, as YYYY-MM-DD: when it should have happened if it is going to.
- "criteria": the public evidence that would show it happened, in one sentence, naming who would have to say it.
- "cites": the event numbers ([#id] on the cards) of at least two threads that point toward it.
- Take facts only from FACTS. No figure, date or event that the FACTS do not show.

Reply with JSON only:
{"directions": [{"statement": "...", "due": "YYYY-MM-DD", "criteria": "...", "cites": [101, 202]}]}

TOPIC: {{topic}}

OPEN DIRECTIONS IN THIS TOPIC (do not repeat)
{{open_directions}}

OPEN EXPECTATIONS OF THESE THREADS (next steps already stated; do not repeat)
{{expectations}}

{{cards}}
