"""M2-7 corrections: the user's fixes to the structure, applied as new rows (invariants 10, 13).

Every correction
- runs under its own run of kind `human` (model "user", prompt version `correction-v1`), so
  each written row is attributable to the user and never to a model;
- is recorded in user.db.corrections: the flagged correction it resolves (`correction_id`),
  or a new row describing it, resolved at once;
- writes only through store.py, which keeps the AI's original judgment rows: accuracy is
  computed from those (assignment_judgments, the first thread versions), not from the result.

    link            an event to a thread (formal, naming the thread's subject; or candidate);
                    a live candidate link is upgraded in place
    unlink          invalidate a link; with revise_state, first a new thread version that no
                    longer cites the event (points citing only it are dropped)
    merge_events    fold B into A                    split_event   move items into a new event
    move_event      change an event's home topic     status        set an event's status
    reject_thread   the thread is wrong; its events are released
    merge_threads   fold B into A                    rename_thread correct a title
    resolution      set what became of a claim or expectation (M3-4): the resolver's own rows stay,
                    and the correction is a new outcome row under the human run
"""
from __future__ import annotations

import json
import re
import sqlite3

from . import db
from .store import InvariantError, Store

RUN_MODEL = "user"
RUN_VERSION = "correction-v1"
CITE = re.compile(r"\s*\[#(\d+)\]")
TARGETS = {"link": "event", "unlink": "event", "merge_events": "event", "split_event": "event",
           "move_event": "event", "status": "event", "reject_thread": "thread", "merge_threads": "thread",
           "rename_thread": "thread", "resolution": "claim"}


class CorrectionError(ValueError):
    """A correction that cannot be applied as asked (nothing is written)."""


# ------------------------------------------------------------- user.db side --
def _record(ucon: sqlite3.Connection, action: str, target_id: int, note: str, correction_id: int | None,
            target_type: str | None = None) -> int:
    """Resolve the flagged correction, or record this one as a resolved correction. Returns its id."""
    if correction_id is not None:
        row = ucon.execute("SELECT id, resolved_at FROM corrections WHERE id = ?", (correction_id,)).fetchone()
        if row is None:
            raise CorrectionError(f"correction {correction_id} does not exist")
        if row["resolved_at"] is not None:
            raise CorrectionError(f"correction {correction_id} is already resolved")
        ucon.execute("UPDATE corrections SET resolved_at = ? WHERE id = ?", (db.now(), correction_id))
        return correction_id
    cur = ucon.execute("INSERT INTO corrections (target_type, target_id, note, created_at, resolved_at)"
                       " VALUES (?,?,?,?,?)", (target_type or TARGETS[action], target_id, note, db.now(), db.now()))
    return cur.lastrowid


def _check_open(ucon, correction_id):
    if correction_id is None:
        return
    row = ucon.execute("SELECT resolved_at FROM corrections WHERE id = ?", (correction_id,)).fetchone()
    if row is None:
        raise CorrectionError(f"correction {correction_id} does not exist")
    if row["resolved_at"] is not None:
        raise CorrectionError(f"correction {correction_id} is already resolved")


# ------------------------------------------------------------------ actions --
def _without(points: list[str], event_id: int) -> list[str]:
    """State points with every citation of `event_id` removed; a point that cited only it is dropped."""
    out = []
    for p in points:
        cited = [int(x) for x in CITE.findall(p)]
        if event_id not in cited:
            out.append(p)
        elif any(c != event_id for c in cited):
            out.append(re.sub(rf"\s*\[#{event_id}\]", "", p))
    return out


def _link(s: Store, run, event, thread, relation=None, kind="formal", reason=""):
    prior = s.con.execute("SELECT kind FROM event_threads WHERE event_id = ? AND thread_id = ? AND invalidated_at"
                          " IS NULL", (event, thread)).fetchone()
    if relation is None and kind == "formal":
        sc = s.thread_scope(thread)
        relation = sc["relation"] if sc else None
        if relation is None:
            raise CorrectionError(f"thread {thread} has no recorded relation; give one with --relation")
    if prior is not None and prior["kind"] == kind:
        raise CorrectionError(f"event {event} is already linked to thread {thread} as {kind}")
    if prior is not None and kind == "formal":
        return s.upgrade_link(run, event, thread, relation=relation, rationale=reason)
    if prior is not None:
        raise CorrectionError(f"event {event} is formally linked to thread {thread}; unlink it first")
    return s.link_event_thread(run, event, thread, kind=kind, relation=relation, rationale=reason)


