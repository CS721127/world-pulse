"""M3-4 resolve: new evidence against open claims and expectations (plan 8.5 M3-4; contract 8.10).

    pair      code    each recent verified event with the claims and expectations it may bear on:
                      a shared entity, a shared thread, or close in meaning; and a claim's own event
                      when it has gained sources since the claim was written (that is how a
                      first-party confirmation usually arrives: as a new source of the same event)
    resolve   judge   one call per event (prompts/resolve.md): confirmed, denied, met, missed or
                      unrelated for each statement. Its input never holds a probability (invariant 16)
    write     code    every judgment to resolution_checks; a decision to outcomes, naming the event
                      and when its evidence was first fetched; a closed claim reopens first
    timeout   code    open claims past close_after are closed, open expectations past their due
                      date expire; both are marked by_code so they can be left out for comparison

A pair is judged again only when its event gains sources. Not part of `wp daily` until the user's
M2-10 audit has passed; `wp resolve` runs it alone (a dry run unless --write).
"""
from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import numpy as np

from . import cards, embed, llm, structure
from .db import now
from .pipeline import Counts, llm_options
from .store import InvariantError, Store

log = logging.getLogger("worldpulse.resolve")

PROMPT = "resolve"
DECIDES = {"claim": {"confirmed", "denied"}, "expectation": {"met", "missed"}, "prediction": {"true", "false"}}


@dataclass(frozen=True)
class Config:
    lookback_days: float = 3      # events first seen this recently are paired (each pair is judged once)
    sim_floor: float = 0.75       # cosine between an event and a claim's event, with nothing else shared;
                                  # within one big story every event scores 0.6-0.85, so similarity ranks, it does not select
    max_targets: int = 4          # statements per event, best matched first
    max_events: int = 40          # events judged per run, newest first (a timeout closes what waits too long)
    headlines: int = 6
    summary_chars: int = 500
    workers: int = 3
    llm: dict = field(default_factory=dict)


def _ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def _q(ids) -> str:
    return ",".join(str(int(i)) for i in ids) or "NULL"


# --------------------------------------------------------------- targets --
def live_event(con: sqlite3.Connection, event_id: int) -> int:
    """The event a claim's report now lives in: merges fold an event into another (invariant 13)."""
    seen = set()
    while event_id not in seen:
        seen.add(event_id)
        r = con.execute("SELECT merged_into FROM events WHERE id = ?", (event_id,)).fetchone()
        if r is None or r[0] is None:
            return event_id
        event_id = r[0]
    return event_id


def open_targets(con: sqlite3.Connection) -> list[dict]:
    """Claims that are open or closed (a closed claim reopens on evidence), open expectations and open
    directions (M3-7; a market question is resolved by its market)."""
    st = Store(con)
    out = []
    for c in con.execute("SELECT c.*, e.first_seen_at ev_seen FROM claims c"
                         " JOIN events e ON e.id = c.event_id ORDER BY c.id"):
        status = st.target_status("claim", c["id"])
        if status in ("open", "closed"):
            out.append({"kind": "claim", "id": c["id"], "key": f"claim:{c['id']}", "status": status,
                        "statement": c["statement"], "criteria": c["criteria"], "due": c["close_after"],
                        "since": c["ev_seen"], "recorded_at": c["recorded_at"],
                        "event": live_event(con, c["event_id"]), "thread": None})
    for x in con.execute("SELECT * FROM expectations ORDER BY id"):
        if st.target_status("expectation", x["id"]) == "open":
            out.append({"kind": "expectation", "id": x["id"], "key": f"exp:{x['id']}", "status": "open",
                        "statement": x["statement"], "criteria": x["criteria"], "due": x["due"],
                        "since": x["recorded_at"], "recorded_at": x["recorded_at"], "event": None,
                        "thread": x["thread_id"]})
    for x in con.execute("SELECT * FROM predictions WHERE kind = 'direction' ORDER BY id"):
        if st.target_status("prediction", x["id"]) == "open":
            out.append({"kind": "prediction", "id": x["id"], "key": f"dir:{x['id']}", "status": "open",
                        "statement": x["statement"], "criteria": x["criteria"], "due": x["due"],
                        "since": x["recorded_at"], "recorded_at": x["recorded_at"], "event": None,
                        "thread": None, "topic": x["topic_id"]})
    return out


