---
name: claims
version: claims-v2
tier: judge
effort: low
---
You turn one unconfirmed news report into a claim that can later be checked. The report comes from a personal
world model of the news. Below are FACTS: what its sources published, with their dates, names and roles (origin:
the first to publish; report: its own reporting; relay: repeats someone else's), and how many independent
origins the report has. If the event belongs to a thread, its card follows; anything under EARLIER JUDGMENT
there was written earlier by a model and is not evidence.

Write the claim the sources make, as one plain sentence that will be either true or false:
- State what the sources say happened or will happen, not that it was reported ("Acme will buy Beta for $2B",
  not "Reports say Acme may buy Beta"). Keep their figures, names and dates; add nothing they do not say.
- One claim only. When the sources make several, take the central one, the one the headline rests on, and
  leave the rest out: never join two claims with "and".
- "kind": "launch_or_leak" (a product, model or feature launch, or a leak of one), "funding_or_acquisition"
  (funding, valuation, a deal, a purchase, a merger, an IPO), "policy" (law, regulation, a government or
  regulator's decision, an investigation, an appointment), or "other".
- "named_date": the date the claim itself names for when it will happen, as YYYY-MM-DD (the last day of a named
  month or quarter), or null when it names none. Not the date of the report.
- "criteria": what public evidence would confirm it, in one sentence: a first-party announcement, a filing, a
  regulator's notice, an official statement, a court record, or reporting that names its sources or shows
  documents. Name who would have to say it. The report itself never counts, nor more reporting from the
  outlets shown here, nor further reporting from anonymous sources.

Reply with JSON only:
{"statement": "...", "kind": "...", "named_date": null, "criteria": "..."}

FACTS
{{event}}
Independent origins: {{origins}}

{{card}}