def _unlink(s: Store, run, event, thread, revise_state=False, reason=""):
    v = s.con.execute("SELECT state_points, drivers, expected_next FROM thread_versions WHERE thread_id = ?"
                      " AND superseded_at IS NULL", (thread,)).fetchone()
    if v is not None:
        points = json.loads(v["state_points"])
        if any(event in [int(x) for x in CITE.findall(p)] for p in points):
            if not revise_state:
                raise CorrectionError(f"thread {thread}'s state cites event {event}; add --revise-state to write a"
                                      " new version without it, or revise the state first")
            kept = _without(points, event)
            if not kept:
                raise CorrectionError(f"every state point of thread {thread} rests on event {event}; reject the"
                                      " thread or write a new state by hand")
            s.set_thread_state(run, thread, kept, json.loads(v["drivers"]), json.loads(v["expected_next"]),
                               rationale=f"correction: event {event} removed from the thread")
    s.unlink_event_thread(run, event, thread, reason or "correction")


def apply(world: sqlite3.Connection, user: sqlite3.Connection, action: str, *, correction_id: int | None = None,
          reason: str = "", **kw) -> dict:
    """Apply one correction. Raises CorrectionError (or InvariantError) and writes nothing when
    it cannot be applied. Returns {run_id, correction_id, result}."""
    if action not in TARGETS:
        raise CorrectionError(f"unknown correction {action!r}")
    _check_open(user, correction_id)
    s = Store(world)
    note = f"{action} {json.dumps(kw, sort_keys=True)}" + (f": {reason}" if reason else "")
    run = s.start_run("human", RUN_MODEL, RUN_VERSION,
                      note=f"wp correct {action}" + (f" (correction {correction_id})" if correction_id else ""))
    why = reason or f"correction ({action})"
    result = None
    try:
        with s.tx():
            if action == "link":
                result = _link(s, run, kw["event"], kw["thread"], kw.get("relation"), kw.get("kind", "formal"), why)
            elif action == "unlink":
                _unlink(s, run, kw["event"], kw["thread"], kw.get("revise_state", False), why)
            elif action == "merge_events":
                s.merge_events(run, kw["keep"], kw["absorb"], why)
            elif action == "split_event":
                result = s.split_event(run, kw["event"], kw["items"], title=kw["title"], reason=why,
                                       occurred_at=kw.get("date"))
            elif action == "move_event":
                s.revise_event(run, kw["event"], topic_id=kw["topic"], reason=why)
            elif action == "status":
                s.set_event_status(run, kw["event"], kw["status"], why)
            elif action == "reject_thread":
                s.set_thread_status(run, kw["thread"], "rejected", why)
            elif action == "merge_threads":
                s.merge_threads(run, kw["keep"], kw["absorb"], why)
            elif action == "rename_thread":
                s.rename_thread(run, kw["thread"], kw["title"], why)
            elif action == "resolution":
                result = s.set_outcome(run, kw["kind"], kw["target"], kw["status"], why, event_id=kw.get("event"))
    except (CorrectionError, InvariantError):
        s.end_run(run, note=json.dumps({"failed": action, **kw}))
        raise
    s.end_run(run)
    if action == "resolution":
        cid = _record(user, action, kw["target"], note, correction_id, target_type=kw["kind"])
    else:
        cid = _record(user, action, kw.get("event", kw.get("thread", kw.get("keep"))), note, correction_id)
    return {"run_id": run, "correction_id": cid, "result": result}