# ------------------------------------------------------------------ pairs --
class _Index:
    """Entities, threads, items and vectors of the events involved."""

    def __init__(self, con, event_ids):
        ids = sorted(set(event_ids))
        self.items: dict[int, list[sqlite3.Row]] = {e: [] for e in ids}
        for r in con.execute(f"SELECT es.event_id, ri.id, ri.fetched_at FROM event_sources es JOIN raw_items ri"
                             f" ON ri.id = es.raw_item_id WHERE es.event_id IN ({_q(ids)}) ORDER BY ri.id"):
            self.items[r["event_id"]].append(r)
        self.ents: dict[int, set[int]] = {e: set() for e in ids}
        for r in con.execute(f"SELECT es.event_id, ie.entity_id FROM event_sources es JOIN item_entities ie"
                             f" ON ie.raw_item_id = es.raw_item_id WHERE es.event_id IN ({_q(ids)})"):
            self.ents[r[0]].add(r[1])
        self.threads: dict[int, set[int]] = {e: set() for e in ids}
        for r in con.execute(f"SELECT event_id, thread_id FROM event_threads WHERE invalidated_at IS NULL"
                             f" AND event_id IN ({_q(ids)})"):
            self.threads[r[0]].add(r[1])
        item_ids = [i["id"] for rows in self.items.values() for i in rows]
        got, mat = embed.load(con, item_ids)
        where = {i: k for k, i in enumerate(got)}
        self.vec: dict[int, np.ndarray | None] = {}
        for e, rows in self.items.items():
            vs = [mat[where[i["id"]]] for i in rows if i["id"] in where]
            v = np.mean(vs, axis=0) if vs else None
            self.vec[e] = None if v is None else v / (np.linalg.norm(v) + 1e-12)

    def through(self, e: int) -> int:
        return max((i["id"] for i in self.items[e]), default=0)

    def sim(self, a: int, b: int) -> float | None:
        va, vb = self.vec.get(a), self.vec.get(b)
        return None if va is None or vb is None else float(va @ vb)


def pairs(con: sqlite3.Connection, cfg: Config = Config(), *, targets=None, event_ids=None) -> dict[int, list[dict]]:
    """{event: [{target, why, only}]}: the statements each event is asked about, best first.
    `only` restricts what is shown of a claim's own event to the sources it gained after the claim."""
    targets = open_targets(con) if targets is None else targets
    if not targets:
        return {}
    sql = ("SELECT id, first_seen_at FROM events WHERE status = 'verified' AND is_backfill = 0 AND retired_at IS NULL"
           " AND first_seen_at >= ?")
    events = {r["id"]: r for r in con.execute(sql, (_ago(cfg.lookback_days),))}
    own = {t["event"] for t in targets if t["kind"] == "claim"}
    if event_ids is not None:
        keep = {int(e) for e in event_ids}
        events = {e: r for e, r in events.items() if e in keep}
    ix = _Index(con, set(events) | own)
    subjects: dict[int, set[int]] = {}
    for r in con.execute("SELECT thread_id, entity_id FROM thread_entities WHERE removed_at IS NULL"
                         " AND role = 'subject'"):
        subjects.setdefault(r[0], set()).add(r[1])
    topic_of = {r[0]: r[1] for r in con.execute("SELECT id, topic_id FROM threads")}
    judged: dict[tuple, int] = {}
    for r in con.execute("SELECT event_id, target_kind, target_id, MAX(through_item) t FROM resolution_checks"
                         " GROUP BY 1, 2, 3"):
        judged[(r[0], r[1], r[2])] = r[3]

    out: dict[int, list[dict]] = {}

    def add(e, t, score, why, only=None):
        if judged.get((e, t["kind"], t["id"]), -1) >= ix.through(e):
            return
        out.setdefault(e, []).append({"target": t, "score": score, "why": why, "only": only})

    for t in targets:
        if t["kind"] == "claim":
            ce = t["event"]
            if ce in ix.items:     # the claim's own event, with the sources it gained since
                new = [i["id"] for i in ix.items[ce] if i["fetched_at"] > t["recorded_at"]]
                if new and (event_ids is None or ce in events):
                    add(ce, t, 10.0, "new sources of the claim's own event", only=set(new))
            for e, r in events.items():
                if e == ce or r["first_seen_at"] < t["since"]:
                    continue
                shared = ix.ents.get(e, set()) & ix.ents.get(ce, set())
                thread = bool(ix.threads.get(e, set()) & ix.threads.get(ce, set()))
                sim = ix.sim(e, ce)
                if shared or thread or (sim is not None and sim >= cfg.sim_floor):
                    why = ", ".join(x for x in (f"{len(shared)} shared entities" if shared else "",
                                                "same thread" if thread else "",
                                                f"similarity {sim:.2f}" if sim is not None else "") if x)
                    add(e, t, len(shared) + 2 * thread + 3 * (sim or 0), why)
        elif t["kind"] == "prediction":     # a direction: events filed in a thread of its topic
            for e, r in events.items():
                if r["first_seen_at"] > t["since"] and t["topic"] in {topic_of.get(x) for x in ix.threads.get(e, ())}:
                    add(e, t, 1, "in the topic")
        else:
            for e, r in events.items():
                if r["first_seen_at"] <= t["since"]:
                    continue
                linked = t["thread"] in ix.threads.get(e, set())
                subject = bool(ix.ents.get(e, set()) & subjects.get(t["thread"], set()))
                if linked or subject:
                    add(e, t, 3 * linked + subject, "in the thread" if linked else "shares the thread's subject")
    for e in out:
        out[e].sort(key=lambda p: (-p["score"], p["target"]["key"]))
        out[e] = out[e][:cfg.max_targets]
    return out


