"""Read-only summaries shared by `wp stats` and the API."""
from __future__ import annotations

import sqlite3


def structure_counts(con: sqlite3.Connection) -> dict:
    q = lambda sql, *a: [dict(r) for r in con.execute(sql, a)]  # noqa: E731
    domains = q("SELECT d.id, d.name, COUNT(DISTINCT t.id) topics, COUNT(DISTINCT th.id) threads,"
                " (SELECT COUNT(*) FROM events e JOIN topics t2 ON t2.id = e.topic_id WHERE t2.domain_id = d.id AND e.retired_at IS NULL) events"
                " FROM domains d LEFT JOIN topics t ON t.domain_id = d.id"
                " LEFT JOIN threads th ON th.topic_id = t.id AND th.status != 'rejected' AND th.merged_into IS NULL"
                " GROUP BY d.id ORDER BY d.position")
    topics = q("SELECT t.id, d.name domain, t.name,"
               " (SELECT COUNT(*) FROM events e WHERE e.topic_id = t.id AND e.retired_at IS NULL) events,"
               " (SELECT COUNT(*) FROM threads th WHERE th.topic_id = t.id AND th.status != 'rejected'"
               " AND th.merged_into IS NULL) threads,"
               " (SELECT COUNT(*) FROM events e WHERE e.topic_id = t.id AND e.retired_at IS NULL AND NOT EXISTS"
               "   (SELECT 1 FROM event_threads l WHERE l.event_id = e.id AND l.invalidated_at IS NULL)) unattached"
               " FROM topics t JOIN domains d ON d.id = t.domain_id ORDER BY d.position, t.position")
    threads = q("SELECT th.id, t.name topic, th.title, th.status, COUNT(e.id) events"
                " FROM threads th JOIN topics t ON t.id = th.topic_id"
                " LEFT JOIN event_threads l ON l.thread_id = th.id AND l.invalidated_at IS NULL"
                " LEFT JOIN events e ON e.id = l.event_id AND e.retired_at IS NULL"
                " WHERE th.merged_into IS NULL"
                " GROUP BY th.id ORDER BY t.domain_id, t.position, th.id")
    total = con.execute("SELECT COUNT(*) FROM events WHERE retired_at IS NULL").fetchone()[0]
    unattached = sum(t["unattached"] for t in topics)
    by_status = dict(con.execute("SELECT status, COUNT(*) FROM events WHERE retired_at IS NULL GROUP BY status").fetchall())
    return {"domains": domains, "topics": topics, "threads": threads, "events": total,
            "unattached": unattached, "unattached_share": round(unattached / total, 3) if total else None,
            "by_status": by_status}


def coverage(con: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT s.key, s.name, s.tier, s.domain_hint, s.is_reference,"
        " COUNT(r.id) items, MIN(r.published_at) earliest, MAX(r.published_at) latest,"
        " (SELECT COUNT(*) FROM event_sources es JOIN raw_items r2 ON r2.id = es.raw_item_id"
        "   WHERE r2.source_id = s.id) in_events,"
        " (SELECT at FROM fetch_log f WHERE f.source_id = s.id ORDER BY f.id DESC LIMIT 1) last_fetch,"
        " (SELECT error FROM fetch_log f WHERE f.source_id = s.id ORDER BY f.id DESC LIMIT 1) last_error"
        " FROM sources s LEFT JOIN raw_items r ON r.source_id = s.id GROUP BY s.id ORDER BY s.domain_hint, s.key")]


def print_stats(con: sqlite3.Connection) -> None:
    from .cli import _table
    c = structure_counts(con)
    print("== Domains")
    _table(c["domains"], ["name", "topics", "threads", "events"])
    print("\n== Topics")
    _table(c["topics"], ["domain", "name", "events", "threads", "unattached"])
    print("\n== Threads")
    _table(c["threads"], ["id", "topic", "title", "status", "events"])
    print(f"\n{c['events']} events; {c['unattached']} not attached to any thread"
          f" ({(c['unattached_share'] or 0):.0%}); by status {c['by_status']}")
    print("\n== Source coverage")
    rows = coverage(con)
    for r in rows:
        r["earliest"] = (r["earliest"] or "")[:10]
        r["latest"] = (r["latest"] or "")[:10]
        r["last_error"] = (r["last_error"] or "")[:50]
        r["ref"] = "ref" if r["is_reference"] else ""
    _table(rows, ["key", "tier", "ref", "items", "in_events", "earliest", "latest", "last_error"])
    print(f"\n{sum(1 for r in rows if r['items'])} of {len(rows)} sources have items;"
          f" {sum(r['items'] for r in rows)} raw items in total.")
