"""M2 routing: which few threads a new event is compared with (plan 7.4). Plain code,
zero tokens, writes nothing; a deterministic function of the database.

Candidate threads are active, unmerged threads in the event's topic or sharing an
entity with it. Each gets a score in [0, 1]:

    score = w_entity  * entity      shared subjects, weighted by how specific they are
          + w_sim     * similarity  cosine of the event to the thread's recent events, rescaled
          + w_topic   * same_topic
          + w_recency * recency     closeness in time to the thread's nearest event

`entity` sums 1/n over shared subjects, where n is the number of threads in scope with
that entity as a subject (OpenAI, the subject of three threads, counts 1/3), plus
`participant_weight` * 1/n over shared participants (n counts threads naming it in any
role); capped at 1. Candidates at or above `floor` are kept, best `top_k` first. A thread
in another topic that shares a subject stays a candidate; turning that into a
`candidate` link rather than a formal one is a later rule, not routing's.

An event has no vector of its own. Its vector is the normalised mean of its non-relay
source items (relays are aggregator copies of another item), or of all its items when
it has only relays. Most events have no 'origin' item (160 of 242 backfill events
cite only reports), so the origin item alone would leave most events without a vector.
A thread's vector is the normalised mean of its `recent_n` latest formal events.

`routing_eval` measures recall of the true thread among the candidates, with zero
model calls, leaving each event out of its thread and splitting the window by date.

`assign` (M2-4) is the stage after routing: for live events with no formal thread and
no judgment yet, it asks the judge tier (prompts/assign.md) whether each belongs to one
of its candidate threads, and writes the answer through store.py. See its docstring.
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

import numpy as np

from . import cards, embed, llm
from .cards import within
from .pipeline import Counts, llm_options
from .store import ASSIGN_DECISIONS, CONFIDENCES, FORMAL_RELATIONS, InvariantError, Store

log = logging.getLogger("worldpulse.structure")


@dataclass(frozen=True)
class Config:
    top_k: int = 4                  # candidate threads kept per event
    floor: float = 0.30             # a thread scoring below this is not a candidate
    recent_n: int = 5               # a thread's vector: mean of its latest this many events
    recency_days: int = 30          # recency falls linearly from 1 to 0 over this many days to the nearest thread event
    w_entity: float = 0.45          # weight of entity overlap (the four weights sum to 1)
    w_sim: float = 0.35             # weight of vector similarity
    w_topic: float = 0.15           # weight of being in the event's topic
    w_recency: float = 0.05         # weight of recency (mostly a tie-breaker)
    participant_weight: float = 0.5  # a shared participant counts this share of a shared subject
    sim_lo: float = 0.55            # cosine at or below this adds nothing (bge-small: unrelated news sits near 0.5)
    sim_hi: float = 0.85            # cosine at or above this adds the full similarity weight
    # assign (M2-4)
    max_events_per_call: int = 8    # events in one assign call (each about 34 tokens plus its candidates)
    max_cards_per_call: int = 6     # thread cards in one assign call (each 190-510 tokens); must be >= top_k
    card_recent: int = 5            # FACTS lines per card
    headlines: int = 3              # dated source headlines shown per event
    reoffer_days: int = 30          # an event left at 'none' is offered again if a thread in its topic or
                                    # around one of its entities is created within this many days
    downgrade_low_attach: bool = True   # a low-confidence attach is recorded as 'candidate'
    workers: int = 3                # parallel assign calls
    # {prompt name: {model, effort, tag, no_cache, cache_only}} as in pipeline.Config.llm; empty = the prompt's tier.
    llm: dict = field(default_factory=dict)


# ------------------------------------------------------------------ data --
def _in(ids) -> str:
    return ",".join("?" * len(ids))


def _day(ts: str | None) -> date | None:
    try:
        return date.fromisoformat(ts[:10]) if ts else None
    except ValueError:
        return None


class _World:
    """Everything routing reads, loaded once per call."""

    def __init__(self, con: sqlite3.Connection, as_of: str | None):
        self.events = {r["id"]: r for r in con.execute(
            "SELECT id, topic_id, occurred_at FROM events WHERE retired_at IS NULL")}
        items = defaultdict(list)
        relays = defaultdict(list)
        for r in con.execute("SELECT event_id, raw_item_id, role FROM event_sources ORDER BY event_id, raw_item_id"):
            if r["event_id"] in self.events:
                (relays if r["role"] == "relay" else items)[r["event_id"]].append(r["raw_item_id"])
        self.items = {e: items.get(e) or relays[e] for e in set(items) | set(relays)}
        self.ents = defaultdict(set)
        for r in con.execute("SELECT event_id, entity_id FROM event_entities"):
            self.ents[r[0]].add(r[1])

        self.threads = {r["id"]: r["topic_id"] for r in con.execute(
            "SELECT id, topic_id FROM threads WHERE status = 'active' AND merged_into IS NULL")}
        self.thread_events = defaultdict(list)     # formal, live, within as_of; oldest first
        for r in con.execute("SELECT event_id, thread_id FROM event_threads"
                             " WHERE kind = 'formal' AND invalidated_at IS NULL"):
            e, t = r["event_id"], r["thread_id"]
            if t in self.threads and e in self.events and within(self.events[e]["occurred_at"], as_of):
                self.thread_events[t].append(e)
        for t in self.thread_events:
            self.thread_events[t].sort(key=lambda e: (self.events[e]["occurred_at"] or "", e))
        if as_of is not None:                       # a thread with no event yet did not exist then
            self.threads = {t: tp for t, tp in self.threads.items() if self.thread_events.get(t)}

        self.roles = defaultdict(dict)              # thread -> {entity: role}
        for r in con.execute("SELECT thread_id, entity_id, role FROM thread_entities WHERE removed_at IS NULL"):
            if r["thread_id"] in self.threads:
                self.roles[r["thread_id"]][r["entity_id"]] = r["role"]
        self.n_subject = defaultdict(int)           # entity -> threads in scope with it as subject
        self.n_any = defaultdict(int)               # entity -> threads in scope naming it at all
        self.by_entity = defaultdict(set)
        for t, roles in self.roles.items():
            for e, role in roles.items():
                self.n_any[e] += 1
                self.by_entity[e].add(t)
                if role == "subject":
                    self.n_subject[e] += 1
        self.by_topic = defaultdict(set)
        for t, tp in self.threads.items():
            self.by_topic[tp].add(t)

        self._con = con
        self._vec: dict[int, np.ndarray | None] = {}
        self._views: dict[tuple[int, int | None], tuple] = {}

    def load_vectors(self, event_ids) -> None:
        need = sorted({i for e in event_ids if e not in self._vec for i in self.items.get(e, [])})
        ids, mat = embed.load(self._con, need)
        row = {i: k for k, i in enumerate(ids)}
        for e in event_ids:
            if e in self._vec:
                continue
            rows = [row[i] for i in self.items.get(e, []) if i in row]
            if not rows:
                self._vec[e] = None
                continue
            v = mat[rows].mean(axis=0)
            n = float(np.linalg.norm(v))
            self._vec[e] = (v / n) if n > 0 else None

    def vec(self, e: int) -> np.ndarray | None:
        return self._vec.get(e)


def _thread_view(w: _World, t: int, exclude: int | None, cfg: Config):
    """(centroid of the latest cfg.recent_n events, event days, event count), without `exclude`."""
    if exclude not in w.thread_events.get(t, ()):
        exclude = None
    key = (t, exclude)
    if key not in w._views:
        w._views[key] = _build_view(w, t, exclude, cfg)
    return w._views[key]


def _build_view(w: _World, t: int, exclude: int | None, cfg: Config):
    evs = [e for e in w.thread_events.get(t, []) if e != exclude]
    vecs = [w.vec(e) for e in evs[-cfg.recent_n:]]
    vecs = [v for v in vecs if v is not None]
    centroid = None
    if vecs:
        c = np.mean(vecs, axis=0)
        n = float(np.linalg.norm(c))
        centroid = c / n if n > 0 else None
    days = [d for d in (_day(w.events[e]["occurred_at"]) for e in evs) if d is not None]
    return centroid, days, len(evs)


def _score_pool(w: _World, eid: int, cfg: Config, exclude_self: bool) -> list[dict]:
    """Every thread in the pool (same topic or a shared entity), scored, best first. No floor, no top_k."""
    ev = w.events[eid]
    ents = w.ents.get(eid, set())
    pool = set(w.by_topic.get(ev["topic_id"], set()))
    for e in ents:
        pool |= w.by_entity.get(e, set())
    v = w.vec(eid)
    d0 = _day(ev["occurred_at"])
    out = []
    for t in sorted(pool):
        roles = w.roles.get(t, {})
        subj = sorted(e for e in ents if roles.get(e) == "subject")
        part = sorted(e for e in ents if roles.get(e) == "participant")
        entity = min(1.0, sum(1 / w.n_subject[e] for e in subj)
                     + cfg.participant_weight * sum(1 / w.n_any[e] for e in part))
        centroid, days, n_events = _thread_view(w, t, eid if exclude_self else None, cfg)
        sim = float(v @ centroid) if (v is not None and centroid is not None) else None
        sim_n = 0.0 if sim is None else min(1.0, max(0.0, (sim - cfg.sim_lo) / (cfg.sim_hi - cfg.sim_lo)))
        gap = min((abs((d0 - d).days) for d in days), default=None) if d0 else None
        recency = 0.0 if gap is None else max(0.0, 1 - gap / cfg.recency_days)
        same_topic = w.threads[t] == ev["topic_id"]
        score = (cfg.w_entity * entity + cfg.w_sim * sim_n + cfg.w_topic * same_topic
                 + cfg.w_recency * recency)
        out.append({"thread_id": t, "score": round(score, 4), "shared_subjects": subj,
                    "shared_participants": part, "entity": round(entity, 4),
                    "similarity": None if sim is None else round(sim, 4), "same_topic": same_topic,
                    "gap_days": gap, "thread_events": n_events})
    out.sort(key=lambda c: (-c["score"], c["thread_id"]))
    return out


def _pools(con, event_ids, cfg, exclude_self, as_of) -> dict[int, list[dict]]:
    w = _World(con, as_of)
    ids = [int(e) for e in event_ids]
    missing = [e for e in ids if e not in w.events]
    if missing:
        raise KeyError(f"events not live or missing: {missing[:10]}")
    w.load_vectors(sorted(set(ids) | {e for evs in w.thread_events.values() for e in evs}))
    return {e: _score_pool(w, e, cfg, exclude_self) for e in ids}


def _cut(pool: list[dict], floor: float, top_k: int) -> list[dict]:
    return [c for c in pool if c["score"] >= floor][:top_k]


def candidates(con: sqlite3.Connection, event_ids, cfg: Config = Config(), *, exclude_self: bool = False,
               as_of: str | None = None) -> dict[int, list[dict]]:
    """{event_id: [candidate, ...]} best first, at most cfg.top_k, each scoring at least cfg.floor.

    exclude_self: route each event as if it were not in any thread (its vector and date
    leave the thread's), for leave-one-out evaluation. as_of: threads as they stood on
    that date: only events on or before it count, and a thread with none is left out.
    The routed events themselves need not fall before as_of."""
    return {e: _cut(p, cfg.floor, cfg.top_k) for e, p in _pools(con, event_ids, cfg, exclude_self, as_of).items()}


# ---------------------------------------------------------------- assign --
ASSIGN_PROMPT = "assign"
ASSIGN_VERSION = "assign-v2"     # keep equal to prompts/assign.md; daily's PROMPT_VERSIONS names it
NO_CANDIDATE_REASON = "no candidate thread (routing)"


def _ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def assign_pool(con: sqlite3.Connection, cfg: Config = Config(), *, event_ids=None) -> tuple[list[int], list[int]]:
    """(fresh, reoffered) live events with no live formal thread. fresh: no assignment
    judgment yet. reoffered: the latest judgment was 'none' and since then, within
    cfg.reoffer_days of it, an active thread was created in the event's topic or with
    one of the event's entities among its current entities; or the latest judgment was not
    an attach and the event absorbed further reports in a later run (they may carry a
    development its title does not). `event_ids` restricts both."""
    rows = {r["id"]: r["topic_id"] for r in con.execute(
        "SELECT e.id, e.topic_id FROM events e WHERE e.retired_at IS NULL AND NOT EXISTS"
        " (SELECT 1 FROM event_threads l JOIN threads th ON th.id = l.thread_id WHERE l.event_id = e.id"
        " AND l.kind = 'formal' AND l.invalidated_at IS NULL AND th.status != 'rejected'"
        " AND th.merged_into IS NULL) ORDER BY e.id")}
    if event_ids is not None:
        keep = {int(e) for e in event_ids}
        rows = {e: t for e, t in rows.items() if e in keep}
    last, judged_run = {}, {}
    for r in con.execute("SELECT event_id, decision, recorded_at, run_id FROM assignment_judgments ORDER BY id"):
        last[r["event_id"]] = (r["decision"], r["recorded_at"])
        judged_run[r["event_id"]] = r["run_id"]
    fresh = [e for e in rows if e not in last]
    left = [e for e in rows if e in last and last[e][0] == "none"]
    reoffered = []
    if left:
        threads = [(r["id"], r["topic_id"], _ts(r["created_at"])) for r in con.execute(
            "SELECT id, topic_id, created_at FROM threads WHERE status = 'active' AND merged_into IS NULL")]
        t_ents = defaultdict(set)
        for r in con.execute("SELECT thread_id, entity_id FROM thread_entities WHERE removed_at IS NULL"):
            t_ents[r[0]].add(r[1])
        e_ents = defaultdict(set)
        for r in con.execute("SELECT event_id, entity_id FROM event_entities"):
            e_ents[r[0]].add(r[1])
        window = timedelta(days=cfg.reoffer_days)
        for e in left:
            at = _ts(last[e][1])
            if at is None:
                continue
            if any(created is not None and at < created <= at + window
                   and (topic == rows[e] or t_ents[t] & e_ents[e]) for t, topic, created in threads):
                reoffered.append(e)
    grown = {r[0]: r[1] for r in con.execute("SELECT event_id, MAX(run_id) FROM change_log"
                                             " WHERE change_type = 'sources_added' GROUP BY event_id")}
    again = set(reoffered)
    reoffered += [e for e in rows if e in last and e not in again and last[e][0] != "attach"
                  and grown.get(e, 0) > judged_run[e]]
    return fresh, sorted(reoffered)


def group_for_assign(cands: dict[int, list[int]], max_events: int, max_cards: int) -> list[tuple[list[int], list[int]]]:
    """Events that share candidate threads go in one call with those threads' cards.
    Greedy and deterministic: events are taken in order of their best candidate, then id;
    each joins the open group it shares the most threads with (fewest new cards on a tie),
    if the group then holds at most max_events events and max_cards cards; otherwise it
    starts a group. Returns [(event ids, thread ids)], both sorted."""
    if any(len(t) > max_cards for t in cands.values()):
        raise ValueError(f"an event has more candidates than max_cards_per_call ({max_cards})")
    groups: list[tuple[list[int], set[int]]] = []
    for e in sorted(cands, key=lambda e: (cands[e][0], e)):
        need = set(cands[e])
        best, best_key = None, None
        for g in groups:
            if len(g[0]) >= max_events:
                continue
            overlap, union = len(need & g[1]), len(need | g[1])
            if not overlap or union > max_cards:
                continue
            key = (overlap, -union)
            if best_key is None or key > best_key:
                best, best_key = g, key
        if best is None:
            groups.append(([e], need))
        else:
            best[0].append(e)
            best[1].update(need)
    return [(sorted(es), sorted(ts)) for es, ts in groups]


def _as_id(x) -> int | None:
    if isinstance(x, bool):
        return None
    if isinstance(x, int):
        return x
    if isinstance(x, str):
        m = re.fullmatch(r"\s*(?:THREAD\s*|T|\[?#)?\s*(\d+)\]?\s*", x, re.I)
        return int(m.group(1)) if m else None
    return None


def _subject_key(name: str) -> str:
    return " ".join(re.sub(r"\s*\([^)]*\)\s*$", "", name).split()).casefold()


def parse_assign(obj, v: dict) -> tuple[list[str], dict[int, dict]]:
    """Every code check of the assign contract (plan 7.8). Returns (problems, {event: decision}).
    v["_events"] = {event: {"topic", "cands"}}, v["_threads"] = {thread: {"topic", "subjects": {key: entity}}}.
    Checks: each event given appears exactly once; the decision and confidence are known
    values; 'none' names no thread, relation or subject; 'attach' and 'candidate' name one
    of that event's candidate threads (all of which are cards given); 'attach' has a
    relation from the four and a subject that is a current subject entity of the thread.
    A 'candidate' keeps a relation or subject only when it is valid. The cross-topic rule
    is applied after the check (see _settle), as the contract says: attach becomes candidate."""
    events, threads = v["_events"], v["_threads"]
    if not isinstance(obj, dict) or not isinstance(obj.get("decisions"), list):
        return ['the reply must be {"decisions": [...]}'], {}
    p: list[str] = []
    out: dict[int, dict] = {}
    seen: set[int] = set()
    for i, d in enumerate(obj["decisions"]):
        if not isinstance(d, dict):
            p.append(f"decisions[{i}] is not an object")
            continue
        e = _as_id(d.get("event"))
        if e is None or e not in events:
            p.append(f"decisions[{i}] names event {d.get('event')!r}, which was not given")
            continue
        if e in seen:
            p.append(f"event {e} appears more than once")
            continue
        seen.add(e)
        dec, conf, reason = d.get("decision"), d.get("confidence"), d.get("reason")
        if dec not in ASSIGN_DECISIONS:
            p.append(f"event {e}: decision {dec!r} is not one of attach, candidate, none")
            continue
        if conf not in CONFIDENCES:
            p.append(f"event {e}: confidence {conf!r} is not high or low")
        if not isinstance(reason, str) or not reason.strip():
            p.append(f"event {e}: reason is missing")
        row = {"event": e, "decision": dec, "thread": None, "relation": None, "subject_id": None,
               "subject": None, "confidence": conf, "reason": reason.strip() if isinstance(reason, str) else None}
        if dec == "none":
            if any(d.get(k) not in (None, "") for k in ("thread", "relation", "subject")):
                p.append(f"event {e}: a 'none' decision names no thread, relation or subject")
            out[e] = row
            continue
        t = _as_id(d.get("thread"))
        if t is None or t not in events[e]["cands"]:
            p.append(f"event {e}: thread {d.get('thread')!r} is not one of its candidate threads"
                     f" {events[e]['cands']}")
            continue
        row["thread"] = t
        subjects = threads[t]["subjects"]
        rel, subj = d.get("relation"), d.get("subject")
        sid = None
        if isinstance(subj, str) and subj.strip():
            sid = subjects.get(_subject_key(subj))
        elif _as_id(subj) in subjects.values():
            sid = _as_id(subj)
        if dec == "attach":
            if rel not in FORMAL_RELATIONS:
                p.append(f"event {e}: attach needs a relation from {sorted(FORMAL_RELATIONS)}, got {rel!r}")
            if sid is None:
                p.append(f"event {e}: subject {subj!r} is not a subject of thread {t}"
                         f" (subjects: {sorted(threads[t]['names'])})")
        row["relation"] = rel if rel in FORMAL_RELATIONS else None
        row["subject_id"] = sid
        row["subject"] = threads[t]["names"].get(sid) if sid is not None else None
        out[e] = row
    missing = sorted(set(events) - seen)
    if missing:
        p.append(f"events missing from the reply: {missing}")
    return p, out


def check_assign(obj, v: dict) -> list[str]:
    """The `check` given to llm.complete_many for the assign prompt."""
    return parse_assign(obj, v)[0]


def _settle(row: dict, events: dict, threads: dict, cfg: Config, c) -> dict:
    """Mechanical rules applied in code after the check: an attach across topics becomes a
    candidate (the store refuses a formal link across topics); a low-confidence attach
    becomes a candidate when cfg.downgrade_low_attach."""
    if row["decision"] != "attach":
        return row
    if threads[row["thread"]]["topic"] != events[row["event"]]["topic"]:
        c["downgraded_cross_topic"] += 1
        return {**row, "decision": "candidate", "downgraded": "cross_topic"}
    if cfg.downgrade_low_attach and row["confidence"] == "low":
        c["downgraded_low_confidence"] += 1
        return {**row, "decision": "candidate", "downgraded": "low_confidence"}
    return row


def _write(store: Store, run_id: int, plan: dict, c) -> None:
    """One event: the link (if any) first, then the judgment carrying its link_id, in one
    transaction. An attach over a live candidate link to the same thread invalidates that
    link and writes the formal one; a candidate over an existing link writes no new link."""
    e, t, dec = plan["event"], plan["thread"], plan["decision"]
    with store.tx():
        link_id = None
        if dec in ("attach", "candidate"):
            prior = store.con.execute("SELECT id, kind FROM event_threads WHERE event_id = ? AND thread_id = ?"
                                      " AND invalidated_at IS NULL", (e, t)).fetchone()
            if prior is not None and dec == "attach" and prior["kind"] == "candidate":
                # One step, so a state point that cites the event stays valid (invariant 5).
                link_id = store.upgrade_link(run_id, e, t, relation=plan["relation"],
                                             subject_entity_id=plan["subject_id"], rationale=plan["reason"])
                c["candidate_links_upgraded"] += 1
            elif prior is None:
                link_id = store.link_event_thread(
                    run_id, e, t, kind="formal" if dec == "attach" else "candidate", relation=plan["relation"],
                    subject_entity_id=plan["subject_id"], rationale=plan["reason"])
            else:
                c["link_existed"] += 1
        store.add_assignment_judgment(run_id, e, dec, plan["candidates"], thread_id=t, relation=plan["relation"],
                                      subject_entity_id=plan["subject_id"], confidence=plan["confidence"],
                                      reason=plan["reason"], link_id=link_id)


def _describe(plan: dict) -> str:
    if plan["decision"] == "none":
        how = "by code" if plan.get("by_code") else f"({plan['confidence']})"
        return f"#{plan['event']} none {how}: {plan['reason']}"
    extra = f" {plan['relation']}" if plan["relation"] else ""
    extra += f", subject {plan['subject']}" if plan["subject"] else ""
    down = f" [downgraded: {plan['downgraded']}]" if plan.get("downgraded") else ""
    return f"#{plan['event']} {plan['decision']} T{plan['thread']}{extra} ({plan['confidence']}){down}: {plan['reason']}"


def _keep_calls(scratch: sqlite3.Connection, con: sqlite3.Connection, after_id: int) -> int:
    """Copy the model calls a dry run made on its scratch copy into `con`'s cache (run_id NULL):
    calls are facts about the model, not the world, and a real run after a dry run then
    costs nothing extra. Returns how many were copied."""
    st = Store(con)
    rows = scratch.execute("SELECT * FROM llm_calls WHERE id > ? ORDER BY id", (after_id,)).fetchall()
    for r in rows:
        st.log_llm_call(run_id=None, tier=r["tier"], model=r["model"], prompt_name=r["prompt_name"],
                        prompt_version=r["prompt_version"], input_hash=r["input_hash"], output=r["output"],
                        ok=bool(r["ok"]), input_tokens=r["input_tokens"], output_tokens=r["output_tokens"],
                        cost_usd=r["cost_usd"], duration_ms=r["duration_ms"], error=r["error"],
                        variant=r["variant"] or "")
    return len(rows)


def _scratch_copy(con: sqlite3.Connection) -> tuple[sqlite3.Connection, str]:
    fd, path = tempfile.mkstemp(prefix="wp-assign-dry-", suffix=".db")
    os.close(fd)
    dst = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    con.backup(dst)
    dst.row_factory = sqlite3.Row
    return dst, path


def assign(con: sqlite3.Connection, run_id: int | None, cfg: Config = Config(), counts=None, *,
           dry_run: bool = False, event_ids=None, echo=print) -> list[dict]:
    """The assign stage (M2-4). Resumable: only events from assign_pool are considered,
    so a rerun asks only for what has no judgment yet (model answers come from the cache).

    1. Route every pooled event (candidates()). An event with no candidate gets a 'none'
       judgment written by code, with no model call.
    2. Group the rest (group_for_assign: at most cfg.max_events_per_call events and
       cfg.max_cards_per_call cards per call) and ask prompts/assign.md, checked by
       check_assign; a reply that fails twice leaves its events pending (no judgment).
    3. Apply the mechanical rules (_settle), then write each event's link and judgment
       through Store in one transaction (_write).

    Counts: events, fresh, reoffered, no_candidates, routed, calls (groups sent), attach,
    candidate, none, downgraded_*, pending, write_failed, plus llm_* from the meter.
    dry_run: nothing is written to `con`; model calls are made against a scratch copy
    (so their cache rows are not kept) and each decision is printed with `echo`.
    Returns one plan per decided event."""
    if not dry_run and run_id is None:
        raise ValueError("assign needs a run unless dry_run")
    if isinstance(counts, dict) or counts is None:
        c = Counts()
    else:
        c = counts
    meter = c.metered()
    store = Store(con)
    fresh, reoffered = assign_pool(con, cfg, event_ids=event_ids)
    ids = fresh + reoffered
    c["events"] += len(ids)
    c["fresh"] += len(fresh)
    c["reoffered"] += len(reoffered)
    plans: list[dict] = []
    if ids:
        routes = candidates(con, ids, cfg)
        for e in ids:
            if not routes[e]:
                plans.append({"event": e, "decision": "none", "thread": None, "relation": None, "subject_id": None,
                              "subject": None, "confidence": None, "reason": NO_CANDIDATE_REASON, "candidates": [],
                              "by_code": True})
        c["no_candidates"] += len(plans)
        routed = {e: [x["thread_id"] for x in routes[e]] for e in ids if routes[e]}
        c["routed"] += len(routed)
        groups = group_for_assign(routed, cfg.max_events_per_call, cfg.max_cards_per_call)
        topic = {r["id"]: r["topic_id"] for r in con.execute(
            f"SELECT id, topic_id FROM events WHERE id IN ({_in(list(routed))})", list(routed))} if routed else {}
        all_t = sorted({t for ts in routed.values() for t in ts})
        t_topic = {r["id"]: r["topic_id"] for r in con.execute(
            f"SELECT id, topic_id FROM threads WHERE id IN ({_in(all_t)})", all_t)} if all_t else {}
        t_subj = defaultdict(dict)
        for r in con.execute("SELECT te.thread_id, en.id, en.name FROM thread_entities te JOIN entities en"
                             " ON en.id = te.entity_id WHERE te.removed_at IS NULL AND te.role = 'subject'"):
            t_subj[r[0]][r[1]] = r[2]
        card = {t: cards.thread_card(con, t, recent=cfg.card_recent) for t in all_t}
        lines = cards.event_lines(con, list(routed)) if routed else {}
        heads = cards.headlines(con, list(routed), limit=cfg.headlines) if routed else {}
        batch = []
        for es, ts in groups:
            ev_lines = [lines[e] + "\n    candidate threads: " + ", ".join(str(t) for t in routed[e])
                        + "".join("\n    source: " + h for h in heads[e]) for e in es]
            batch.append({
                "cards": "\n\n".join(card[t] for t in ts), "events": "\n".join(ev_lines),
                "_events": {e: {"topic": topic[e], "cands": routed[e]} for e in es},
                "_threads": {t: {"topic": t_topic[t], "names": dict(t_subj[t]),
                                 "subjects": {_subject_key(n): i for i, n in t_subj[t].items()}} for t in ts}})
        c["calls"] += len(batch)
        mark = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
        llm_con, scratch = (_scratch_copy(con) if dry_run and batch else (con, None))
        try:
            results = llm.complete_many(llm_con, None if dry_run else run_id, ASSIGN_PROMPT, batch, check_assign,
                                        workers=cfg.workers, meter=meter,
                                        on_done=lambda d, n: log.info("assign call %d/%d done", d, n),
                                        **llm_options(cfg, ASSIGN_PROMPT)) if batch else []
        finally:
            if scratch:
                _keep_calls(llm_con, con, mark)
                llm_con.close()
                os.unlink(scratch)
        for b, res in zip(batch, results):
            if res is None:
                c["pending"] += len(b["_events"])
                log.warning("assign: no valid reply for events %s; left pending", sorted(b["_events"]))
                continue
            _, parsed = parse_assign(res, b)
            for e in sorted(b["_events"]):
                row = _settle(parsed[e], b["_events"], b["_threads"], cfg, c)
                plans.append({**row, "candidates": routes[e]})
    plans.sort(key=lambda p: p["event"])
    for plan in plans:
        if dry_run:
            echo("would write: " + _describe(plan))
            c[plan["decision"]] += 1
            continue
        try:
            _write(store, run_id, plan, c)
        except InvariantError as err:
            c["write_failed"] += 1
            log.warning("assign: event %d not written (%s); left pending", plan["event"], err)
            continue
        c[plan["decision"]] += 1
    if isinstance(counts, dict):
        counts.update(c.out())
    return plans


def run_assign(con: sqlite3.Connection, run_id: int, cfg: Config = Config()) -> dict:
    """assign() as a recorded stage of a run: stage_start, assign, stage_end. Returns its counts."""
    store = Store(con)
    c = Counts()
    store.stage_start(run_id, "assign")
    assign(con, run_id, cfg, c)
    store.stage_end(run_id, "assign", c.out())
    return c.out()


# ------------------------------------------------------------ evaluation --
FLOORS = (0.15, 0.20, 0.25, 0.30, 0.35, 0.40, 0.45)
TOP_KS = (3, 4, 5)
CUTOFF = "2026-11-05"


def _formal_links(con) -> list[tuple[int, int]]:
    return [(r[0], r[1]) for r in con.execute(
        "SELECT et.event_id, et.thread_id FROM event_threads et JOIN events e ON e.id = et.event_id"
        " JOIN threads th ON th.id = et.thread_id WHERE et.kind = 'formal' AND et.invalidated_at IS NULL"
        " AND e.retired_at IS NULL AND th.status = 'active' AND th.merged_into IS NULL"
        " ORDER BY et.event_id, et.thread_id")]


def _reason(pool: list[dict], true_t: int, floor: float, top_k: int) -> str:
    for rank, c in enumerate(pool, 1):
        if c["thread_id"] == true_t:
            if c["score"] < floor:
                why = "no shared entity" if not (c["shared_subjects"] or c["shared_participants"]) else "weak overlap"
                return f"below the floor (score {c['score']:.2f}; {why}; similarity {c['similarity']})"
            return f"outranked (rank {rank} of {len(pool)}, score {c['score']:.2f})"
    return "not in the pool: different topic and no shared entity"


def _measure(pools: dict[int, list[dict]], truth: dict[int, int], floor: float, top_k: int) -> dict:
    hits, ranks, sizes, misses = 0, [], [], []
    for e, t in truth.items():
        cand = _cut(pools[e], floor, top_k)
        sizes.append(len(cand))
        ids = [c["thread_id"] for c in cand]
        if t in ids:
            hits += 1
            ranks.append(ids.index(t) + 1)
        else:
            misses.append({"event_id": e, "thread_id": t, "reason": _reason(pools[e], t, floor, top_k),
                           "got": ids})
    n = len(truth)
    return {"n": n, "recall": hits / n if n else None, "mean_rank": float(np.mean(ranks)) if ranks else None,
            "per_event": float(np.mean(sizes)) if sizes else 0.0, "misses": misses}


def _unattached(pools: dict[int, list[dict]], ids, floor, top_k) -> dict:
    sizes = [len(_cut(pools[e], floor, top_k)) for e in ids]
    return {"n": len(sizes), "zero": sum(s == 0 for s in sizes), "some": sum(s > 0 for s in sizes),
            "per_event": float(np.mean(sizes)) if sizes else 0.0}


def routing_eval(con: sqlite3.Connection, cfg: Config = Config(), *, cutoff: str = CUTOFF) -> dict:
    """Recall of the true thread among the candidates, zero model calls, in two settings."""
    links = _formal_links(con)
    truth = dict(links)                     # one formal thread per event in this data
    if len(truth) != len(links):
        raise ValueError("an event has more than one formal thread; routing_eval assumes one")
    live = [r[0] for r in con.execute("SELECT id FROM events WHERE retired_at IS NULL ORDER BY id")]
    unattached = [e for e in live if e not in truth]
    n_candidate_links = con.execute("SELECT count(*) FROM event_threads WHERE kind = 'candidate'"
                                    " AND invalidated_at IS NULL").fetchone()[0]

    # Leave one out: each event routed with itself removed from its thread.
    loo_pools = _pools(con, live, cfg, True, None)

    # Date split: threads as of the cutoff, later events routed.
    occurred = {r[0]: r[1] for r in con.execute("SELECT id, occurred_at FROM events WHERE retired_at IS NULL")}
    later = [e for e in live if not within(occurred[e], cutoff)]
    split_pools = _pools(con, later, cfg, False, cutoff)
    born = {t for t in set(truth.values())
            if any(tt == t and within(occurred[e], cutoff) for e, tt in truth.items())}
    split_truth = {e: t for e, t in truth.items() if e in split_pools and t in born}
    split_unborn = sum(1 for e, t in truth.items() if e in split_pools and t not in born)
    split_unatt = [e for e in later if e not in truth]

    def setting(pools, tr, unatt):
        sweep = {(f, k): {**_measure(pools, tr, f, k), "unattached": _unattached(pools, unatt, f, k)}
                 for f in sorted(set(FLOORS) | {cfg.floor}) for k in sorted(set(TOP_KS) | {cfg.top_k})}
        return {"at_config": sweep[(cfg.floor, cfg.top_k)], "sweep": sweep}

    return {"config": cfg, "cutoff": cutoff, "links": len(links), "candidate_links": n_candidate_links,
            "live_events": len(live),
            "loo": setting(loo_pools, truth, unattached),
            "split": {**setting(split_pools, split_truth, split_unatt), "later_events": len(later),
                      "true_thread_not_born": split_unborn},
            "titles": {r[0]: r[1] for r in con.execute("SELECT id, title FROM events")},
            "thread_titles": {r[0]: r[1] for r in con.execute("SELECT id, title FROM threads")}}


def recommend(result: dict, target: float = 0.95) -> tuple[float, int]:
    """The setting with the fewest candidates per event whose recall meets the target in
    both settings; failing that, the one with the best worse-of-two recall."""
    keys = result["loo"]["sweep"].keys()

    def stats(k):
        a, b = result["loo"]["sweep"][k], result["split"]["sweep"][k]
        return min(a["recall"] or 0, b["recall"] or 0), a["per_event"] + b["per_event"]

    ok = [k for k in keys if stats(k)[0] >= target]
    if ok:
        return min(ok, key=lambda k: (stats(k)[1], -k[0], k[1]))
    return max(keys, key=lambda k: (stats(k)[0], -stats(k)[1]))


def render(result: dict) -> str:
    cfg = result["config"]
    out = ["Routing evaluation (zero model calls)",
           "NOTE: the thread memberships scored here were drafted by a model and never reviewed by a person.",
           "Thread subjects were also drafted with every event in view, so entity overlap is optimistic.",
           f"config: top_k={cfg.top_k} floor={cfg.floor} recent_n={cfg.recent_n} recency_days={cfg.recency_days}"
           f" weights entity/sim/topic/recency={cfg.w_entity}/{cfg.w_sim}/{cfg.w_topic}/{cfg.w_recency}"
           f" sim {cfg.sim_lo}..{cfg.sim_hi} participant_weight={cfg.participant_weight}",
           f"{result['live_events']} live events, {result['links']} current formal links"
           f" ({result['candidate_links']} candidate links are not scored)", ""]
    titles, tt = result["titles"], result["thread_titles"]

    def pct(x):
        return "  -  " if x is None else f"{x:.3f}"

    def block(name, s, extra=""):
        m = s["at_config"]
        u = m["unattached"]
        rank = f"{m['mean_rank']:.2f}" if m["mean_rank"] is not None else "-"
        rec = pct(m["recall"])
        out.append(f"{name}{extra}")
        out.append(f"  recall {rec} ({m['n'] - len(m['misses'])}/{m['n']})  mean rank {rank}"
                   f"  candidates per linked event {m['per_event']:.2f}")
        out.append(f"  unattached events: {u['n']}; zero candidates {u['zero']}, some {u['some']}"
                   f" (mean {u['per_event']:.2f})")
        for x in m["misses"]:
            out.append(f"  miss #{x['event_id']} {titles.get(x['event_id'], '')[:70]!r}")
            out.append(f"       true T{x['thread_id']} {tt.get(x['thread_id'], '')[:50]!r}: {x['reason']};"
                       f" got {['T%d' % t for t in x['got']]}")
        out.append("")

    block("Leave one out", result["loo"])
    sp = result["split"]
    block("Date split", sp, f" (threads as of {result['cutoff']}; {sp['later_events']} later events,"
                            f" {sp['true_thread_not_born']} whose thread had no event by then are not scored)")

    out.append("Sweep: recall / candidates per linked event / unattached with zero candidates")
    out.append("  floor  k   leave-one-out              date split")
    for (f, k) in sorted(result["loo"]["sweep"]):
        a, b = result["loo"]["sweep"][(f, k)], result["split"]["sweep"][(f, k)]
        out.append(f"  {f:.2f}  {k}   {pct(a['recall'])} / {a['per_event']:.2f} / {a['unattached']['zero']:>3}"
                   f"       {pct(b['recall'])} / {b['per_event']:.2f} / {b['unattached']['zero']:>3}")
    f, k = recommend(result)
    out.append(f"Recommended: floor {f:.2f}, top_k {k} (fewest candidates with recall >= 0.95 in both settings,"
               f" else the best worse-of-two recall)")
    return "\n".join(out)


def main() -> None:                      # python -m worldpulse.structure: evaluate on the real data, read-only
    from .db import WORLD_DB
    con = sqlite3.connect(f"file:{WORLD_DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    print(render(routing_eval(con)))


if __name__ == "__main__":
    main()
