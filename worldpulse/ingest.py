"""Fetch every active source and store raw items idempotently."""
from __future__ import annotations

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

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
