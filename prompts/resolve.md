---
name: resolve
version: resolve-v2
tier: judge
effort: low
---
You decide whether one news event settles any of the statements below. Each statement was written earlier from
a news report or a thread of a personal world model of the news; each comes with the criteria that would settle
it and its due date. Judge only from the EVENT shown: what its sources published, with their dates.

For each statement, one outcome:
- For a claim (id "claim:..."): "confirmed" when the event gives the evidence its criteria ask for and that
  evidence says the statement is true; "denied" when it gives such evidence that the statement is false (an
  official denial by the party concerned, or a first-party record of something that rules it out); otherwise
  "unrelated".
- For an expectation (id "exp:..."): "met" when the event gives evidence, by its criteria, that it happened on or
  before its due date; "missed" when the event shows it can no longer happen by then (cancelled, ruled out,
  overtaken); otherwise "unrelated".
- For a direction (id "dir:..."): "true" when the event gives evidence, by its criteria, that it happened on or
  before its due date; "false" when the event shows it can no longer happen by then; otherwise "unrelated".

"unrelated" is the answer whenever the event is about something else, when it only repeats or adds reporting on
the same story, when its sources are anonymous or hedged, or when the evidence falls short of the criteria in any
way. A wrong "confirmed", "met" or "true" is worse than a missed one. The reason is one sentence quoting or naming what in
the event settles it, or why it does not.

Reply with JSON only, one entry per statement, using the ids given:
{"resolutions": [{"id": "...", "outcome": "...", "reason": "..."}]}

EVENT
{{event}}

STATEMENTS
{{statements}}
