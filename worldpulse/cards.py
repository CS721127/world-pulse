"""Thread cards: the only view of a thread a model is ever given (plan 7.4).

A card has a header and exactly two labelled sections, so facts and earlier AI
judgment are never mixed (invariant 18):

    THREAD 7 · Nvidia CEO Jensen Huang spy-affair scandal
      AI Technology / Chips & Compute · subject: Nvidia (company), Jensen Huang (person) · also: DOJ, FBI
      14 events, 2026-10-28 to 2026-11-12; the 5 most recent below
    FACTS — recent events, newest first
      [#412] 2026-11-12 verified    Board opens an independent review
    EARLIER JUDGMENT — not evidence
      Scope (formal relation: company): attach ...; ... does not attach.
      Where it stands:
        1. ... [#398]
      Drivers:
        - ...
      Expected next:
        - ...

FACTS lists only live events formally linked to the thread. State points keep
their stored numbers (a later prompt edits them by number). The scope note (what
belongs in the thread and what does not, thread_scopes) is an AI judgment about the
thread, so it sits under EARLIER JUDGMENT and leaves with it.

`exclude_events` and `as_of` rebuild a card as it would have looked without some
events or before a date, for evaluation. The stored state was written with every
event in view, so EARLIER JUDGMENT is left out entirely under `as_of`, and also
when an excluded event belongs to the thread. Plain code, zero tokens; reads only.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit
import sqlite3
from collections import defaultdict

FACTS = "FACTS — recent events, newest first"
JUDGMENT = "EARLIER JUDGMENT — not evidence"
STATUS_WIDTH = 11          # column width of the status in a FACTS line
FACT_SUMMARY_CHARS = 160   # a FACTS line shows this much of an event's summary, when it has one
LINE_SUMMARY_CHARS = 200   # the compact event line shows this much
MAX_ALSO = 8               # participants named in the header


def within(ts: str | None, as_of: str | None) -> bool:
    """True when `ts` is on or before `as_of`. A bare date (YYYY-MM-DD) covers that whole day."""
    if as_of is None:
        return True
    if not ts:
        return False
    return (ts[:10] <= as_of) if len(as_of) == 10 else (ts <= as_of)


def tokens(text: str) -> int:
    """Rough token count: characters / 4."""
    return (len(text) + 3) // 4


def _short(text: str | None, n: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= n:
        return text
    cut = text[:n].rsplit(" ", 1)[0]
    return cut.rstrip(",;:") + " …"


def _in(ids) -> str:
    return ",".join("?" * len(ids))


def _event_rows(con: sqlite3.Connection, event_ids: list[int]) -> dict[int, sqlite3.Row]:
    out = {}
    for c in range(0, len(event_ids), 900):
        part = event_ids[c:c + 900]
        for r in con.execute(
                f"SELECT e.id, e.topic_id, e.title, e.summary, e.occurred_at, e.status, t.name AS topic"
                f" FROM events e JOIN topics t ON t.id = e.topic_id WHERE e.id IN ({_in(part)})", part):
            out[r["id"]] = r
    return out


def _event_entity_names(con: sqlite3.Connection, event_ids: list[int]) -> dict[int, list[str]]:
    out = defaultdict(set)
    for c in range(0, len(event_ids), 900):
        part = event_ids[c:c + 900]
        for r in con.execute(
                f"SELECT ee.event_id, en.name FROM event_entities ee JOIN entities en ON en.id = ee.entity_id"
                f" WHERE ee.event_id IN ({_in(part)})", part):
            out[r[0]].add(r[1])
    return {k: sorted(v) for k, v in out.items()}


def _fact_line(r: sqlite3.Row) -> str:
    line = f"  [#{r['id']}] {(r['occurred_at'] or '')[:10]} {r['status']:<{STATUS_WIDTH}}{r['title']}"
    if r["summary"]:
        line += "\n" + " " * 8 + _short(r["summary"], FACT_SUMMARY_CHARS)
    return line


def _scope(con: sqlite3.Connection, thread_id: int) -> sqlite3.Row | None:
    """The thread's current scope note, or None (also on a database without thread_scopes)."""
    try:
        return con.execute("SELECT note, relation FROM thread_scopes WHERE thread_id = ? AND superseded_at IS NULL",
                           (thread_id,)).fetchone()
    except sqlite3.OperationalError:
        return None


JUDGMENT_MODES = ("auto", "scope", "none")


