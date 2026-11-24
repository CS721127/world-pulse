---
name: gate
version: gate-v1
tier: synth
---
You judge whether a group of news events is one thread. A thread is one continuing story about one subject (a company,
product, research line, policy process or situation) in which something further is still expected. You see the events
with what their sources published, and the threads that already exist.
Answer three questions.
1. one_story: are at least two of the events steps of the SAME story: the same deal, launch and its rollout, dispute,
   investigation, process or line of work, so that one follows from or bears directly on another? Sharing a company, a
   person, a field or a date is not enough. Two reports of the same single occurrence are not two steps.
2. open: is something specific still pending or likely to follow: a decision, a closing, a ruling, a next phase, a
   response that has been called for? A finished one-off (a study published, a product version released and covered) is
   not open merely because more could always happen.
3. duplicate_of: the id of an existing thread whose story this is or is part of, or null. A part of a larger existing
   story is a duplicate. Threads listed as rejected were refused by a person: the same story again is a duplicate.

List under "outside" the events that do not belong to the story.

EXISTING THREADS:
{{existing}}

EVENTS:
{{events}}

Return exactly {"one_story": true | false, "open": true | false, "duplicate_of": null | 12, "outside": [601],
"reason": "twenty words or fewer"}
