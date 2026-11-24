"""Fetch every active source and store raw items idempotently."""
from __future__ import annotations

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from . import fetch
from .db import now
from .sources import SOURCES
from .store import Store


def _fetch_one(src: dict, since: datetime):
    t0 = time.monotonic()
    try:
        items = fetch.fetch(src, since)
        return src, items, None, time.monotonic() - t0
    except Exception as e:  # a failing source must not stop the others
        return src, [], f"{type(e).__name__}: {e}"[:500], time.monotonic() - t0


def ingest(con: sqlite3.Connection, since: datetime, keys: list[str] | None = None) -> list[dict]:
    """Fetch sources in parallel, write sequentially. Returns one report row per source."""
    store = Store(con)
    chosen = [s for s in SOURCES if not keys or s["key"] in keys]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda s: _fetch_one(s, since), chosen))
    report = []
    for src, items, error, secs in results:
        source_id = store.upsert_source(src)
        fetched_at = now()
        new = 0
        with store.tx():
            for it in items:
                if store.add_raw_item(source_id, it, fetched_at) is not None:
                    new += 1
            store.log_fetch(source_id, since=since.isoformat(), items_seen=len(items), items_new=new, error=error)
        dates = sorted(i["published_at"] for i in items if i.get("published_at"))
        report.append({
            "key": src["key"], "seen": len(items), "new": new, "earliest": dates[0] if dates else None,
            "latest": dates[-1] if dates else None, "error": error, "seconds": round(secs, 1),
        })
    return report


# ------------------------------------------------------- M1: incremental ----
OVERLAP = timedelta(days=2)     # re-read a little behind each cursor; duplicates are ignored on insert
FIRST_RUN = timedelta(days=3)   # a source with no history starts this far back


def source_since(con: sqlite3.Connection, source_id: int | None, now_: datetime) -> datetime:
    """Start of the fetch window for a source: its cursor (or newest stored item) minus the overlap."""
    cursor = None
    if source_id is not None:
        row = con.execute("SELECT cursor FROM source_state WHERE source_id = ?", (source_id,)).fetchone()
        cursor = row["cursor"] if row and row["cursor"] else None
        if cursor is None:
            cursor = con.execute("SELECT MAX(published_at) FROM raw_items WHERE source_id = ?"
                                 " AND published_at <= ?", (source_id, now_.isoformat())).fetchone()[0]
    if not cursor:
        return now_ - FIRST_RUN
    start = datetime.fromisoformat(cursor.replace("Z", "+00:00")) - OVERLAP
    return min(start, now_ - timedelta(days=1))


def ingest_incremental(con: sqlite3.Connection, keys: list[str] | None = None) -> list[dict]:
    """Fetch every active source since its own cursor. A failing source is recorded
    in source_state and never stops the run. Returns one report row per source."""
    store = Store(con)
    now_ = datetime.now(timezone.utc)
    chosen = [s for s in SOURCES if s.get("active", True) and (not keys or s["key"] in keys)]
    plan = []
    for src in chosen:
        sid = store.upsert_source(src)
        plan.append((src, sid, source_since(con, sid, now_)))
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda p: (p[1], p[2], *_fetch_one(p[0], p[2])), plan))
    report = []
    for sid, since, src, items, error, secs in results:
        fetched_at = now()
        new = 0
        with store.tx():
            for it in items:
                if store.add_raw_item(sid, it, fetched_at) is not None:
                    new += 1
            store.log_fetch(sid, since=since.isoformat(), items_seen=len(items), items_new=new, error=error)
        dates = sorted(i["published_at"] for i in items if i.get("published_at") and i["published_at"] <= now_.strftime("%Y-%m-%dT%H:%M:%SZ"))
        if error:
            streak = store.source_failed(sid, error)
        else:
            store.source_ok(sid, cursor=dates[-1] if dates else None, items=new)
            streak = 0
        report.append({"key": src["key"], "since": since.strftime("%Y-%m-%d"), "seen": len(items), "new": new,
                       "latest": dates[-1] if dates else None, "error": error, "fail_streak": streak,
                       "seconds": round(secs, 1)})
    return report
