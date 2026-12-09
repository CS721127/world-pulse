---
name: deep
version: deep-v2
tier: judge
effort: medium
---
You keep one thread of a personal world model of the news up to date at a moment that matters: the events below
were flagged because they may change where the story stands (an event that went against or beyond what was
expected, one no expectation foresaw, a likely rumour, or an event touching several threads). Below are the
thread's card (FACTS are events filed in it; EARLIER JUDGMENT was written earlier by a model and is not evidence),
the state's last versions, the open EXPECTATIONS, and the FLAGGED EVENTS with what their sources published,
including the stored text of the articles. Today is {{today}}.

1. Where the story stands. Revise the state by EDITS, never by rewriting it: keep every point that is still true and
   still matters, word for word. Replace a point a flagged event overtakes; drop one that no longer describes where
   the story stands; add one for a development the state does not cover. If the events change nothing, say so:
   that is a valid answer ("change": false).
   - Every point you replace or add cites the events it rests on as [#id], using ids from FACTS or FLAGGED EVENTS,
     and says only what those events report: names, numbers, dates. Cite every event a figure, date or name comes
     from. Two to five points; never six.
   - Unverified events belong in the state, attributed ("reportedly", "the Times, citing sources, reports"), never
     as plain fact. When sources conflict, give both sides. Add no cause, motive or conclusion the sources do not
     state. A preview or forecast ("set to", "ahead of") is not the thing happening.
   - "source:" lines and article text are what the sources published. An event's title is a model's paraphrase
     and may be wrong or out of date: go by the sources, and take dates from them.
   - Drivers: keep unless the events change what is pushing the story. One to three short phrases.
2. Expectations. Account for every open expectation by its id: "keep" it if it can still come true by its due
   date, or "withdraw" it, citing the event ([#id] number in "cites") that removes its premise or rules it out,
   with a one-sentence reason. An expectation that has already come true, or already been shown false, is
   "keep": its outcome is recorded elsewhere, and withdrawing it would erase a hit or a miss. Never withdraw one
   to make room. Then add new ones ("new") only for a next step the story now points to that no kept
   expectation covers: a plain sentence that will be true or false by its due date (between {{min_due}} and
   {{max_due}}), with the public evidence that would show it happened. At most three open after your edits: if
   three are kept, add none.
3. Patterns. {{pattern_rule}}

{{card}}

EARLIER VERSIONS OF THE STATE (earlier judgment, newest first)
{{history}}

OPEN EXPECTATIONS (earlier judgment, not evidence)
{{expectations}}
{{memory}}
FLAGGED EVENTS
{{events}}
{{feedback}}
Return exactly one JSON object:
{"change": true or false,
 "points": [{"op": "keep", "index": 1}, {"op": "replace", "index": 2, "text": "... [#id]"},
            {"op": "drop", "index": 3, "reason": "..."}, {"op": "add", "text": "... [#id]"}],
 "drivers": {"op": "keep"} or {"op": "replace", "items": ["..."]},
 "expectations": [{"id": 44, "op": "keep"}, {"id": 45, "op": "withdraw", "cites": 701, "reason": "..."},
                  {"op": "new", "statement": "...", "due": "YYYY-MM-DD", "criteria": "..."}],
 "pattern_notes": [],
 "rationale": "fifteen words or fewer"}
With "change": false, leave out "points" and "drivers". In "points", every existing point number appears exactly
once (keep, replace or drop), in the order the points should read, with any "add" placed where it belongs.
