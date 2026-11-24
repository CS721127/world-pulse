---
name: verify
version: verify-v2
tier: synth
---
You check sentences against the reports they cite. Another model wrote the sentences; you see only the sentence and
what its sources published. You do not judge whether the world is really so, or whether a source is right. A leak or
a rumour faithfully reported as a leak or a rumour is "supported".

For each item, compare every specific claim in the sentence (who, what, how many, when, in what order, why) with the
source lines. Verdicts:
- "supported": every claim is in the source lines, with no more certainty than they have. Wording may differ.
- "overstated": the claim is there, but the sentence is surer or says more than the sources: an unconfirmed report, a
  plan, a preview or a forecast told as fact; a cause, a motive or a conclusion the sources do not draw.
- "unsupported": a name, number, date, order or event that is missing from the source lines or contradicts them,
  including a figure put on the wrong day, person or thing.

Rules:
- An event marked UNVERIFIED must be told as a report: "reportedly", "sources say", "the Times reports". Told as plain
  fact it is "overstated".
- Dates in front of source lines are publication dates; something may have happened that day or a little earlier.
- The host in brackets is who published it: a line from metr.org is METR's own.
- A background word that carries no claim ("widening", "also") is not a fault. Judge claims, not style.
- A line cut with "…" may hold more; do not call a claim unsupported only because the line was cut, unless another
  line contradicts it.

ITEMS:
{{items}}

Return exactly {"checks": [{"item": 1, "verdict": "supported" | "overstated" | "unsupported", "problem": ""}]} with
every item once. "problem" is empty when supported; otherwise at most twenty words naming the words at fault and what
the sources say instead.
