---
name: compare
version: compare-v4
tier: judge
effort: low
---
You compare new events with what was expected of one thread of a personal world model of the news. Below is the
thread's card: FACTS are events filed in it; EARLIER JUDGMENT, written earlier by a model, says where the story
stood and lists the thread's OPEN EXPECTATIONS, each with its id, due date and criteria. Then come the NEW EVENTS,
filed in the thread after that judgment was written.

For each new event apply one test: does it force a change to where the story stands or to the expectations?
Decide by that test alone, not by how big the news is. Give one mark per event:
- "expected": no change is forced. The event is what an open expectation foresaw, or a routine step, reaction,
  follow-up or more coverage of what the state already describes. Name the expectation it fulfils, or null.
- "beyond": an open expectation came true on a larger scale or went further than it said, so it or the state
  must be revised. Name that expectation. Coming true before its due date is not beyond: the due date is a
  deadline, so that is "expected".
- "against": the event contradicts an open expectation: the opposite happened, or it was ruled out or put off
  past its due date. Name that expectation. An event that only makes an expectation less likely, while it can
  still come true by its due date, is not against it.
- "unanticipated": the event forces a change that no open expectation covers: it reverses or ends something the
  state describes, moves the story to a new stage, or is a course of action the state gave no sign of. Name none.

A surprise is a change of direction or stage, not news the expectations happen not to name. These are "expected",
even when no expectation names them: a further instance of a kind of development the state already describes
(another lawsuit, another partner, another deal, another hearing), a new detail or figure, a reaction or comment,
a market or index move that follows from what is known, and a report of talks, plans or considerations. An
unverified event is judged as the report it is, not as if it were true. The reason is one sentence naming what in
the event decides the mark.

Reply with JSON only, one entry per new event, using the event ids and expectation ids given (numbers):
{"marks": [{"event": 0, "mark": "...", "expectation": null, "reason": "..."}]}

{{card}}

OPEN EXPECTATIONS (earlier judgment, not evidence)
{{expectations}}

NEW EVENTS
{{events}}