# ---------------------------------------------------------------- gold v2 --
def export_gold_v2(world: sqlite3.Connection, user: sqlite3.Connection, out) -> dict:
    """curation/gold_v2.json: the live period's thread membership, each event marked by where
    the answer comes from: `human` (a correction touched the event), `audit:<verdict>` (the
    user audited its link), or `model` (unreviewed). Plus every assignment judgment the AI made,
    with what became of it, so assign accuracy is computed from the AI's original rows and
    only the reviewed ones count. gold_v1.json (the M0 window) is unchanged and referred to."""
    from collections import Counter
    from pathlib import Path
    human_runs = {r[0] for r in world.execute("SELECT id FROM runs WHERE kind = 'human'")}
    touched = {r[0] for r in world.execute("SELECT event_id FROM change_log WHERE event_id IS NOT NULL AND run_id IN"
                                           f" ({','.join('?' * len(human_runs))})", sorted(human_runs))} \
        if human_runs else set()
    touched |= {r[0] for r in world.execute(
        "SELECT event_id FROM event_threads WHERE run_id IN (SELECT id FROM runs WHERE kind = 'human')")}
    audits = {}
    for r in user.execute("SELECT kind, target_id, verdict FROM audits ORDER BY id"):
        audits[(r["kind"], r["target_id"])] = r["verdict"]          # the latest verdict counts
    link_of = {}
    for r in world.execute("SELECT l.id, l.event_id, l.thread_id FROM event_threads l JOIN threads th ON"
                           " th.id = l.thread_id WHERE l.kind = 'formal' AND l.invalidated_at IS NULL"
                           " AND th.status = 'active' AND th.merged_into IS NULL"):
        link_of[r["event_id"]] = (r["thread_id"], r["id"])
    events = []
    for r in world.execute("SELECT e.id, e.title, e.occurred_at, e.status, t.name topic FROM events e JOIN topics t"
                           " ON t.id = e.topic_id WHERE e.is_backfill = 0 AND e.retired_at IS NULL ORDER BY e.id"):
        th, lid = link_of.get(r["id"], (None, None))
        if r["id"] in touched:
            evidence = "human"
        elif lid is not None and ("link", lid) in audits:
            evidence = f"audit:{audits[('link', lid)]}"
        else:
            evidence = "model"
        events.append({"id": r["id"], "title": r["title"], "date": (r["occurred_at"] or "")[:10],
                       "topic": r["topic"], "status": r["status"], "thread_id": th, "evidence": evidence})
    ev_by_id = {e["id"]: e for e in events}
    judged = []
    for r in world.execute("SELECT id, event_id, decision, thread_id, link_id, run_id FROM assignment_judgments"
                           " ORDER BY id"):
        e = ev_by_id.get(r["event_id"])
        now_t = e["thread_id"] if e else None
        if r["decision"] == "attach" and r["link_id"] is not None and ("link", r["link_id"]) in audits:
            outcome = f"audited {audits[('link', r['link_id'])]}"
        elif e is not None and e["evidence"] == "human":
            if r["decision"] == "attach":         # a formal claim: did the user's correction leave it standing?
                outcome = "confirmed by correction" if now_t == r["thread_id"] else "corrected"
            else:                                 # candidate / none: what the user did instead (for recall)
                outcome = f"user linked it to {now_t}" if now_t is not None else "user left it unlinked"
        else:
            outcome = "unreviewed"
        judged.append({"judgment": r["id"], "event": r["event_id"], "decision": r["decision"],
                       "thread": r["thread_id"], "outcome": outcome})
    attach = [j for j in judged if j["decision"] == "attach"]
    right = sum(1 for j in attach if j["outcome"] in ("audited right", "confirmed by correction"))
    wrong = sum(1 for j in attach if j["outcome"] in ("audited wrong", "corrected"))
    doc = {"version": "gold_v2", "exported_at": db.now(), "base": "curation/gold_v1.json",
           "note": ("The live period (events not from the M0 backfill). `evidence` says where each event's thread"
                    " membership comes from; only `human` and `audit:*` rows are reviewed. Assignment judgments are"
                    " the AI's original rows; precision is computed from the reviewed ones only."),
           "counts": {"live_events": len(events), "by_evidence": dict(Counter(e["evidence"] for e in events)),
                      "assign_attach": len(attach), "attach_reviewed": right + wrong,
                      "attach_precision_reviewed": round(right / (right + wrong), 4) if right + wrong else None,
                      "judgments_by_outcome": dict(Counter(j["outcome"] for j in judged))},
           "events": events, "assignment_judgments": judged}
    Path(out).write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n")
    return doc
