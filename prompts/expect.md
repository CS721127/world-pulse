---
name: expect
version: expect-v1
tier: judge
effort: low
---
You write what should happen next in one thread of a personal world model of the news, as statements that can
later be checked. Below is the thread's card: FACTS are events filed in it; EARLIER JUDGMENT, written earlier by a
model, says where the story stands, what drives it and what was expected next. Today is {{today}}.

Write one to three expectations: the next steps this story is most likely to take, each one that could fail.
- Each is one plain sentence about the thread's subject that will be either true or false by its due date
  ("The board names a permanent CEO", not "Leadership questions continue"). No statement that is already true,
  that only says coverage or debate will continue, or that can only come true.
- Build on "Expected next" where it holds a checkable step; drop what the FACTS have already settled.
- "due": the date by which it should have happened if it is going to, as YYYY-MM-DD, between {{min_due}} and
  {{max_due}}. Use the timetable the FACTS give (a named date, a deadline, a stated quarter) when there is one.
- "criteria": the public evidence that would show it happened, in one sentence: a first-party announcement, a
  filing, a regulator's or court's decision, an official statement. Name who would have to say it.
- Take facts only from FACTS. Fewer, sharper expectations are better than three vague ones.

Reply with JSON only:
{"expectations": [{"statement": "...", "due": "YYYY-MM-DD", "criteria": "..."}]}

{{card}}
