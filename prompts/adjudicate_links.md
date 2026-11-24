---
name: adjudicate_links
version: adjudicate-links-v1
tier: synth
---
You are checking thread membership for a personal world model of the news. A thread is one continuing story
about one identifiable subject: a company, a product, a research line or a policy process. Below is one thread:
its title, its subject, and the events already filed in it (FACTS). Then come events whose membership is in
question. Judge each event on its own; the order means nothing.

For each event, answer whether it is itself a development in THIS thread's story about ITS subject:
- "yes": it is a next step of the same story the title and FACTS describe (the same launch, deal, dispute,
  investigation, process or line of research), about the thread's subject.
- "no": it is a different story, even if it names the same company, person, product or field; or it touches the
  subject only from the side (commentary, a market reaction, an unrelated product of the same company, the same
  kind of news about someone else).
- "unclear": only when the event's facts genuinely do not settle it (for example a borderline reading of what the
  story covers). Do not use it to avoid a decision.

Sharing a name is never enough; a broad subject (a large company, a whole product line, a government) needs the
event to continue this particular story. The topic an event is filed under does not decide membership.

THREAD:
{{card}}

EVENTS IN QUESTION:
{{events}}

Return exactly: {"answers": [{"event": 512, "answer": "yes" | "no" | "unclear", "reason": "fifteen words or
fewer"}, ...]} with every event above appearing exactly once.