def thread_card(con: sqlite3.Connection, thread_id: int, *, recent: int = 5, exclude_events=(),
                as_of: str | None = None, judgment: str = "auto", version_id: int | None = None) -> str:
    """The card for one thread: header, FACTS (the `recent` latest events) and,
    unless left out (see module doc), EARLIER JUDGMENT.

    judgment: "auto" (the default) as the module doc says; "scope" keeps only the scope
    note under EARLIER JUDGMENT, with no state points, drivers or expectations, whatever
    as_of and exclude_events are (for replays that need the note but not the stored state;
    no section when the thread has no note); "none" leaves the section out.

    version_id: show that version of the thread's state under EARLIER JUDGMENT, whatever as_of and
    exclude_events are: the caller vouches that it was written without the events left out (M3
    compare: the version current when the new events were first seen)."""
    if judgment not in JUDGMENT_MODES:
        raise ValueError(f"judgment must be one of {JUDGMENT_MODES}, got {judgment!r}")
    th = con.execute(
        "SELECT th.id, th.title, t.name AS topic, d.name AS domain FROM threads th"
        " JOIN topics t ON t.id = th.topic_id JOIN domains d ON d.id = t.domain_id WHERE th.id = ?",
        (thread_id,)).fetchone()
    if th is None:
        raise KeyError(f"thread {thread_id} does not exist")
    excluded = {int(e) for e in exclude_events}

    ents = con.execute(
        "SELECT en.name, en.kind, te.role FROM thread_entities te JOIN entities en ON en.id = te.entity_id"
        " WHERE te.thread_id = ? AND te.removed_at IS NULL ORDER BY en.name", (thread_id,)).fetchall()
    subjects = [f"{r['name']} ({r['kind']})" for r in ents if r["role"] == "subject"]
    also = [r["name"] for r in ents if r["role"] == "participant"]

    linked = [r[0] for r in con.execute(
        "SELECT et.event_id FROM event_threads et JOIN events e ON e.id = et.event_id"
        " WHERE et.thread_id = ? AND et.kind = 'formal' AND et.invalidated_at IS NULL"
        " AND e.retired_at IS NULL", (thread_id,))]
    rows = _event_rows(con, linked)
    shown = [r for r in rows.values() if r["id"] not in excluded and within(r["occurred_at"], as_of)]
    shown.sort(key=lambda r: (r["occurred_at"] or "", r["id"]), reverse=True)

    head = [f"THREAD {th['id']} · {th['title']}"]
    meta = f"  {th['domain']} / {th['topic']} · subject: {', '.join(subjects) or 'none recorded'}"
    if also:
        meta += " · also: " + ", ".join(also[:MAX_ALSO]) + (" …" if len(also) > MAX_ALSO else "")
    head.append(meta)
    if shown:
        first, last = (shown[-1]["occurred_at"] or "")[:10], (shown[0]["occurred_at"] or "")[:10]
        span = first if first == last else f"{first} to {last}"
        head.append(f"  {len(shown)} event{'s' * (len(shown) != 1)}, {span}"
                    + (f"; the {recent} most recent below" if len(shown) > recent else ""))
    else:
        head.append("  no events yet")

    facts = [FACTS] + ([_fact_line(r) for r in shown[:recent]] or ["  (none)"])
    parts = head + facts

    if judgment == "scope":
        scope = _scope(con, thread_id)
        if scope is not None:
            rel = f" (formal relation: {scope['relation']})" if scope["relation"] else ""
            parts += [JUDGMENT, f"  Scope{rel}: {' '.join(scope['note'].split())}"]
        return "\n".join(parts)
    leaks = (as_of is not None or bool(excluded & set(rows))) and version_id is None
    if not leaks and judgment == "auto":
        if version_id is None:
            v = con.execute("SELECT state_points, drivers, expected_next FROM thread_versions"
                            " WHERE thread_id = ? AND superseded_at IS NULL", (thread_id,)).fetchone()
        else:
            v = con.execute("SELECT state_points, drivers, expected_next FROM thread_versions"
                            " WHERE thread_id = ? AND id = ?", (thread_id, version_id)).fetchone()
            if v is None:
                raise KeyError(f"version {version_id} is not a version of thread {thread_id}")
        scope = _scope(con, thread_id)
        parts.append(JUDGMENT)
        if scope is not None:
            rel = f" (formal relation: {scope['relation']})" if scope["relation"] else ""
            parts.append(f"  Scope{rel}: {' '.join(scope['note'].split())}")
        if v is None:
            parts.append("  Where it stands: (none recorded)" if scope is not None else "  (none recorded)")
        else:
            points = json.loads(v["state_points"] or "[]")
            parts.append("  Where it stands:")
            parts += [f"    {i}. {p}{BASIS_MARK[basis(con, p)]}" for i, p in enumerate(points, 1)] or ["    (none)"]
            for label, key in (("Drivers", "drivers"), ("Expected next", "expected_next")):
                items = json.loads(v[key] or "[]")
                if items:
                    parts.append(f"  {label}:")
                    parts += [f"    - {x}" for x in items]
    return "\n".join(parts)


