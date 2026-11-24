"""M2-5 discover: find new threads among events no thread holds (plan 7.5, M2-5; contract 7.8).

    pool       code    live events of the last `window_days` with no live formal thread
    cluster    code    link two pool events when they share a specific entity and read alike, or read very
                       alike in one topic; connected groups of at least two
    ask        judge   one call per group (prompts/discover.md): is this a new continuing story?
    gate       synth   a different model sees only the proposed members and their sources, not the
                       proposer's title or reasons (prompts/gate.md): one story? still open? a
                       duplicate? All three must hold
    check      synth   the verifier on each state point; fewer than two supported points, no thread
    write      code    one transaction per new thread: the thread, its subject and participants, its
                       links, its scope note and its first state, all through store.py

Resumable without a table of its own: a group whose events have not changed renders the same
prompt, so a rerun takes its answer from the llm_calls cache; a group that gained an event is
asked again. An event that joins a new thread leaves the pool.
At most `max_new` threads are created per run, largest groups first; the rest wait.
A thread made here is held to the same rules as any other: a formal link shares the thread's
topic and names its subject (members in another topic are linked as candidates), every state
point cites a member event (invariant 5).
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import timedelta

from . import cards, llm, structure, verify
from .pipeline import Counts, llm_options
from .store import ENTITY_KINDS, FORMAL_RELATIONS, InvariantError, Store

log = logging.getLogger("worldpulse.discover")

PROMPT = "discover"
GATE = "gate"
CITE = re.compile(r"\[#(\d+)\]")


@dataclass(frozen=True)
class Config:
    window_days: int = 30           # pool: events that occurred within this many days of the newest event
    sim_entity: float = 0.62        # two events sharing a specific entity are linked at this cosine or above
    sim_broad: float = 0.72         # ... sharing only a broad entity (named by many pool events)
    sim_alone: float = 0.82         # ... in one topic, sharing no entity
    specific_df: int = 8            # an entity is specific when at most this many pool events name it
    max_group: int = 8              # events sent per call
    tighten: float = 0.04           # a group larger than max_group is re-split with every threshold raised
    tighten_steps: int = 3          # by this much, up to this many times; then cut to its best-connected events
    max_calls: int = 12             # groups asked per run that have no answer yet, largest first
    headlines: int = 2              # dated source lines per event
    summary_chars: int = 300
    max_new: int = 5                # threads created per run
    workers: int = 3
    hide_threads_to: int = 0        # evaluation only: threads up to this id are not listed to the models
    llm: dict = field(default_factory=dict)


# ------------------------------------------------------------------ pool --
def pool(con: sqlite3.Connection, cfg: Config = Config(), *, as_of: str | None = None) -> list[int]:
    """Live events with no live formal link, within window_days of the newest event (or of `as_of`)."""
    rows = con.execute(
        "SELECT e.id, e.occurred_at FROM events e WHERE e.retired_at IS NULL AND NOT EXISTS"
        " (SELECT 1 FROM event_threads l JOIN threads th ON th.id = l.thread_id WHERE l.event_id = e.id"
        "  AND l.kind = 'formal' AND l.invalidated_at IS NULL AND th.merged_into IS NULL"
        "  AND th.status != 'rejected')").fetchall()
    rows = [r for r in rows if cards.within(r["occurred_at"], as_of)]
    if not rows:
        return []
    newest = structure._day(as_of) if as_of else max(structure._day(r["occurred_at"]) for r in rows)
    start = newest - timedelta(days=cfg.window_days)
    return sorted(r["id"] for r in rows if (structure._day(r["occurred_at"]) or newest) >= start)


# --------------------------------------------------------------- cluster --
def groups(con: sqlite3.Connection, event_ids, cfg: Config = Config()) -> list[list[int]]:
    """Groups of at least two pool events, largest first. Two events are linked when they share
    a specific entity and read alike (sim_entity), share a broad one and read more alike
    (sim_broad), or sit in one topic and read very alike (sim_alone). Groups are connected
    components; one larger than max_group is split again with every threshold raised by
    `tighten`, up to `tighten_steps` times, then cut to its best-connected events (the rest
    wait for a later run). Deterministic."""
    ids = sorted(int(e) for e in event_ids)
    if len(ids) < 2:
        return []
    w = structure._World(con, None)
    w.load_vectors(ids)
    df = Counter(en for e in ids for en in w.ents.get(e, ()))
    ents = {e: w.ents.get(e, set()) for e in ids}
    topic = {e: w.events[e]["topic_id"] for e in ids}
    vec = {e: w.vec(e) for e in ids}
    sim = {}
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            if vec[a] is not None and vec[b] is not None:
                sim[(a, b)] = float(vec[a] @ vec[b])

    def need(a, b) -> float | None:
        """The cosine at which a and b are linked (before tightening), or None if never."""
        shared = ents[a] & ents[b]
        if any(df[en] <= cfg.specific_df for en in shared):
            return cfg.sim_entity
        if shared:
            return cfg.sim_broad
        return cfg.sim_alone if topic[a] == topic[b] else None

    def components(members, shift):
        edges = defaultdict(set)
        ms = sorted(members)
        for i, a in enumerate(ms):
            for b in ms[i + 1:]:
                th, s_ = need(a, b), sim.get((a, b))
                if th is not None and s_ is not None and s_ >= th + shift:
                    edges[a].add(b)
                    edges[b].add(a)
        seen, comps = set(), []
        for e in ms:
            if e in seen or not edges.get(e):
                continue
            comp, stack = set(), [e]
            while stack:
                x = stack.pop()
                if x not in comp:
                    comp.add(x)
                    stack.extend(edges[x] - comp)
            seen |= comp
            comps.append((comp, edges))
        return comps

    out = []
    todo = [(c, e, 0) for c, e in components(ids, 0.0)]
    while todo:
        comp, edges, step = todo.pop()
        if len(comp) <= cfg.max_group:
            out.append(sorted(comp))
        elif step < cfg.tighten_steps:
            todo.extend((c, e, step + 1) for c, e in components(comp, cfg.tighten * (step + 1)))
        else:
            out.append(sorted(sorted(comp, key=lambda x: (-len(edges[x] & comp), x))[:cfg.max_group]))
    out.sort(key=lambda g: (-len(g), g[0]))
    return out


# ----------------------------------------------------------------- check --
def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def check_discover(obj, v: dict) -> list[str]:
    """The `check` given to llm.complete_many: every rule of the contract that code can test."""
    if not isinstance(obj, dict) or "thread" not in obj:
        return ['the reply must be {"thread": {...}} or {"thread": null, "reason": "..."}']
    t = obj["thread"]
    if t is None:
        return []
    if not isinstance(t, dict):
        return ['"thread" must be an object or null']
    p = []
    for k in ("title", "subject", "scope"):
        if not isinstance(t.get(k), str) or not t[k].strip():
            p.append(f'"{k}" must be a non-empty string')
    if t.get("subject_kind") not in ENTITY_KINDS:
        p.append(f'"subject_kind" must be one of {sorted(ENTITY_KINDS)}')
    if t.get("relation") not in FORMAL_RELATIONS:
        p.append(f'"relation" must be one of {sorted(FORMAL_RELATIONS)}')
    given = set(v["_events"])
    members = [structure._as_id(x) for x in t.get("events") or []]
    if any(m not in given for m in members):
        p.append(f"events {sorted(set(m for m in members if m not in given), key=str)} were not in the group")
    if len(set(members)) < 2:
        p.append("a thread needs at least two member events from the group")
    if _norm(t.get("title", "")) in v["_titles"]:
        p.append("the title duplicates an existing thread")
    sp = t.get("state_points")
    if not isinstance(sp, list) or not 2 <= len(sp) <= 5 or not all(isinstance(x, str) and x.strip() for x in sp):
        p.append('"state_points" must be two to five non-empty strings')
    else:
        mem = set(members)
        for i, point in enumerate(sp, 1):
            cited = {int(x) for x in CITE.findall(point)}
            if not cited:
                p.append(f"state point {i} cites no event")
            elif not cited <= mem:
                p.append(f"state point {i} cites {sorted(cited - mem)}, which are not member events")
    for k, lo, hi in (("drivers", 1, 3), ("expected_next", 1, 3)):
        x = t.get(k)
        if not isinstance(x, list) or not lo <= len(x) <= hi or not all(isinstance(s, str) and s.strip() for s in x):
            p.append(f'"{k}" must be {lo} to {hi} non-empty strings')
    if isinstance(t.get("scope"), str) and CITE.search(t["scope"]):
        p.append('"scope" must not cite event ids')
    return p


def check_gate(o, v: dict) -> list[str]:
    if not isinstance(o, dict) or not all(isinstance(o.get(k), bool) for k in ("one_story", "open")):
        return ['"one_story" and "open" must be true or false']
    if o.get("duplicate_of") is not None and structure._as_id(o["duplicate_of"]) not in v["_threads"]:
        return [f"duplicate_of {o['duplicate_of']!r} is not a thread listed above"]
    if not isinstance(o.get("outside") or [], list):
        return ['"outside" must be a list of event ids']
    return []


def event_block(con, ids, cfg: Config) -> str:
    L = cards.event_lines(con, ids)
    H = cards.headlines(con, ids, limit=cfg.headlines, summary_chars=cfg.summary_chars)
    return "\n".join(L[e] + "".join("\n    source: " + h for h in H[e]) for e in ids)


def _listing(con, ids, cfg: Config) -> tuple[str, set[int]]:
    """Threads the judge compares with: those in the members' topics or sharing one of their
    entities, with scope notes; rejected ones marked."""
    q = ",".join("?" * len(ids))
    rows = con.execute(
        "SELECT th.id, th.title, th.status, s.note FROM threads th LEFT JOIN thread_scopes s ON s.thread_id = th.id AND"
        f" s.superseded_at IS NULL WHERE th.merged_into IS NULL AND th.id > {int(cfg.hide_threads_to)} AND (th.topic_id IN (SELECT topic_id FROM events WHERE id IN"
        f" ({q})) OR th.id IN (SELECT te.thread_id FROM thread_entities te JOIN event_entities ee ON ee.entity_id ="
        f" te.entity_id WHERE te.removed_at IS NULL AND ee.event_id IN ({q}))) ORDER BY th.id", (*ids, *ids)).fetchall()
    return "\n".join(f"  T{r['id']}{' REJECTED' if r['status'] == 'rejected' else ''} {r['title']}"
                     + (f": {' '.join(r['note'].split())[:200]}" if r["note"] else "") for r in rows) or "  (none)", \
        {r["id"] for r in rows}


def judged(con, llm_con, run_id, props: list[tuple[dict, list[int]]], cfg: Config, meter) -> list[dict | None]:
    """The judge's answer for each (thread, members), None without one. Independent of the proposer:
    another model, which sees neither title nor reasons."""
    model = (cfg.llm.get(GATE) or {}).get("model") or llm.model_for(llm.load_prompt(GATE).tier)
    writer = (cfg.llm.get(PROMPT) or {}).get("model") or llm.model_for(llm.load_prompt(PROMPT).tier)
    if model == writer:
        raise ValueError(f"the judge must not be the model that proposed the threads ({writer})")
    batch = []
    for _, members in props:
        text, ids = _listing(con, members, cfg)
        batch.append({"existing": text, "events": event_block(con, members, cfg), "_threads": ids})
    return llm.complete_many(llm_con, run_id, GATE, batch, check_gate, workers=cfg.workers, meter=meter,
                             **llm_options(cfg, GATE)) if batch else []


# ----------------------------------------------------------------- write --
def _entity_for(store: Store, run_id: int, name: str, kind: str) -> int:
    """An existing entity whose name or alias equals `name` (ignoring case), else a new one."""
    key = _norm(name)
    for r in store.con.execute("SELECT id, name, aliases FROM entities"):
        if _norm(r["name"]) == key or key in {_norm(a) for a in json.loads(r["aliases"])}:
            return r["id"]
    return store.add_entity(name.strip(), kind, [name.strip()], origin="discover", run_id=run_id)


def write_thread(store: Store, run_id: int, t: dict, members: list[int]) -> int:
    """Create one thread with everything it needs, in one transaction. Returns its id."""
    con = store.con
    ev = {r["id"]: r for r in con.execute(
        f"SELECT id, topic_id, occurred_at FROM events WHERE id IN ({structure._in(members)})", members)}
    tc = Counter(ev[m]["topic_id"] for m in members)
    first = min(members, key=lambda m: (ev[m]["occurred_at"] or "", m))
    top = max(tc.values())
    home = ev[first]["topic_id"] if tc[ev[first]["topic_id"]] == top else min(k for k, n in tc.items() if n == top)
    ents = defaultdict(set)
    for r in con.execute(f"SELECT event_id, entity_id FROM event_entities WHERE event_id IN ({structure._in(members)})",
                         members):
        ents[r[0]].add(r[1])
    with store.tx():
        subject = _entity_for(store, run_id, t["subject"], t["subject_kind"])
        tid = store.add_thread(run_id, home, t["title"].strip(), at=ev[first]["occurred_at"])
        recur = Counter(en for m in members for en in ents[m])
        participants = sorted(en for en, n in recur.items() if n >= 2 and en != subject)
        store.set_thread_entities(run_id, tid, [subject], participants, reason="discovered")
        for m in sorted(members, key=lambda m: (ev[m]["occurred_at"] or "", m)):
            if ev[m]["topic_id"] == home:
                store.link_event_thread(run_id, m, tid, kind="formal", relation=t["relation"],
                                        subject_entity_id=subject, rationale="discovered with the thread")
            else:
                store.link_event_thread(run_id, m, tid, kind="candidate", relation=t["relation"],
                                        rationale="discovered with the thread; filed in another topic")
        store.set_thread_scope(run_id, tid, t["scope"].strip(), relation=t["relation"])
        store.set_thread_state(run_id, tid, [s.strip() for s in t["state_points"]],
                               [s.strip() for s in t["drivers"]], [s.strip() for s in t["expected_next"]],
                               rationale="first state, written when the thread was discovered")
    return tid


# ------------------------------------------------------------------ stage --
def discover(con: sqlite3.Connection, run_id: int | None, cfg: Config = Config(), counts=None, *,
             as_of: str | None = None, dry_run: bool = False, echo=print) -> list[dict]:
    """The discover stage. Returns one record per group asked: {events, thread (reply) or None,
    reason, thread_id (when written)}. Counts: pool, groups, asked, new_threads, declined,
    pending, write_failed, capped, plus llm_* from the meter."""
    if not dry_run and run_id is None:
        raise ValueError("discover needs a run unless dry_run")
    c = counts if isinstance(counts, Counts) else Counts()
    meter = c.metered()
    ids = pool(con, cfg, as_of=as_of)
    c["pool"] += len(ids)
    gs = groups(con, ids, cfg)
    c["groups"] += len(gs)
    if not gs:
        if isinstance(counts, dict):
            counts.update(c.out())
        return []
    topics = {r["id"]: r["topic_id"] for r in con.execute(
        f"SELECT id, topic_id FROM events WHERE id IN ({structure._in(ids)})", ids)}
    names = {r["id"]: r["name"] for r in con.execute("SELECT id, name FROM topics")}
    live = con.execute("SELECT id, topic_id, title, status FROM threads WHERE merged_into IS NULL AND id > ? ORDER BY id",
                       (cfg.hide_threads_to,)).fetchall()
    titles = {_norm(r["title"]) for r in live}
    batch = []
    for g in gs:
        tps = sorted({topics[e] for e in g})
        existing = [f"  T{r['id']}{' REJECTED' if r['status'] == 'rejected' else ''} · {names[r['topic_id']]} · {r['title']}"
                    for r in live if r["topic_id"] in tps]
        batch.append({"existing": "\n".join(existing) or "  (none)", "events": event_block(con, g, cfg),
                      "_events": {e: True for e in g}, "_titles": titles})
    # A group whose events and neighbours have not changed has its answer in the cache: it costs nothing
    # and must not use up the limit, or the largest groups would keep the others from ever being asked.
    known = llm.complete_many(con, None, PROMPT, batch, check_discover, cache_only=True, **{
        k: v for k, v in llm_options(cfg, PROMPT).items() if k not in ("no_cache", "cache_only")})
    new = [i for i, r in enumerate(known) if r is None]
    use = sorted([i for i, r in enumerate(known) if r is not None] + new[:cfg.max_calls])
    c["capped"] += len(new) - len(new[:cfg.max_calls])
    asked, batch = [gs[i] for i in use], [batch[i] for i in use]
    c["asked"] += len(new[:cfg.max_calls])
    mark = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
    llm_con, scratch = (structure._scratch_copy(con) if dry_run else (con, None))
    rid = None if dry_run else run_id
    out = []
    try:
        results = llm.complete_many(llm_con, rid, PROMPT, batch, check_discover, workers=cfg.workers, meter=meter,
                                    **llm_options(cfg, PROMPT))
        props = []
        for g, res in zip(asked, results):
            rec = {"events": g, "thread": None, "reason": None, "thread_id": None, "gate": None, "members": None}
            out.append(rec)
            if res is None:
                c["pending"] += 1
                rec["reason"] = "no valid reply"
            elif res.get("thread") is None:
                c["declined"] += 1
                rec["reason"] = res.get("reason")
            else:
                rec["thread"] = res["thread"]
                rec["members"] = sorted({structure._as_id(x) for x in res["thread"]["events"]})
                props.append(rec)
        c["proposed"] += len(props)
        for rec, ans in zip(props, judged(con, llm_con, rid, [(r["thread"], r["members"]) for r in props], cfg, meter)):
            rec["gate"] = ans
        for rec in props:
            _settle(con, llm_con, rid, rec, cfg, c, meter)
    finally:
        if scratch:
            structure._keep_calls(llm_con, con, mark)
            llm_con.close()
            os.unlink(scratch)
    store = Store(con)
    taken: set[int] = set()
    fresh: set[int] = set()                       # entities of the threads made in this run
    ents = defaultdict(set)
    for r in con.execute("SELECT event_id, entity_id FROM event_entities"):
        ents[r[0]].add(r[1])
    gate_model = (cfg.llm.get(GATE) or {}).get("model") or llm.model_for(llm.load_prompt(GATE).tier)
    for rec in out:
        t = rec["thread"]
        if t is None or rec["gate"] is None:
            continue
        outcome, tid, members = rec.get("outcome"), None, [m for m in rec["members"] if m not in taken]
        if outcome == "pass" and (len(members) < 2 or _norm(t["title"]) in titles):
            outcome, rec["reason"] = "refused", "members or title already taken by another new thread in this run"
        mine = set().union(*(ents[m] for m in members)) if members else set()
        if outcome == "pass" and mine & fresh:
            # It may be part of a thread made a moment ago, which the judge could not see. Next run it can.
            c["waits"] += 1
            rec["reason"] = "shares an entity with a thread made in this run; judged again next run"
            continue
        if outcome == "pass" and c["new_threads"] >= cfg.max_new:
            c["over_limit"] += 1
            rec["reason"] = f"over the limit of {cfg.max_new} new threads per run; waits"
            continue
        if outcome != "pass":
            c[outcome] += 1
        if dry_run:
            echo(f"would create thread {t['title']!r} (subject {t['subject']}, {t['relation']}) with events {members}"
                 if outcome == "pass" else f"{outcome}: {t['title']!r} {rec['members']}: {rec['reason']}")
            if outcome == "pass":
                taken |= set(members)
                fresh |= mine
                titles.add(_norm(t["title"]))
                c["new_threads"] += 1
            continue
        try:
            with store.tx():
                if outcome == "pass":
                    tid = rec["thread_id"] = write_thread(store, run_id, t, members)
                    for m in rec.get("checks", []):
                        store.add_point_check(run_id, tid, m["text"], 1, m["verdict"],
                                              "written" if m["verdict"] == "supported" else "left out", verify.model(), m["problem"])
                store.add_discovery_judgment(run_id, rec["members"], t["title"], "created" if tid else outcome,
                                             {"gate": rec["gate"], "checks": rec.get("checks", [])}, gate_model, thread_id=tid)
        except InvariantError as err:
            c["write_failed"] += 1
            rec["thread_id"], rec["reason"] = None, f"not written: {err}"
            log.warning("discover: thread %r not written (%s)", t["title"], err)
            continue
        if tid:
            taken |= set(members)
            fresh |= mine
            titles.add(_norm(t["title"]))
            c["new_threads"] += 1
            log.info("discover: created thread %d %r with events %s", tid, t["title"], members)
    if isinstance(counts, dict):
        counts.update(c.out())
    return out


def _settle(con, llm_con, run_id, rec: dict, cfg: Config, c, meter) -> None:
    """The judge's answer and the checker's verdicts applied to one proposal: rec["outcome"] is pass,
    refused or unsupported. Without an answer from either it is left pending."""
    a, t = rec["gate"], rec["thread"]
    if a is None:
        c["pending"] += 1
        rec["reason"] = "the judge gave no answer; waits"
        return
    outside = {structure._as_id(x) for x in a.get("outside") or []}
    members = [m for m in rec["members"] if m not in outside]
    if not (a["one_story"] and a["open"]) or a.get("duplicate_of") is not None or len(members) < 2:
        why = "not one story" if not a["one_story"] else "not open" if not a["open"] else \
            f"part of T{a['duplicate_of']}" if a.get("duplicate_of") is not None else "fewer than two members belong"
        rec.update(outcome="refused", reason=f"{why}: {a.get('reason')}")
        return
    rec["members"] = members
    pts = [p.strip() for p in t["state_points"] if {int(x) for x in CITE.findall(p)} <= set(members)]
    res = verify.verify(llm_con, run_id, [(p, verify.source_block(con, p)) for p in pts],
                        writer=(cfg.llm.get(PROMPT) or {}).get("model") or llm.model_for(llm.load_prompt(PROMPT).tier), meter=meter)
    if any(r is None for r in res):
        rec.update(gate=None, reason="the checker gave no answer; waits")
        c["pending"] += 1
        return
    rec["checks"] = [{"text": p, **r} for p, r in zip(pts, res)]
    good = [p for p, r in zip(pts, res) if r["verdict"] == "supported"]
    if len(good) < 2:
        rec.update(outcome="unsupported", reason="fewer than two state points hold: " + "; ".join(
            m["problem"] for m in rec["checks"] if m["problem"])[:300])
        return
    rec["thread"] = {**t, "state_points": good}
    rec["outcome"] = "pass"


def run_discover(con: sqlite3.Connection, run_id: int, cfg: Config = Config()) -> dict:
    """discover() as a recorded stage of a run."""
    store = Store(con)
    c = Counts()
    store.stage_start(run_id, "discover")
    discover(con, run_id, cfg, c)
    store.stage_end(run_id, "discover", c.out())
    return c.out()
