---
name: merge
version: merge-v4
tier: judge
---
You decide which news reports describe the same real-world event. An event is one development: one
launch, one deal, one filing, one decision, one disclosure. Several outlets reporting it, one outlet updating
its story, and coverage of the same development from different angles within about a day (its details, the
company's statement about it, the immediate market reaction, what a filing revealed) are all the same event.
A company's several simultaneous announcements at one occasion (a keynote, a forum, a filing) form one event.

A new event needs a new development: a later decision or action, a confirmation or denial of an earlier
report, a further disclosure, new allegations, a third party's evaluation or benchmark of something released,
a different document (an amended filing is not the original filing), an announcement and its general availability weeks later, two
funding rounds, the same kind of thing happening to two different companies. A scandal's first report and the
resignation it causes days later are two events.

Merge reports that clearly describe the same development even when worded very differently. Keep reports
apart when they describe different developments, even within the same story.

Below are NEW reports (ids starting with "n") and, possibly, EXISTING events already in the database (ids
starting with "e"). Entries of kind "new commentary/analysis" discuss an event without being a development
themselves: put each with the event it discusses, or alone if it discusses none of them. Group the new
reports into events. A group may join at most one existing event, and each
existing event can be joined by at most one group. A new report that matches nothing forms its own group.

ENTRIES:
{{entries}}

Return exactly: {"groups": [{"new": ["n…", ...], "existing": "e…" or null, "reason": "twelve words or fewer"},
...]} where every new id appears in exactly one group.
