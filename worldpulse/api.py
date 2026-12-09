"""HTTP API for the web UI. Reads world.db; writes only user.db (visits, corrections).

Shapes are meant to stay stable: later milestones add fields but do not rename.
Change labels are assembled here from change_log, never written by a model.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .cards import basis
from . import db
from .stats import coverage, structure_counts

app = FastAPI(title="WorldPulse", version="0.1.0")
DIST = db.ROOT / "web" / "dist"

SINCE_DAYS = {"3d": 3, "7d": 7}


def world() -> sqlite3.Connection:
    return db.world()


def _rows(con, sql, *args) -> list[dict]:
    return [dict(r) for r in con.execute(sql, args)]


# ----------------------------------------------------------------- cutoff --
class Cutoff:
    """Which changes count as new. Either a change_log id cursor (last visit) or a world time."""

    def __init__(self, since: str, cursor: int | None, ucon: sqlite3.Connection):
        self.since = since
        self.after_id: int | None = None
        self.after_at: str | None = None
        self.visit_at: str | None = None
        if since == "last_visit":
            if cursor is None:
                row = ucon.execute("SELECT last_change_id, visited_at FROM visits WHERE user_id = 'me'"
                                   " ORDER BY id DESC LIMIT 1").fetchone()
                cursor = row["last_change_id"] if row else 0
                self.visit_at = row["visited_at"] if row else None
            self.after_id = cursor
        elif since in SINCE_DAYS:
            # Whole days: backfilled events carry a date, not a time, so a cutoff at the
            # current hour would drop the boundary day's events.
            t = datetime.now(timezone.utc) - timedelta(days=SINCE_DAYS[since])
            self.after_at = t.strftime("%Y-%m-%dT00:00:00Z")
        elif since != "all":
            raise HTTPException(400, "since must be last_visit, 3d, 7d or all")

    def sql(self, alias: str = "c") -> tuple[str, tuple]:
        if self.after_id is not None:
            return f"{alias}.id > ?", (self.after_id,)
        if self.after_at is not None:
            return f"{alias}.at >= ?", (self.after_at,)
        return "1", ()

    def describe(self) -> dict:
        return {"since": self.since, "after_change_id": self.after_id, "after": self.after_at,
                "visit_at": self.visit_at}


def _changes(con, cut: Cutoff) -> list[dict]:
    """Change-log rows in the period. The log is history and keeps every row; what is counted differs
    only for merged-away things. A change about a retired event is dropped (the kept event has its
    own). A change about a live event that sat in a merged thread is attributed to the thread it was
    merged into. A thread-level change (created, revised) of a merged thread is dropped."""
    where, args = cut.sql()
    rows = _rows(con, f"""SELECT c.* FROM change_log c
        WHERE {where}
          AND (c.event_id IS NULL OR NOT EXISTS
               (SELECT 1 FROM events e WHERE e.id = c.event_id AND e.retired_at IS NOT NULL))""", *args)
    merged = {r[0] for r in con.execute("SELECT id FROM threads WHERE merged_into IS NOT NULL")}
    if not merged:
        return rows
    out = []
    for c in rows:
        if c["thread_id"] in merged:
            if c["event_id"] is None:
                continue
            c["thread_id"] = _follow(con, "threads", c["thread_id"])[0]
        out.append(c)
    return out


def _summary(changes: list[dict]) -> dict:
    """Count changes by type and build a short, specific label such as '+3 events · 1 rumour confirmed'."""
    counts: dict[str, int] = defaultdict(int)
    confirmed = denied = other_status = 0
    for c in changes:
        counts[c["change_type"]] += 1
        if c["change_type"] == "status_changed":
            d = json.loads(c["detail"] or "{}")
            if d.get("from") == "unverified" and d.get("to") == "verified":
                confirmed += 1
            elif d.get("to") == "denied":
                denied += 1
            else:
                other_status += 1
    parts = []
    if counts["narrative_revised"]:
        parts.append("narrative revised")
    if counts["thread_created"]:
        n = counts["thread_created"]
        parts.append("new thread" if n == 1 else f"{n} new threads")
    ev = counts["event_added"] + counts["event_linked"]
    if ev:
        parts.append(f"+{ev} event{'s' if ev != 1 else ''}")
    if confirmed:
        parts.append(f"{confirmed} rumour{'s' if confirmed != 1 else ''} confirmed")
    if denied:
        parts.append(f"{denied} denied")
    if other_status:
        parts.append(f"{other_status} status change{'s' if other_status != 1 else ''}")
    if counts["thread_revised"]:
        parts.append("thread revised")
    return {"counts": dict(counts), "weight": sum(c["weight"] for c in changes), "label": " · ".join(parts)}


# ---------------------------------------------------------------- shapes ---
def _ai_meta(con, run_id: int, recorded_at: str) -> dict:
    r = con.execute("SELECT kind, model, prompt_version FROM runs WHERE id = ?", (run_id,)).fetchone()
    return {"model": r["model"], "prompt_version": r["prompt_version"], "run_kind": r["kind"],
            "recorded_at": recorded_at}


def _follow(con, table: str, row_id: int) -> tuple[int, int | None]:
    """Follow merged_into from an event or thread id to the row that stands now.
    Returns (final id, id the request started from if it was redirected, else None)."""
    cur = row_id
    for _ in range(50):   # chains are short; the bound only guards against a corrupt cycle
        r = con.execute(f"SELECT merged_into FROM {table} WHERE id = ?", (cur,)).fetchone()
        if r is None or r["merged_into"] is None:
            break
        cur = r["merged_into"]
    return cur, (row_id if cur != row_id else None)


def _events(con, event_ids: list[int], new_ids: set[int]) -> list[dict]:
    if not event_ids:
        return []
    q = ",".join("?" * len(event_ids))
    events = _rows(con, f"""
        SELECT e.id, e.title, e.summary, e.occurred_at, e.first_seen_at, e.status, e.is_backfill,
               e.topic_id, t.name topic, d.name domain,
               (SELECT l.thread_id FROM event_threads l WHERE l.event_id = e.id AND l.invalidated_at IS NULL
                ORDER BY l.kind DESC LIMIT 1) thread_id,
               (SELECT l.kind FROM event_threads l WHERE l.event_id = e.id AND l.invalidated_at IS NULL
                ORDER BY l.kind DESC LIMIT 1) link_kind
        FROM events e JOIN topics t ON t.id = e.topic_id JOIN domains d ON d.id = t.domain_id
        WHERE e.id IN ({q}) AND e.retired_at IS NULL ORDER BY e.occurred_at DESC, e.id DESC""", *event_ids)
    sources: dict[int, list] = defaultdict(list)
    for s in _rows(con, f"""
            SELECT es.event_id, es.role, r.id raw_item_id, r.title, r.url, r.published_at,
                   s.name source, s.key source_key, s.tier
            FROM event_sources es JOIN raw_items r ON r.id = es.raw_item_id JOIN sources s ON s.id = r.source_id
            WHERE es.event_id IN ({q})
            ORDER BY CASE es.role WHEN 'origin' THEN 0 WHEN 'report' THEN 1 ELSE 2 END, r.published_at""",
                   *event_ids):
        sources[s.pop("event_id")].append(s)
    titles = {r["id"]: r["title"] for r in con.execute("SELECT id, title FROM threads")}
    for e in events:
        e["date"] = e["occurred_at"][:10]
        e["is_new"] = e["id"] in new_ids
        e["thread"] = titles.get(e["thread_id"])
        e["sources"] = sources[e["id"]]
        e["origins"] = sum(1 for s in e["sources"] if s["role"] in ("origin", "report"))
    return events


def _new_event_ids(changes: list[dict]) -> set[int]:
    return {c["event_id"] for c in changes if c["event_id"] and c["change_type"] in ("event_added", "status_changed")}


# ------------------------------------------------------------- endpoints ---
@app.get("/api/overview")
def overview(since: Literal["last_visit", "3d", "7d", "all"] = "7d", cursor: int | None = None):
    con, ucon = world(), db.user()
    cut = Cutoff(since, cursor, ucon)
    changes = _changes(con, cut)
    by_topic: dict[int, list] = defaultdict(list)
    by_thread: dict[int, list] = defaultdict(list)
    for c in changes:
        if c["topic_id"]:
            by_topic[c["topic_id"]].append(c)
        if c["thread_id"]:
            by_thread[c["thread_id"]].append(c)

    narratives = {r["topic_id"]: r for r in _rows(
        con, "SELECT * FROM topic_versions WHERE superseded_at IS NULL")}
    threads_by_topic: dict[int, list] = defaultdict(list)
    for th in _rows(con, """
            SELECT th.id, th.title, th.status, th.topic_id,
                   COUNT(e.id) event_count, MAX(e.occurred_at) latest_event,
                   SUM(CASE WHEN e.status = 'unverified' THEN 1 ELSE 0 END) unverified_count
            FROM threads th
            LEFT JOIN event_threads l ON l.thread_id = th.id AND l.invalidated_at IS NULL
            LEFT JOIN events e ON e.id = l.event_id AND e.retired_at IS NULL
            WHERE th.status != 'rejected' AND th.merged_into IS NULL
            GROUP BY th.id"""):
        th["latest_event_date"] = (th.pop("latest_event") or "")[:10] or None
        th["changes"] = _summary(by_thread.get(th["id"], []))
        threads_by_topic[th["topic_id"]].append(th)

    unattached = dict(con.execute("""
        SELECT e.topic_id, COUNT(*) FROM events e WHERE e.retired_at IS NULL AND NOT EXISTS
          (SELECT 1 FROM event_threads l WHERE l.event_id = e.id AND l.invalidated_at IS NULL)
        GROUP BY e.topic_id""").fetchall())
    event_counts = dict(con.execute("SELECT topic_id, COUNT(*) FROM events WHERE retired_at IS NULL GROUP BY topic_id").fetchall())
    unattached_changes: dict[int, list] = defaultdict(list)
    for c in changes:
        if c["topic_id"] and not c["thread_id"] and c["change_type"] in ("event_added", "status_changed"):
            unattached_changes[c["topic_id"]].append(c)

    domains = []
    for d in _rows(con, "SELECT * FROM domains ORDER BY position"):
        topics = []
        for t in _rows(con, "SELECT * FROM topics WHERE domain_id = ? ORDER BY position", d["id"]):
            nv = narratives.get(t["id"])
            ths = threads_by_topic.get(t["id"], [])
            ths.sort(key=lambda x: (x["changes"]["weight"], x["latest_event_date"] or ""), reverse=True)
            topics.append({
                "id": t["id"], "name": t["name"],
                "narrative": nv["narrative"] if nv else None,
                "confirmed": bool(nv["confirmed_by_human"]) if nv else False,
                "ai": _ai_meta(con, nv["run_id"], nv["recorded_at"]) if nv else None,
                "event_count": event_counts.get(t["id"], 0),
                "unattached_count": unattached.get(t["id"], 0),
                "unattached_changes": _summary(unattached_changes.get(t["id"], [])),
                "quiet": event_counts.get(t["id"], 0) == 0,
                "changes": _summary(by_topic.get(t["id"], [])),
                "threads": ths,
            })
        domains.append({"id": d["id"], "name": d["name"], "topics": topics,
                        "changes": _summary([c for c in changes if c["domain_id"] == d["id"]])})
    latest = con.execute("SELECT MAX(id) FROM change_log").fetchone()[0] or 0
    return {"cutoff": cut.describe(), "latest_change_id": latest, "domains": domains,
            "data_through": con.execute("SELECT MAX(occurred_at) FROM events WHERE retired_at IS NULL").fetchone()[0]}


@app.get("/api/threads/{thread_id}")
def thread(thread_id: int, since: Literal["last_visit", "3d", "7d", "all"] = "7d", cursor: int | None = None):
    con = world()
    requested = thread_id
    thread_id, redirected_from = _follow(con, "threads", thread_id)
    th = con.execute("""SELECT th.*, t.name topic, t.id topic_id, d.name domain FROM threads th
                        JOIN topics t ON t.id = th.topic_id JOIN domains d ON d.id = t.domain_id
                        WHERE th.id = ?""", (thread_id,)).fetchone()
    if th is None:
        raise HTTPException(404, "no such thread")
    v = con.execute("SELECT * FROM thread_versions WHERE thread_id = ? AND superseded_at IS NULL",
                    (thread_id,)).fetchone()
    cut = Cutoff(since, cursor, db.user())
    new_ids = _new_event_ids(_changes(con, cut))
    ids = [r[0] for r in con.execute(
        "SELECT event_id FROM event_threads WHERE thread_id = ? AND invalidated_at IS NULL", (thread_id,))]
    versions = con.execute("SELECT COUNT(*) FROM thread_versions WHERE thread_id = ?", (thread_id,)).fetchone()[0]
    out = {
        "id": th["id"], "title": th["title"], "status": th["status"],
        "topic": {"id": th["topic_id"], "name": th["topic"]}, "domain": th["domain"],
        "state_points": json.loads(v["state_points"]) if v else [],
        "state_basis": [basis(con, p) for p in json.loads(v["state_points"])] if v else [],
        "drivers": json.loads(v["drivers"]) if v else [],
        "expected_next": json.loads(v["expected_next"]) if v else [],
        "ai": _ai_meta(con, v["run_id"], v["recorded_at"]) if v else None,
        "version_count": versions,
        "cutoff": cut.describe(),
        "events": _events(con, ids, new_ids),
    }
    if redirected_from is not None:   # a merged thread answers with the thread it was merged into
        out["redirected_from"] = requested
    return out


@app.get("/api/topics/{topic_id}/events")
def topic_events(topic_id: int, since: Literal["last_visit", "3d", "7d", "all"] = "7d", cursor: int | None = None):
    con = world()
    t = con.execute("SELECT t.*, d.name domain FROM topics t JOIN domains d ON d.id = t.domain_id WHERE t.id = ?",
                    (topic_id,)).fetchone()
    if t is None:
        raise HTTPException(404, "no such topic")
    cut = Cutoff(since, cursor, db.user())
    ids = [r[0] for r in con.execute("""SELECT e.id FROM events e WHERE e.topic_id = ? AND e.retired_at IS NULL AND NOT EXISTS
            (SELECT 1 FROM event_threads l WHERE l.event_id = e.id AND l.invalidated_at IS NULL)""", (topic_id,))]
    return {"topic": {"id": t["id"], "name": t["name"], "domain": t["domain"]}, "cutoff": cut.describe(),
            "events": _events(con, ids, _new_event_ids(_changes(con, cut)))}


@app.get("/api/events/{event_id}")
def event(event_id: int):
    con = world()
    requested = event_id
    event_id, redirected_from = _follow(con, "events", event_id)
    ev = _events(con, [event_id], set())
    if not ev:
        raise HTTPException(404, "no such event")
    if redirected_from is not None:   # a retired event answers with the event it was merged into
        ev[0]["redirected_from"] = requested
    ev[0]["status_history"] = _rows(con, "SELECT status, reason, recorded_at FROM event_status_history"
                                         " WHERE event_id = ? ORDER BY id", event_id)
    return ev[0]


@app.get("/api/timeline")
def timeline(mode: Literal["events", "raw"] = "events", since: Literal["last_visit", "3d", "7d", "all"] = "7d",
             cursor: int | None = None, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
    """A flat chronological list of the same period: no grouping, no highlights."""
    con = world()
    cut = Cutoff(since, cursor, db.user())
    if mode == "events":
        where, args = cut.sql("c")
        if cut.after_id is None and cut.after_at is None:
            ids_sql, ids_args = "SELECT id FROM events WHERE retired_at IS NULL", ()
        elif cut.after_at is not None:
            ids_sql, ids_args = "SELECT id FROM events WHERE retired_at IS NULL AND occurred_at >= ?", (cut.after_at,)
        else:
            ids_sql = ("SELECT DISTINCT c.event_id FROM change_log c JOIN events e ON e.id = c.event_id"
                       f" WHERE {where} AND e.retired_at IS NULL")
            ids_args = args
        all_ids = [r[0] for r in con.execute(ids_sql, ids_args)]
        total = len(all_ids)
        events = _events(con, all_ids, set())  # newest first
        for e in events:
            e.pop("is_new", None)
        return {"mode": mode, "cutoff": cut.describe(), "total": total, "offset": offset,
                "items": events[offset:offset + limit]}
    # raw items: newest first by publication time (fetch time when the feed gave none)
    cond, args = "1", ()
    if cut.after_at is not None:
        cond, args = "COALESCE(r.published_at, r.fetched_at) >= ?", (cut.after_at,)
    elif cut.after_id is not None:
        last = db.user().execute("SELECT visited_at FROM visits ORDER BY id DESC LIMIT 1").fetchone()
        cond, args = ("r.fetched_at > ?", (last["visited_at"],)) if last else ("1", ())
    total = con.execute(f"SELECT COUNT(*) FROM raw_items r WHERE {cond}", args).fetchone()[0]
    items = _rows(con, f"""
        SELECT r.id, r.title, r.url, r.summary, COALESCE(r.published_at, r.fetched_at) published_at,
               s.name source, s.key source_key, s.tier,
               (SELECT event_id FROM event_sources es WHERE es.raw_item_id = r.id) event_id
        FROM raw_items r JOIN sources s ON s.id = r.source_id WHERE {cond}
        ORDER BY COALESCE(r.published_at, r.fetched_at) DESC, r.id DESC LIMIT ? OFFSET ?""", *args, limit, offset)
    return {"mode": mode, "cutoff": cut.describe(), "total": total, "offset": offset, "items": items}


@app.post("/api/visits")
def record_visit():
    """Record a visit at the current change-log cursor and return the previous visit."""
    latest = world().execute("SELECT MAX(id) FROM change_log").fetchone()[0] or 0
    ucon = db.user()
    prev = ucon.execute("SELECT * FROM visits WHERE user_id = 'me' ORDER BY id DESC LIMIT 1").fetchone()
    ucon.execute("INSERT INTO visits (user_id, visited_at, last_change_id) VALUES ('me', ?, ?)", (db.now(), latest))
    return {"previous": dict(prev) if prev else None, "current_change_id": latest}


class CorrectionIn(BaseModel):
    target_type: Literal["topic", "thread", "event", "missing"]
    target_id: int | None = None
    note: str = Field(min_length=1, max_length=4000)
    url: str | None = Field(default=None, max_length=2000)


_TARGET_TABLE = {"topic": "topics", "thread": "threads", "event": "events"}


@app.get("/api/corrections")
def list_corrections(include_resolved: bool = False):
    return _rows(db.user(), "SELECT * FROM corrections WHERE (? OR resolved_at IS NULL) ORDER BY id DESC",
                 int(include_resolved))


@app.post("/api/corrections", status_code=201)
def create_correction(c: CorrectionIn):
    if c.target_type == "missing":
        if c.target_id is not None:
            raise HTTPException(400, "a missed story has no target id")
    else:
        if c.target_id is None:
            raise HTTPException(400, "target_id is required")
        table = _TARGET_TABLE[c.target_type]
        if world().execute(f"SELECT 1 FROM {table} WHERE id = ?", (c.target_id,)).fetchone() is None:
            raise HTTPException(404, f"no such {c.target_type}")
    if c.url and not re.match(r"^https?://", c.url):
        raise HTTPException(400, "url must start with http:// or https://")
    ucon = db.user()
    cur = ucon.execute("INSERT INTO corrections (user_id, target_type, target_id, url, note, created_at)"
                       " VALUES ('me', ?, ?, ?, ?, ?)", (c.target_type, c.target_id, c.url, c.note.strip(), db.now()))
    return dict(ucon.execute("SELECT * FROM corrections WHERE id = ?", (cur.lastrowid,)).fetchone())


@app.get("/api/stats")
def stats():
    con = world()
    counts = structure_counts(con)
    return {
        "raw_items": con.execute("SELECT COUNT(*) FROM raw_items").fetchone()[0],
        "events": counts["events"], "unattached": counts["unattached"],
        "unattached_share": counts["unattached_share"], "by_status": counts["by_status"],
        "domains": counts["domains"], "topics": counts["topics"], "threads": counts["threads"],
        "sources": coverage(con),
        "runs": _rows(con, "SELECT id, kind, model, prompt_version, started_at, ended_at, note FROM runs ORDER BY id"),
    }


# ---------------------------------------------------- pipeline health ----
GAP_HOURS = 36
QUIET_DAYS = 7


def _hours_since(ts: str | None) -> float | None:
    if not ts:
        return None
    t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return round((datetime.now(timezone.utc) - t).total_seconds() / 3600, 1)


@app.get("/api/score")
def score_board(series: int | None = None):
    """The scoreboard (M3-8), computed by code from the judgment tables, audits and the source registry."""
    from . import score
    return score.board(world(), db.user(), series_id=series)


class QuestionIn(BaseModel):
    question: str = Field(min_length=1, max_length=500)


@app.post("/api/ask")
def ask_question(q: QuestionIn):
    """M3-11: an answer from the world model alone, sources and reading kept apart; stored in user.db."""
    from . import ask
    if not q.question.strip():
        raise HTTPException(400, "ask a question")
    try:
        return ask.ask(world(), db.user(), q.question)
    except RuntimeError as e:
        raise HTTPException(502, str(e))


@app.get("/api/health")
def health():
    """Operational state only: when collection last succeeded and how each source is doing."""
    con = world()
    last_ok = con.execute("SELECT MAX(ended_at) FROM runs WHERE kind = 'daily' AND ended_at IS NOT NULL"
                          " AND note LIKE '%\"ok\": true%'").fetchone()[0]
    last = con.execute("SELECT id, started_at, ended_at FROM runs WHERE kind = 'daily' ORDER BY id DESC LIMIT 1"
                       ).fetchone()
    gap = _hours_since(last_ok)
    sources = _rows(con, """
        SELECT s.key, s.name, s.tier, s.active, st.last_ok_at, st.last_error, st.last_error_at,
               COALESCE(st.fail_streak, 0) fail_streak, st.items_last_run,
               (SELECT MAX(published_at) FROM raw_items r WHERE r.source_id = s.id) latest_item,
               (SELECT COUNT(*) FROM raw_items r WHERE r.source_id = s.id) items
        FROM sources s LEFT JOIN source_state st ON st.source_id = s.id ORDER BY s.key""")
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for s in sources:
        quiet = _hours_since(min(s["latest_item"], now_iso)) if s["latest_item"] else None
        s["hours_since_ok"] = _hours_since(s["last_ok_at"])
        s["days_since_item"] = round(quiet / 24, 1) if quiet is not None else None
        s["state"] = ("failing" if s["fail_streak"] else
                      "never_run" if not s["last_ok_at"] else
                      "quiet" if quiet is None or quiet > QUIET_DAYS * 24 else "ok")
    return {
        "last_success_at": last_ok,
        "hours_since_success": gap,
        "stale": gap is None or gap > GAP_HOURS,
        "never_run": last is None,
        "gap_hours": GAP_HOURS,
        "last_run": dict(last) if last else None,
        "sources": sources,
    }


@app.get("/api/runs")
def runs(limit: int = Query(30, ge=1, le=200)):
    con = world()
    out = []
    for r in con.execute("SELECT * FROM runs WHERE kind = 'daily' ORDER BY id DESC LIMIT ?", (limit,)):
        note = {}
        try:
            note = json.loads(r["note"] or "{}")
        except json.JSONDecodeError:
            pass
        stages = {s["stage"]: {"counts": json.loads(s["counts"] or "{}"), "error": s["error"],
                               "started_at": s["started_at"], "ended_at": s["ended_at"]}
                  for s in con.execute("SELECT * FROM run_stages WHERE run_id = ?", (r["id"],))}
        u = con.execute("SELECT COUNT(*) calls, SUM(ok) ok, SUM(COALESCE(input_tokens,0)) tin,"
                        " SUM(COALESCE(output_tokens,0)) tout, SUM(COALESCE(duration_ms,0)) ms FROM llm_calls"
                        " WHERE run_id = ?", (r["id"],)).fetchone()
        out.append({
            "id": r["id"], "model": r["model"], "prompt_version": r["prompt_version"],
            "started_at": r["started_at"], "ended_at": r["ended_at"], "ok": bool(note.get("ok")),
            "seconds": note.get("seconds"), "stages": stages,
            "usage": {"calls": u["calls"], "failed_calls": (u["calls"] or 0) - (u["ok"] or 0),
                      "input_tokens": u["tin"] or 0, "output_tokens": u["tout"] or 0,
                      "model_seconds": round((u["ms"] or 0) / 1000, 1)},
        })
    suggestions = _rows(con, "SELECT ts.name, ts.domain, COUNT(*) n, MAX(ts.recorded_at) last, MIN(r.title) example"
                             " FROM topic_suggestions ts JOIN raw_items r ON r.id = ts.raw_item_id"
                             " GROUP BY ts.name, ts.domain ORDER BY n DESC, last DESC LIMIT 20")
    return {"runs": out, "topic_suggestions": suggestions}


# ------------------------------------------------------ built frontend ----
if (DIST / "assets").exists():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")


@app.get("/{path:path}", include_in_schema=False)
def spa(path: str):
    if path.startswith("api/"):
        raise HTTPException(404)
    target = (DIST / path).resolve()
    if path and target.is_file() and DIST.resolve() in target.parents:
        return FileResponse(target)
    index = DIST / "index.html"
    if not index.exists():
        return {"detail": "frontend not built: run `npm run build` in web/"}
    return FileResponse(index)