# ------------------------------------------------------------------ input --
def event_text(con, event_id: int, cfg: Config, only: set[int] | None = None) -> str:
    ev = con.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    lines = [f"[#{ev['id']}] {ev['occurred_at'][:10]}, {ev['status']}: {ev['title']}"]
    if only:
        lines.append("(Only the sources this event gained after the statements were written are shown.)")
    elif ev["summary"]:
        lines.append(f"Summary: {ev['summary']}")
    lines += ["source: " + h for h in cards.headlines(
        con, [event_id], limit=cfg.headlines, summary_chars=cfg.summary_chars, site=True,
        only={event_id: only} if only else None)[event_id]]
    return "\n".join(lines)


def statement_text(t: dict) -> str:
    """A statement as the resolver sees it: no probability, rationale or origin count (invariant 16)."""
    return (f"[{t['key']}] {t['statement']}\n    criteria: {t['criteria']}\n    due: {t['due']}"
            f"\n    written: {t['recorded_at'][:10]}")


def resolve_input(con, event_id: int, plist: list[dict], cfg: Config) -> dict:
    only = set().union(*(p["only"] for p in plist if p["only"])) if any(p["only"] for p in plist) else None
    if only is not None and any(p["only"] is None for p in plist):
        only = None          # the event is also new for other statements: show it whole
    return {"event": event_text(con, event_id, cfg, only), "statements": "\n".join(statement_text(p["target"])
                                                                                   for p in plist),
            "_ids": [p["target"]["key"] for p in plist],
            "_kinds": {p["target"]["key"]: p["target"]["kind"] for p in plist}}


def check_resolve(obj, v: dict) -> list[str]:
    if not isinstance(obj, dict) or not isinstance(obj.get("resolutions"), list):
        return ['reply with {"resolutions": [...]}']
    p, seen = [], []
    for r in obj["resolutions"]:
        if not isinstance(r, dict):
            p.append("each resolution is an object")
            continue
        seen.append(r.get("id"))
        kind = v["_kinds"].get(r.get("id"))
        ok = DECIDES.get(kind, set()) | {"unrelated"}
        if kind and r.get("outcome") not in ok:
            p.append(f"{r.get('id')}: outcome must be one of {sorted(ok)}")
        if not isinstance(r.get("reason"), str) or not r["reason"].strip():
            p.append(f"{r.get('id')}: reason must be a non-empty string")
    if sorted(map(str, seen)) != sorted(v["_ids"]):
        p.append(f"give exactly one resolution for each of the ids {v['_ids']}")
    return p


# ----------------------------------------------------------------- stage --
def timeouts(con: sqlite3.Connection, run_id: int | None, *, today: str | None = None, dry_run: bool = False) -> list[tuple]:
    """Close open claims past close_after; expire open expectations past their due date; a direction
    not shown true by its due date is false."""
    today = today or now()[:10]
    st = Store(con)
    done = []
    for t in open_targets(con):
        if t["status"] != "open" or t["due"] >= today:
            continue
        status, reason = {"claim": ("closed", f"no confirmation or denial by {t['due']}"),
                          "expectation": ("expired", f"not met by its due date {t['due']}"),
                          "prediction": ("false", f"not shown true by its due date {t['due']}")}[t["kind"]]
        if not dry_run:
            st.set_outcome(run_id, t["kind"], t["id"], status, reason, by_code=True)
        done.append((t["key"], status))
    return done


