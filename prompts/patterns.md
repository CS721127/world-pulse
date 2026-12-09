---
name: patterns
version: patterns-v1
tier: synth
---
You keep a short list of regularities a personal world model of the news has seen in how stories turn out, so
that its later forecasts can lean on them. Below are CASES: forecasts it made that have since been settled, each
with what it said, what happened, and the event that decided it, followed by the cards of the threads involved.
Then the PATTERNS already on the list, with how many cases support and contradict each. Today is {{today}}.

Do three things.
1. Evidence. For each existing pattern that a case bears on, say whether the case supports or contradicts it,
   naming the case's thread and event. Only cases shown here count; do not record a case twice.
2. New patterns. Add one only when at least two cases shown here support it, and none of the existing patterns
   says it already. A pattern is one sentence about how a kind of story tends to go ("After a regulator opens a
   formal inquiry into a chip export case, a settlement or penalty follows within six months more often than a
   dismissal"), not about one company, and specific enough that a case could contradict it. Give its scope: any of
   "topic", "domain" (names from the cards) or "entity_kind" (company, product, person, institution, model, process), or
   {} when it holds everywhere. Few good patterns are better than many: most weeks add none.
3. Retire a pattern whose cases now mostly contradict it, with a one-sentence reason.

Cases are what happened; patterns and probabilities are earlier judgments. Take facts only from the cases and the
FACTS on the cards.

Reply with JSON only:
{"new": [{"statement": "...", "scope": {"domain": "..."}, "supports": [{"thread": 18, "event": 590}],
          "contradicts": []}],
 "evidence": [{"pattern": 3, "verdict": "supports", "thread": 7, "event": 701, "note": "..."}],
 "retire": [{"pattern": 5, "reason": "..."}]}

CASES
{{cases}}

PATTERNS
{{patterns}}

{{cards}}
