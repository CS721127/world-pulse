"""The only module allowed to write to world.db.

Every function here enforces the invariants in docs/IMPLEMENTATION_PLAN_M0_M1.md
section 4. A violation raises InvariantError; nothing is silently repaired.
Structural writes also append the matching change_log row with ancestor ids
(domain_id, topic_id, thread_id) filled in, so aggregating upward is a GROUP BY.

SQLite triggers in schema_world.sql are a second line of defence for
invariants 1 and 2 (no UPDATE/DELETE of facts, versions or the change log).
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager

from .db import now

EVENT_STATUSES = {"verified", "unverified", "denied", "stale"}
SOURCE_ROLES = {"origin", "report", "relay"}
LINK_KINDS = {"formal", "candidate"}
FORMAL_RELATIONS = {"company", "product", "research_line", "policy_process"}
THREAD_STATUSES = {"active", "dormant", "rejected"}
RUN_KINDS = {"backfill", "daily", "weekly", "human"}

WEIGHTS = {
    "event_added": 1,
    "event_linked": 1,
    "thread_revised": 2,
    "status_changed": 3,
    "thread_created": 5,
    "narrative_revised": 8,
}

CITATION = re.compile(r"\[#(\d+)\]")


class InvariantError(ValueError):
    """A write that would break one of the world-model invariants."""


def content_hash(title: str, summary: str | None, content: str | None) -> str:
    h = hashlib.sha256()
    for part in (title, summary or "", content or ""):
        h.update(part.encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()


class Store:
    def __init__(self, con: sqlite3.Connection):
        self.con = con

    # ------------------------------------------------------------ plumbing --
    @contextmanager
    def tx(self):
        """Group several writes into one transaction (nested calls join the outer one)."""
        if self.con.in_transaction:
            yield
            return
        self.con.execute("BEGIN")
        try:
            yield
        except BaseException:
            self.con.rollback()
            raise
        else:
            self.con.commit()

    def _one(self, sql: str, *args):
        return self.con.execute(sql, args).fetchone()

    def _run(self, run_id: int) -> sqlite3.Row:
        run = self._one("SELECT * FROM runs WHERE id = ?", run_id)
        if run is None:
            raise InvariantError(f"run {run_id} does not exist")
        if run["ended_at"] is not None:
            raise InvariantError(f"run {run_id} has ended; start a new run to write")
        return run

    def _topic(self, topic_id: int) -> sqlite3.Row:
        row = self._one("SELECT * FROM topics WHERE id = ?", topic_id)
        if row is None:
            raise InvariantError(f"topic {topic_id} does not exist")
        return row

    def _thread(self, thread_id: int) -> sqlite3.Row:
        row = self._one(
            "SELECT th.*, t.domain_id FROM threads th JOIN topics t ON t.id = th.topic_id WHERE th.id = ?",
            thread_id)
        if row is None:
            raise InvariantError(f"thread {thread_id} does not exist")
        return row

    def _event(self, event_id: int) -> sqlite3.Row:
        row = self._one(
            "SELECT e.*, t.domain_id FROM events e JOIN topics t ON t.id = e.topic_id WHERE e.id = ?",
            event_id)
        if row is None:
            raise InvariantError(f"event {event_id} does not exist")
        return row

    def log_change(self, run_id: int, change_type: str, *, at: str | None = None,
                   domain_id=None, topic_id=None, thread_id=None, event_id=None, detail=None) -> int:
        if change_type not in WEIGHTS:
            raise InvariantError(f"unknown change type {change_type!r}")
        cur = self.con.execute(
            "INSERT INTO change_log (at, change_type, weight, domain_id, topic_id, thread_id, event_id, detail, run_id)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (at or now(), change_type, WEIGHTS[change_type], domain_id, topic_id, thread_id, event_id,
             json.dumps(detail) if isinstance(detail, (dict, list)) else detail, run_id))
        return cur.lastrowid

    # --------------------------------------------------------------- facts --
    def upsert_source(self, src: dict) -> int:
        """Source registry rows are configuration, not judgments; they may be updated."""
        with self.tx():
            self.con.execute(
                "INSERT INTO sources (key, name, tier, domain_hint, fetch_method, url, is_reference, active)"
                " VALUES (?,?,?,?,?,?,?,1)"
                " ON CONFLICT(key) DO UPDATE SET name=excluded.name, tier=excluded.tier,"
                " domain_hint=excluded.domain_hint, fetch_method=excluded.fetch_method, url=excluded.url,"
                " is_reference=excluded.is_reference, active=1",
                (src["key"], src["name"], src["tier"], src.get("domain"), src["method"], src["url"],
                 int(bool(src.get("reference")))))
        return self._one("SELECT id FROM sources WHERE key = ?", src["key"])["id"]

    def add_raw_item(self, source_id: int, it: dict, fetched_at: str) -> int | None:
        """Insert a raw item as fetched. Returns the new id, or None if (source, url) exists."""
        h = content_hash(it["title"], it.get("summary"), it.get("content"))
        cur = self.con.execute(
            "INSERT OR IGNORE INTO raw_items (source_id, url, title, summary, content, author, published_at,"
            " fetched_at, content_hash, extra) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (source_id, it["url"], it["title"], it.get("summary"), it.get("content"), it.get("author"),
             it.get("published_at"), fetched_at, h, json.dumps(it.get("extra") or {})))
        return cur.lastrowid if cur.rowcount else None

    def log_fetch(self, source_id: int, *, since: str | None, items_seen: int, items_new: int,
                  error: str | None = None) -> None:
        self.con.execute(
            "INSERT INTO fetch_log (source_id, at, since, items_seen, items_new, error) VALUES (?,?,?,?,?,?)",
            (source_id, now(), since, items_seen, items_new, error))

    # ---------------------------------------------------------------- runs --
    def start_run(self, kind: str, model: str, prompt_version: str, note: str | None = None) -> int:
        if kind not in RUN_KINDS:
            raise InvariantError(f"unknown run kind {kind!r}")
        if not model or not prompt_version:
            raise InvariantError("a run must record its model and prompt version")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO runs (kind, model, prompt_version, started_at, note) VALUES (?,?,?,?,?)",
                (kind, model, prompt_version, now(), note))
        return cur.lastrowid

    def end_run(self, run_id: int, note: str | None = None) -> None:
        self._run(run_id)
        with self.tx():
            self.con.execute("UPDATE runs SET ended_at = ?, note = COALESCE(?, note) WHERE id = ?",
                             (now(), note, run_id))

    # ----------------------------------------------------- domains, topics --
    def add_domain(self, name: str, position: int) -> int:
        with self.tx():
            cur = self.con.execute("INSERT INTO domains (name, position) VALUES (?, ?)", (name, position))
        return cur.lastrowid

    def add_topic(self, run_id: int, domain_id: int, name: str, position: int, *, at: str | None = None) -> int:
        self._run(run_id)
        if self._one("SELECT 1 FROM domains WHERE id = ?", domain_id) is None:
            raise InvariantError(f"domain {domain_id} does not exist")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO topics (domain_id, name, position, created_at, run_id) VALUES (?,?,?,?,?)",
                (domain_id, name, position, at or now(), run_id))
        return cur.lastrowid

    def set_topic_narrative(self, run_id: int, topic_id: int, narrative: str, *, rationale: str | None = None,
                            confirmed: bool = False, at: str | None = None) -> int:
        """Write a new narrative version and supersede the current one. The first
        narrative of a topic is not a revision and logs no change."""
        run = self._run(run_id)
        topic = self._topic(topic_id)
        if not narrative or not narrative.strip():
            raise InvariantError("a topic narrative cannot be empty")
        if confirmed and run["kind"] != "human":
            raise InvariantError("only a human run can mark a narrative as confirmed")
        ts = now()
        with self.tx():
            prev = self._one("SELECT id FROM topic_versions WHERE topic_id = ? AND superseded_at IS NULL", topic_id)
            if prev:
                self.con.execute("UPDATE topic_versions SET superseded_at = ? WHERE id = ?", (ts, prev["id"]))
            cur = self.con.execute(
                "INSERT INTO topic_versions (topic_id, narrative, rationale, confirmed_by_human, run_id, recorded_at)"
                " VALUES (?,?,?,?,?,?)",
                (topic_id, narrative.strip(), rationale, int(confirmed), run_id, ts))
            if prev:
                self.log_change(run_id, "narrative_revised", at=at, domain_id=topic["domain_id"],
                                topic_id=topic_id, detail={"version_id": cur.lastrowid})
        return cur.lastrowid

    # ------------------------------------------------------------- threads --
    def add_thread(self, run_id: int, topic_id: int, title: str, *, at: str | None = None) -> int:
        self._run(run_id)
        topic = self._topic(topic_id)
        if not title or not title.strip():
            raise InvariantError("a thread needs a subject-specific title")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO threads (topic_id, title, status, created_at, run_id) VALUES (?,?,?,?,?)",
                (topic_id, title.strip(), "active", now(), run_id))
            self.log_change(run_id, "thread_created", at=at, domain_id=topic["domain_id"], topic_id=topic_id,
                            thread_id=cur.lastrowid, detail={"title": title.strip()})
        return cur.lastrowid

    def thread_event_ids(self, thread_id: int) -> set[int]:
        rows = self.con.execute(
            "SELECT event_id FROM event_threads WHERE thread_id = ? AND invalidated_at IS NULL", (thread_id,))
        return {r[0] for r in rows}

    def check_state_points(self, thread_id: int, state_points: list[str]) -> list[str]:
        """Invariant 5: every state point cites at least one event of this thread."""
        linked = self.thread_event_ids(thread_id)
        problems = []
        for i, point in enumerate(state_points, 1):
            cited = [int(x) for x in CITATION.findall(point)]
            if not cited:
                problems.append(f"state point {i} cites no event: {point!r}")
            for eid in cited:
                if eid not in linked:
                    problems.append(f"state point {i} cites event {eid}, which is not in thread {thread_id}")
        return problems

    def set_thread_state(self, run_id: int, thread_id: int, state_points: list[str], drivers: list[str],
                         expected_next: list[str], *, rationale: str | None = None, at: str | None = None) -> int:
        """Write a new thread version and supersede the current one. The first
        version is part of thread creation and logs no separate change."""
        self._run(run_id)
        thread = self._thread(thread_id)
        if not state_points:
            raise InvariantError("a thread state needs at least one point")
        for name, val in (("state_points", state_points), ("drivers", drivers), ("expected_next", expected_next)):
            if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
                raise InvariantError(f"{name} must be a list of non-empty strings")
        problems = self.check_state_points(thread_id, state_points)
        if problems:
            raise InvariantError("invariant 5: " + "; ".join(problems))
        ts = now()
        with self.tx():
            prev = self._one("SELECT id FROM thread_versions WHERE thread_id = ? AND superseded_at IS NULL", thread_id)
            if prev:
                self.con.execute("UPDATE thread_versions SET superseded_at = ? WHERE id = ?", (ts, prev["id"]))
            cur = self.con.execute(
                "INSERT INTO thread_versions (thread_id, state_points, drivers, expected_next, rationale, run_id,"
                " recorded_at) VALUES (?,?,?,?,?,?,?)",
                (thread_id, json.dumps(state_points), json.dumps(drivers), json.dumps(expected_next), rationale,
                 run_id, ts))
            if prev:
                self.log_change(run_id, "thread_revised", at=at, domain_id=thread["domain_id"],
                                topic_id=thread["topic_id"], thread_id=thread_id,
                                detail={"version_id": cur.lastrowid})
        return cur.lastrowid

    def set_thread_status(self, run_id: int, thread_id: int, status: str, reason: str) -> None:
        """Lifecycle flag (active / dormant / rejected). Content stays in versions."""
        self._run(run_id)
        thread = self._thread(thread_id)
        if status not in THREAD_STATUSES:
            raise InvariantError(f"unknown thread status {status!r}")
        with self.tx():
            self.con.execute("UPDATE threads SET status = ? WHERE id = ?", (status, thread_id))
            self.log_change(run_id, "thread_revised", domain_id=thread["domain_id"], topic_id=thread["topic_id"],
                            thread_id=thread_id, detail={"status": status, "previous": thread["status"],
                                                         "reason": reason})

    # -------------------------------------------------------------- events --
    def add_event(self, run_id: int, topic_id: int, title: str, occurred_at: str, status: str,
                  items: list[tuple[int, str]], *, summary: str | None = None, is_backfill: bool = False,
                  thread_id: int | None = None, link_kind: str = "formal", relation: str | None = None,
                  link_rationale: str | None = None, at: str | None = None) -> int:
        """Create an event with its sources (invariants 3 and 4), optionally linked to a thread."""
        run = self._run(run_id)
        topic = self._topic(topic_id)
        if status not in EVENT_STATUSES:
            raise InvariantError(f"unknown event status {status!r}")
        if not title or not title.strip():
            raise InvariantError("an event needs a title")
        if not items:
            raise InvariantError("invariant 4: an event needs at least one source item")
        if run["kind"] == "backfill" and not is_backfill:
            raise InvariantError("invariant 7: events written by a backfill run must carry is_backfill = 1")
        ids = [i for i, _ in items]
        if len(set(ids)) != len(ids):
            raise InvariantError("invariant 3: the same raw item is listed twice for one event")
        for raw_id, role in items:
            if role not in SOURCE_ROLES:
                raise InvariantError(f"unknown source role {role!r}")
            if self._one("SELECT 1 FROM raw_items WHERE id = ?", raw_id) is None:
                raise InvariantError(f"raw item {raw_id} does not exist")
            used = self._one("SELECT event_id FROM event_sources WHERE raw_item_id = ?", raw_id)
            if used:
                raise InvariantError(f"invariant 3: raw item {raw_id} already backs event {used['event_id']}")
        q = ",".join("?" * len(ids))
        first_seen = self._one(f"SELECT MIN(fetched_at) FROM raw_items WHERE id IN ({q})", *ids)[0]
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO events (topic_id, title, summary, occurred_at, first_seen_at, recorded_at, status,"
                " is_backfill, run_id) VALUES (?,?,?,?,?,?,?,?,?)",
                (topic_id, title.strip(), summary, occurred_at, first_seen, now(), status, int(is_backfill), run_id))
            eid = cur.lastrowid
            self.con.executemany("INSERT INTO event_sources (event_id, raw_item_id, role) VALUES (?,?,?)",
                                 [(eid, i, r) for i, r in items])
            self.con.execute(
                "INSERT INTO event_status_history (event_id, status, reason, run_id, recorded_at) VALUES (?,?,?,?,?)",
                (eid, status, "initial", run_id, now()))
            if thread_id is not None:
                self._link(run_id, eid, thread_id, link_kind, relation, link_rationale)
            self.log_change(run_id, "event_added", at=at or occurred_at, domain_id=topic["domain_id"],
                            topic_id=topic_id, thread_id=thread_id, event_id=eid)
        return eid

    def _link(self, run_id, event_id, thread_id, kind, relation, rationale) -> int:
        event = self._event(event_id)
        thread = self._thread(thread_id)
        if kind not in LINK_KINDS:
            raise InvariantError(f"unknown link kind {kind!r}")
        if kind == "formal":
            if relation not in FORMAL_RELATIONS:
                raise InvariantError(
                    f"invariant 6: a formal link needs an explicit relation ({', '.join(sorted(FORMAL_RELATIONS))})")
            if thread["topic_id"] != event["topic_id"]:
                raise InvariantError("a formally linked event must share its thread's home topic")
            other = self._one("SELECT thread_id FROM event_threads WHERE event_id = ? AND kind = 'formal'"
                              " AND invalidated_at IS NULL", event_id)
            if other:
                raise InvariantError(f"event {event_id} already belongs formally to thread {other['thread_id']}")
        elif relation is not None and relation not in FORMAL_RELATIONS:
            raise InvariantError(f"unknown relation {relation!r}")
        if self._one("SELECT 1 FROM event_threads WHERE event_id = ? AND thread_id = ? AND invalidated_at IS NULL",
                     event_id, thread_id):
            raise InvariantError(f"event {event_id} is already linked to thread {thread_id}")
        cur = self.con.execute(
            "INSERT INTO event_threads (event_id, thread_id, kind, relation, rationale, run_id, recorded_at)"
            " VALUES (?,?,?,?,?,?,?)", (event_id, thread_id, kind, relation, rationale, run_id, now()))
        return cur.lastrowid

    def link_event_thread(self, run_id: int, event_id: int, thread_id: int, *, kind: str = "formal",
                          relation: str | None = None, rationale: str | None = None, at: str | None = None) -> int:
        self._run(run_id)
        with self.tx():
            link_id = self._link(run_id, event_id, thread_id, kind, relation, rationale)
            thread = self._thread(thread_id)
            self.log_change(run_id, "event_linked", at=at, domain_id=thread["domain_id"],
                            topic_id=thread["topic_id"], thread_id=thread_id, event_id=event_id,
                            detail={"kind": kind})
        return link_id

    def unlink_event_thread(self, run_id: int, event_id: int, thread_id: int, reason: str) -> None:
        """Invalidate a link (the row is kept with invalidated_at)."""
        self._run(run_id)
        thread = self._thread(thread_id)
        row = self._one("SELECT id FROM event_threads WHERE event_id = ? AND thread_id = ? AND invalidated_at IS NULL",
                        event_id, thread_id)
        if row is None:
            raise InvariantError(f"event {event_id} is not linked to thread {thread_id}")
        cited = self._one(
            "SELECT 1 FROM thread_versions WHERE thread_id = ? AND superseded_at IS NULL AND state_points LIKE ?",
            thread_id, f"%[#{event_id}]%")
        if cited:
            raise InvariantError(
                f"invariant 5: thread {thread_id}'s current state cites event {event_id}; revise the state first")
        with self.tx():
            self.con.execute("UPDATE event_threads SET invalidated_at = ?, rationale = COALESCE(rationale, '') || ?"
                             " WHERE id = ?", (now(), f" [invalidated: {reason}]", row["id"]))
            self.log_change(run_id, "thread_revised", domain_id=thread["domain_id"], topic_id=thread["topic_id"],
                            thread_id=thread_id, event_id=event_id, detail={"unlinked": event_id, "reason": reason})

    def set_event_status(self, run_id: int, event_id: int, status: str, reason: str, *, at: str | None = None) -> None:
        """Status is a judgment with history: the current value lives on the event,
        every value ever held lives in event_status_history."""
        self._run(run_id)
        event = self._event(event_id)
        if status not in EVENT_STATUSES:
            raise InvariantError(f"unknown event status {status!r}")
        if status == event["status"]:
            raise InvariantError(f"event {event_id} is already {status}")
        if not reason:
            raise InvariantError("a status change needs a reason")
        thread = self._one("SELECT thread_id FROM event_threads WHERE event_id = ? AND invalidated_at IS NULL"
                           " AND kind = 'formal'", event_id)
        with self.tx():
            self.con.execute("UPDATE events SET status = ? WHERE id = ?", (status, event_id))
            self.con.execute(
                "INSERT INTO event_status_history (event_id, status, reason, run_id, recorded_at) VALUES (?,?,?,?,?)",
                (event_id, status, reason, run_id, now()))
            self.log_change(run_id, "status_changed", at=at, domain_id=event["domain_id"],
                            topic_id=event["topic_id"], thread_id=thread["thread_id"] if thread else None,
                            event_id=event_id, detail={"from": event["status"], "to": status, "reason": reason})

    def revise_event(self, run_id: int, event_id: int, *, title: str | None = None, summary: str | None = None,
                     topic_id: int | None = None, reason: str) -> None:
        """Correct an event's title, summary or home topic. The previous values are
        kept in the change log detail. Only a human run may do this in M0."""
        run = self._run(run_id)
        if run["kind"] != "human":
            raise InvariantError("events are revised only through human corrections in M0")
        event = self._event(event_id)
        if topic_id is not None and topic_id != event["topic_id"]:
            self._topic(topic_id)
            formal = self._one("SELECT thread_id FROM event_threads WHERE event_id = ? AND kind = 'formal'"
                               " AND invalidated_at IS NULL", event_id)
            if formal:
                raise InvariantError("unlink the event from its thread before moving it to another topic")
        new = {"title": title or event["title"], "summary": summary if summary is not None else event["summary"],
               "topic_id": topic_id or event["topic_id"]}
        old = {k: event[k] for k in new}
        with self.tx():
            self.con.execute("UPDATE events SET title = ?, summary = ?, topic_id = ? WHERE id = ?",
                             (new["title"], new["summary"], new["topic_id"], event_id))
            topic = self._topic(new["topic_id"])
            self.log_change(run_id, "thread_revised", domain_id=topic["domain_id"], topic_id=topic["id"],
                            event_id=event_id, detail={"revised_event": event_id, "before": old, "reason": reason})


# ------------------------------------------------------------------- check --
def check(con: sqlite3.Connection) -> list[str]:
    """Re-verify every invariant over the whole database. Returns violations."""
    v: list[str] = []
    q = lambda sql, *a: con.execute(sql, a).fetchall()  # noqa: E731

    # 1. Facts are immutable: the stored hash still matches the stored text.
    for r in q("SELECT id, title, summary, content, content_hash FROM raw_items"):
        if content_hash(r["title"], r["summary"], r["content"]) != r["content_hash"]:
            v.append(f"[1] raw item {r['id']} no longer matches its content hash")

    # 2. Append-only versions: at most one current version, older ones stamped.
    for table, key in (("topic_versions", "topic_id"), ("thread_versions", "thread_id")):
        for r in q(f"SELECT {key} k, COUNT(*) n FROM {table} WHERE superseded_at IS NULL GROUP BY {key} HAVING n > 1"):
            v.append(f"[2] {key} {r['k']} has {r['n']} current versions in {table}")
        for r in q(f"SELECT a.id FROM {table} a WHERE a.superseded_at IS NOT NULL AND NOT EXISTS"
                   f" (SELECT 1 FROM {table} b WHERE b.{key} = a.{key} AND b.recorded_at >= a.superseded_at)"):
            v.append(f"[2] {table} row {r['id']} is superseded but nothing replaced it")

    # 3. One event per raw item.
    for r in q("SELECT raw_item_id, COUNT(*) n FROM event_sources GROUP BY raw_item_id HAVING n > 1"):
        v.append(f"[3] raw item {r['raw_item_id']} backs {r['n']} events")

    # 4. Every event has at least one source.
    for r in q("SELECT e.id FROM events e WHERE NOT EXISTS (SELECT 1 FROM event_sources s WHERE s.event_id = e.id)"):
        v.append(f"[4] event {r['id']} has no source")

    # 5. Every thread state point cites an event of that thread (all versions).
    links: dict[int, set[int]] = {}
    for r in q("SELECT thread_id, event_id FROM event_threads WHERE invalidated_at IS NULL"):
        links.setdefault(r["thread_id"], set()).add(r["event_id"])
    all_links: dict[int, set[int]] = {}
    for r in q("SELECT thread_id, event_id FROM event_threads"):
        all_links.setdefault(r["thread_id"], set()).add(r["event_id"])
    for r in q("SELECT id, thread_id, state_points, superseded_at FROM thread_versions"):
        pool = links if r["superseded_at"] is None else all_links
        for i, point in enumerate(json.loads(r["state_points"]), 1):
            cited = [int(x) for x in CITATION.findall(point)]
            if not cited:
                v.append(f"[5] thread {r['thread_id']} version {r['id']} point {i} cites no event")
            for eid in cited:
                if eid not in pool.get(r["thread_id"], set()):
                    v.append(f"[5] thread {r['thread_id']} version {r['id']} point {i} cites event {eid},"
                             " which is not in the thread")

    # 6. Formal vs candidate links.
    for r in q("SELECT id, kind, relation FROM event_threads"):
        if r["kind"] not in LINK_KINDS:
            v.append(f"[6] link {r['id']} has unknown kind {r['kind']!r}")
        elif r["kind"] == "formal" and r["relation"] not in FORMAL_RELATIONS:
            v.append(f"[6] formal link {r['id']} has no explicit relation")
    for r in q("SELECT event_id, COUNT(*) n FROM event_threads WHERE kind = 'formal' AND invalidated_at IS NULL"
               " GROUP BY event_id HAVING n > 1"):
        v.append(f"[6] event {r['event_id']} belongs formally to {r['n']} threads")
    for r in q("SELECT l.id, e.id eid FROM event_threads l JOIN events e ON e.id = l.event_id"
               " JOIN threads t ON t.id = l.thread_id WHERE l.kind = 'formal' AND l.invalidated_at IS NULL"
               " AND t.topic_id != e.topic_id"):
        v.append(f"[6] event {r['eid']} is formally linked to a thread under a different topic")

    # 7. Backfill events are marked as such.
    for r in q("SELECT e.id FROM events e JOIN runs r ON r.id = e.run_id WHERE r.kind = 'backfill'"
               " AND e.is_backfill = 0"):
        v.append(f"[7] event {r['id']} was written by a backfill run but is not marked is_backfill")

    # Every model-written row points at a run that records model and prompt version.
    for r in q("SELECT id FROM runs WHERE model = '' OR prompt_version = ''"):
        v.append(f"[run] run {r['id']} does not record model and prompt version")
    for r in q("PRAGMA foreign_key_check"):
        v.append(f"[fk] {r[0]} row {r[1]} points at a missing {r[2]}")

    # Enumerated values.
    for r in q("SELECT id, status FROM events"):
        if r["status"] not in EVENT_STATUSES:
            v.append(f"[enum] event {r['id']} has unknown status {r['status']!r}")
    for r in q("SELECT event_id, raw_item_id, role FROM event_sources"):
        if r["role"] not in SOURCE_ROLES:
            v.append(f"[enum] source {r['raw_item_id']} of event {r['event_id']} has unknown role {r['role']!r}")
    return v