def run(con: sqlite3.Connection, run_id: int | None, cfg: Config = Config(), counts=None, *, dry_run: bool = False,
        event_ids=None, echo=print) -> list[dict]:
    """Returns one record per event judged. Counts: events, pairs, capped, confirmed, denied, met, missed,
    unrelated, reopened, conflicts (a second decision on a target already decided this run), pending,
    closed, expired, plus llm_* from the meter."""
    if not dry_run and run_id is None:
        raise ValueError("the resolve stage needs a run unless dry_run")
    c = counts if isinstance(counts, Counts) else Counts()
    meter = c.metered()
    store = Store(con)
    plan = pairs(con, cfg, event_ids=event_ids)
    first_seen = {r[0]: r[1] for r in con.execute(f"SELECT id, first_seen_at FROM events WHERE id IN ({_q(plan)})")}
    order = sorted(plan, key=lambda e: (first_seen[e], e), reverse=True)
    chosen = order[:cfg.max_events]
    c["events"] += len(chosen)
    c["capped"] += len(order) - len(chosen)
    c["pairs"] += sum(len(plan[e]) for e in chosen)
    batch = [{**resolve_input(con, e, plan[e], cfg), "_event": e} for e in chosen]
    results = []
    if batch:
        mark = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
        llm_con, scratch = (structure._scratch_copy(con) if dry_run else (con, None))
        try:
            results = llm.complete_many(llm_con, None if dry_run else run_id, PROMPT, batch, check_resolve,
                                        workers=cfg.workers, meter=meter, **llm_options(cfg, PROMPT))
        finally:
            if scratch:
                structure._keep_calls(llm_con, con, mark)
                llm_con.close()
                os.unlink(scratch)
    out, decided = [], set()
    ix = _Index(con, chosen) if chosen else None
    for b, res in zip(batch, results):
        e = b["_event"]
        rec = {"event": e, "pairs": [{"target": p["target"]["key"], "why": p["why"]} for p in plan[e]],
               "resolutions": res}
        out.append(rec)
        if res is None:
            c["pending"] += 1
            continue
        targets = {p["target"]["key"]: p for p in plan[e]}
        for r in res["resolutions"]:
            p = targets[r["id"]]
            t, outcome = p["target"], r["outcome"]
            c[outcome] += 1
            if dry_run:
                echo(f"#{e} vs {t['key']} ({p['why']}): {outcome}: {r['reason']}"
                     + ("" if outcome == "unrelated" else f"\n    {t['statement']}"))
                continue
            shown = p["only"] or {i["id"] for i in ix.items[e]}
            evidence_at = min(i["fetched_at"] for i in ix.items[e] if i["id"] in shown)
            try:
                with store.tx():
                    store.add_resolution_check(run_id, e, t["kind"], t["id"], ix.through(e), outcome, r["reason"])
                    if outcome == "unrelated":
                        continue
                    if (t["kind"], t["id"]) in decided:
                        c["conflicts"] += 1
                        continue
                    if store.target_status(t["kind"], t["id"]) == "closed":
                        store.set_outcome(run_id, "claim", t["id"], "open", f"evidence arrived after closing: [#{e}]")
                        c["reopened"] += 1
                    store.set_outcome(run_id, t["kind"], t["id"], outcome, r["reason"], event_id=e,
                                      evidence_at=evidence_at)
                    decided.add((t["kind"], t["id"]))
            except InvariantError as err:
                c["write_failed"] += 1
                log.warning("resolve: event %d vs %s not written (%s)", e, t["key"], err)
    for key, status in timeouts(con, run_id, dry_run=dry_run):
        c[status] += 1
        if dry_run:
            echo(f"{key}: {status} (timeout)")
    if isinstance(counts, dict):
        counts.update(c.out())
    return out


def run_resolve(con: sqlite3.Connection, run_id: int, cfg: Config = Config()) -> dict:
    store = Store(con)
    c = Counts()
    store.stage_start(run_id, "resolve")
    run(con, run_id, cfg, c)
    store.stage_end(run_id, "resolve", c.out())
    return c.out()
