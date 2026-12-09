"""M3-12 content alerts (plan 8.5): after a daily run, at most one macOS notification, and only when an event
was marked against expectation or a narrative proposal is waiting. The text is assembled by code: the marks
from the change log (`surprise` rows whose detail says `against`), the proposals from `narrative_proposals`
(a proposal writes no change: nothing is current until the user accepts it, invariant 12). No model writes it.

`after_run` is the id of the previous successful daily run: what later runs wrote (this run, and a weekly run in
between) qualifies, so a change is announced once. Run ids only grow, so a resumed run counts as one. A quiet day
sends nothing.
"""
from __future__ import annotations

import sqlite3
from typing import Callable

TITLE = "WorldPulse"
MAX_CHARS = 220          # a macOS banner shows about two lines


def previous_success(con: sqlite3.Connection, before: int | None = None) -> int:
    """The id of the latest successful daily run before run `before` (0 when there is none)."""
    r = con.execute("SELECT MAX(id) FROM runs WHERE kind = 'daily' AND ended_at IS NOT NULL"
                    " AND note LIKE '%\"ok\": true%' AND id < ?", (before or 1 << 62,)).fetchone()[0]
    return r or 0


def qualifying(con: sqlite3.Connection, after_run: int) -> dict:
    """{"against": [(thread, event, change_id)], "proposals": [(proposal, topic)]} written by runs after `after_run`."""
    against = [tuple(r) for r in con.execute(
        "SELECT c.thread_id, c.event_id, c.id FROM change_log c"
        " JOIN events e ON e.id = c.event_id"
        " WHERE c.change_type = 'surprise' AND json_extract(c.detail, '$.mark') = 'against'"
        " AND c.run_id > ? AND e.retired_at IS NULL ORDER BY c.id", (after_run,))]
    proposals = [tuple(r) for r in con.execute(
        "SELECT id, topic_id FROM narrative_proposals WHERE decision IS NULL AND run_id > ? ORDER BY id",
        (after_run,))]
    return {"against": against, "proposals": proposals}


def _fit(parts: list[str], limit: int = MAX_CHARS) -> str:
    """Join the parts while they fit; the rest become "+k more"."""
    out = parts[0] if len(parts[0]) <= limit else parts[0][:limit - 1].rstrip() + "…"
    for i in range(1, len(parts)):
        if len(out) + 3 + len(parts[i]) > limit - (12 if i < len(parts) - 1 else 0):
            return f"{out} · +{len(parts) - i} more"
        out += " · " + parts[i]
    return out


def message(con: sqlite3.Connection, q: dict) -> str | None:
    """The notification text, or None when nothing qualifies. Waiting proposals lead: they ask for a decision."""
    if not (q["against"] or q["proposals"]):
        return None
    parts = []
    topics = list(dict.fromkeys(tp for _, tp in q["proposals"]))
    if topics:
        names = [con.execute("SELECT name FROM topics WHERE id = ?", (tp,)).fetchone()[0] for tp in topics]
        n = len(q["proposals"])
        parts.append(f"{n} narrative proposal{'s' * (n != 1)} waiting ({', '.join(names)}): wp review")
    for t, e, _ in q["against"]:
        th = con.execute("SELECT title FROM threads WHERE id = ?", (t,)).fetchone()
        ev = con.execute("SELECT title FROM events WHERE id = ?", (e,)).fetchone()
        parts.append(f"Against expectation in {th[0]}: {ev[0]}")
    return _fit(parts)


def send(con: sqlite3.Connection, after_run: int, notify: Callable[[str, str], None]) -> dict:
    """Send at most one notification for what runs after `after_run` wrote. Returns what was decided, for the run
    report."""
    q = qualifying(con, after_run)
    text = message(con, q)
    if text:
        notify(text, TITLE)
    return {"sent": bool(text), "against": len(q["against"]), "proposals": len(q["proposals"]),
            "text": text, "after_run": after_run}

