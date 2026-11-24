---
name: consolidate
version: consolidate-v1
tier: judge
---
Each numbered pair below shows two provisional events, A and B, each with the reports grouped under it so far.
Decide for every pair whether A and B are the same real-world event and should become one.

An event is one development: one launch, one deal, one filing, one decision, one disclosure. Several outlets
reporting it, coverage of the same development from different angles within about a day (its details, a
company statement about it, the immediate market reaction, analysis of it), and a company's several
simultaneous announcements at one occasion are the same event.

Different events, even within one story: a later decision or action, a confirmation or denial of an earlier
report, a further disclosure or new allegations, a third party's evaluation of something released, a
different document (an amended filing is not the original filing), two funding rounds, the same kind of thing
happening to two different companies.

PAIRS:
{{pairs}}

Return exactly: {"pairs": [{"pair": <number>, "same_event": true or false}, ...]} with one entry per pair.