def thread_cards(con: sqlite3.Connection, thread_ids, **kw) -> dict[int, str]:
    """`thread_card` for several threads: {thread_id: card}."""
    return {t: thread_card(con, t, **kw) for t in thread_ids}


def event_lines(con: sqlite3.Connection, event_ids) -> dict[int, str]:
    """The compact one-line form of each event, for the events side of a prompt:
    [#id] date status · topic · title · entities: … · summary"""
    ids = list(dict.fromkeys(int(e) for e in event_ids))
    rows = _event_rows(con, ids)
    names = _event_entity_names(con, ids)
    out = {}
    for eid in ids:
        r = rows.get(eid)
        if r is None:
            raise KeyError(f"event {eid} does not exist")
        line = f"[#{eid}] {(r['occurred_at'] or '')[:10]} {r['status']} · {r['topic']} · {r['title']}"
        if names.get(eid):
            line += " · entities: " + ", ".join(names[eid])
        if r["summary"]:
            line += " · " + _short(r["summary"], LINE_SUMMARY_CHARS)
        out[eid] = line
    return out


def basis(con: sqlite3.Connection, text: str) -> str:
    """What a point rests on: `verified`, `partly` or `unverified` events, as they are today.
    Computed when read, never stored, so it follows an event's status (a leak later confirmed)."""
    ids = list(dict.fromkeys(int(x) for x in re.findall(r"\[#(\d+)\]", text)))
    if not ids:
        return "verified"
    st = [r[0] for r in con.execute(f"SELECT status FROM events WHERE id IN ({','.join('?' * len(ids))})", ids)]
    bad = sum(x != "verified" for x in st)
    return "verified" if not bad else "unverified" if bad == len(st) else "partly"


BASIS_MARK = {"verified": "", "partly": "  (rests partly on unverified reports)", "unverified": "  (unverified reports only)"}


def headlines(con: sqlite3.Connection, event_ids, *, limit: int = 3, summary_chars: int = 0,
              only: dict[int, set[int]] | None = None, site: bool = False,
              content_chars: int = 0) -> dict[int, list[str]]:
    """{event: lines} of what its sources published, each with the source's own date: facts, where
    an event's title is a model's paraphrase of one of them. The newest, and the earliest when there
    are more than `limit`. `only` restricts an event to the given raw items; `site`
    adds the link's host (who published it, when the feed is an aggregator); `content_chars` adds
    that much of the stored article text."""
    ids = list(dict.fromkeys(int(e) for e in event_ids))
    out: dict[int, list[str]] = {e: [] for e in ids}
    for e in ids:
        rows = con.execute(
            "SELECT ri.id, ri.url, ri.content, ri.title, ri.summary, ri.published_at, ri.fetched_at, s.name FROM event_sources es"
            " JOIN raw_items ri ON ri.id = es.raw_item_id JOIN sources s ON s.id = ri.source_id"
            " WHERE es.event_id = ? ORDER BY COALESCE(ri.published_at, ri.fetched_at), ri.id", (e,)).fetchall()
        if only is not None:
            rows = [r for r in rows if r["id"] in only.get(e, ())]
        if len(rows) > limit:
            rows = [rows[0]] + rows[-(limit - 1):] if limit > 1 else rows[-1:]
        for r in rows:
            day = (r["published_at"] or "")[:10] or "undated"
            host = f" ({urlsplit(r['url']).netloc.removeprefix('www.')})" if site else ""
            text = f"{day} {r['name']}{host}: {' '.join(r['title'].split())}"
            if summary_chars and r["summary"]:
                text += " — " + _short(r["summary"], summary_chars)
            if content_chars and r["content"]:
                text += " — article: " + _short(r["content"], content_chars)
            out[e].append(text)
    return out


def event_line(con: sqlite3.Connection, event_id: int) -> str:
    return event_lines(con, [event_id])[event_id]
