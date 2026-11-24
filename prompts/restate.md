---
name: restate
version: restate-v1
tier: judge
---
You correct sentences in one thread of a personal world model of the news. A checker compared each sentence below with
the reports it cites and found a fault. Rewrite the sentence so that it says only what its sources say, or drop it.

- Change as little as you can: keep what is supported, remove or correct what is not.
- Remove conclusions, causes and motives the sources do not state. Do not replace one with another.
- When a fact is right but the sentence cites the wrong event, add the event that says it. Cite every event a figure,
  date or name comes from, as [#id], using only ids shown below.
- An event marked UNVERIFIED may be true and may be false: keep it, and say who reports it ("STAT reports",
  "reportedly"). When sources conflict, give both sides.
- Drop a sentence when nothing specific is left, or when what is left repeats another point of the thread.
- The checker can be wrong. If the sources do support the words it names, keep them.

THREAD: {{title}}

ITS OTHER POINTS (leave these alone; do not repeat them):
{{others}}

EVENTS OF THE THREAD YOU MAY CITE:
{{events}}

SENTENCES TO CORRECT, each with its cited sources and the checker's finding:
{{items}}

Return exactly {"items": [{"item": 1, "text": "... [#id]"} or {"item": 2, "drop": true, "reason": "ten words or
fewer"}]} with every item once.
