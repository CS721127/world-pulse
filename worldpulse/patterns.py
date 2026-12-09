"""M3-9 patterns, weekly (plan 8.5 M3-9): the synthesis tier reads the cases settled since the last run
and the patterns on the list, records which cases support or contradict which pattern, proposes new
patterns (each supported by at least two of the cases shown), and retires ones its cases now contradict.
Code checks every cited case is one shown and exists, then retires any pattern whose record is poor
(at least four cases, more against than for), whatever the model said.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field

from . import cards, llm
from .db import now
from .pipeline import Counts, llm_options
from .record import active_patterns, place
from .store import ENTITY_KINDS, InvariantError, Store
from .surprise import _done, _scratch

log = logging.getLogger("worldpulse.patterns")

PROMPT = "patterns"
SCOPE_KEYS = ("topic", "domain", "entity_kind")


@dataclass(frozen=True)
class Config:
    max_cases: int = 30
    max_cards: int = 8
    card_recent: int = 3
    min_supports: int = 2         # a new pattern cites at least this many supporting cases shown
    poor_after: int = 4           # retire by code: at least this many cases, more contradict than support
    llm: dict = field(default_factory=dict)


def last_run_at(con: sqlite3.Connection) -> str:
    r = con.execute("SELECT MAX(started_at) FROM run_stages WHERE stage = 'patterns' AND ended_at IS NOT NULL"
                    " AND error IS NULL").fetchone()
    return r[0] or ""


def cases(con: sqlite3.Connection, since: str = "", cfg: Config = Config()) -> list[dict]:
    """Scored commitments of the memory arm settled after `since`, newest first: what was said, what happened,
    the thread and the deciding event (for a claim without one, its own event)."""
    out = []
    for r in con.execute("SELECT s.*, o.event_id deciding FROM scored_forecasts s JOIN outcomes o ON o.id ="
                         " (SELECT MAX(id) FROM outcomes x WHERE x.target_kind = s.target_kind AND x.target_id ="
                         " s.target_id) WHERE s.arm = 'memory' AND s.is_commitment = 1 AND s.scored = 1"
                         " AND s.outcome IS NOT NULL AND s.resolved_at > ? ORDER BY s.resolved_at DESC, s.id DESC",
                         (since,)):
        kind, tid = r["target_kind"], r["target_id"]
        table = {"claim": "claims", "expectation": "expectations", "prediction": "predictions"}[kind]
        row = con.execute(f"SELECT * FROM {table} WHERE id = ?", (tid,)).fetchone()
        thread, topic = place(con, kind, tid)
        event = r["deciding"] or (row["event_id"] if kind == "claim" else None)
        title = con.execute("SELECT title FROM events WHERE id = ?", (event,)).fetchone()[0] if event else None
        out.append({"key": f"{kind}:{tid}", "statement": row["statement"], "p": r["probability"],
                    "status": r["outcome_status"], "o": r["outcome"], "thread": thread, "topic": topic,
                    "event": event, "event_title": title, "by_code": r["by_code"]})
        if len(out) >= cfg.max_cases:
            break
    return out


def case_line(c: dict) -> str:
    what = f"{c['status']}" + (" (no deciding event: settled by timeout or by its market)" if c["by_code"] else "")
    return (f"- {c['statement']}\n    said {c['p']:.2f}; outcome: {what}"
            + (f"; thread T{c['thread']}" if c["thread"] else "")
            + (f"; deciding event [#{c['event']}] {c['event_title']}" if c["event"] else ""))


def patterns_input(con, cs: list[dict], cfg: Config) -> dict:
    pats = active_patterns(con)
    threads = []
    for c in cs:
        if c["thread"] and c["thread"] not in threads:
            threads.append(c["thread"])
    allowed = {(c["thread"], c["event"]) for c in cs}
    return {"today": now()[:10], "cases": "\n".join(case_line(c) for c in cs),
            "patterns": "\n".join(f"[P{p['id']}] {p['statement']} · scope {json.dumps(p['scope'])} · supported by"
                                  f" {p['supports']}, contradicted by {p['contradicts']}" for p in pats) or "(none yet)",
            "cards": "\n\n".join(cards.thread_card(con, t, recent=cfg.card_recent) for t in threads[:cfg.max_cards]),
            "_allowed": allowed, "_threads": {c["thread"] for c in cs if c["thread"]},
            "_events": {c["event"] for c in cs if c["event"]}, "_patterns": [p["id"] for p in pats],
            "_topics": {r[0] for r in con.execute("SELECT name FROM topics")},
            "_domains": {r[0] for r in con.execute("SELECT name FROM domains")}, "_min": cfg.min_supports}


def _case_ok(x, v) -> str | None:
    if not isinstance(x, dict):
        return "a case is {\"thread\": id, \"event\": id}"
    t, e = x.get("thread"), x.get("event")
    if t is None and e is None:
        return "a case names its thread or its event"
    if (t is not None and t not in v["_threads"]) or (e is not None and e not in v["_events"]):
        return f"thread {t} / event {e} is not one of the cases shown"
    if not any((t is None or t == ct) and (e is None or e == ce) for ct, ce in v["_allowed"]):
        return f"thread {t} and event {e} are not the same case"
    return None


def check_patterns(obj, v: dict) -> list[str]:
    if not isinstance(obj, dict) or not all(isinstance(obj.get(k, []), list) for k in ("new", "evidence", "retire")):
        return ['reply with {"new": [...], "evidence": [...], "retire": [...]}']
    p = []
    for i, n in enumerate(obj.get("new", [])):
        if not isinstance(n, dict) or not isinstance(n.get("statement"), str) or not n["statement"].strip():
            p.append(f"new[{i}]: a statement")
            continue
        sc = n.get("scope")
        if not isinstance(sc, dict) or any(k not in SCOPE_KEYS for k in sc):
            p.append(f"new[{i}]: scope is an object with any of {list(SCOPE_KEYS)}")
        else:
            for k, ok in (("topic", v["_topics"]), ("domain", v["_domains"]), ("entity_kind", ENTITY_KINDS)):
                if k in sc and sc[k] not in ok:
                    p.append(f"new[{i}]: {k} {sc[k]!r} is not one of {sorted(ok)}")
        sup = n.get("supports") or []
        bad = [m for m in (_case_ok(x, v) for x in sup + (n.get("contradicts") or [])) if m]
        p += [f"new[{i}]: {m}" for m in bad]
        if len({(x.get("thread"), x.get("event")) for x in sup if isinstance(x, dict)}) < v["_min"]:
            p.append(f"new[{i}]: cite at least {v['_min']} supporting cases shown")
    for i, e in enumerate(obj.get("evidence", [])):
        if not isinstance(e, dict) or e.get("pattern") not in v["_patterns"]:
            p.append(f"evidence[{i}]: name a pattern on the list ({v['_patterns']})")
        elif e.get("verdict") not in ("supports", "contradicts"):
            p.append(f"evidence[{i}]: verdict is supports or contradicts")
        else:
            m = _case_ok(e, v)
            if m:
                p.append(f"evidence[{i}]: {m}")
    for i, r in enumerate(obj.get("retire", [])):
        if not isinstance(r, dict) or r.get("pattern") not in v["_patterns"] or not str(r.get("reason") or "").strip():
            p.append(f"retire[{i}]: a pattern on the list and a reason")
    return p


def _cases_of(xs, verdict):
    return [{"thread_id": x.get("thread"), "event_id": x.get("event"), "verdict": verdict, "note": x.get("note")}
            for x in xs]


def run(con: sqlite3.Connection, run_id: int | None, cfg: Config = Config(), counts=None, *, dry_run: bool = False,
        since: str | None = None, echo=print) -> dict | None:
    """Counts: cases, new, evidence, retired, retired_by_code, pending, write_failed, plus llm_*."""
    if not dry_run and run_id is None:
        raise ValueError("the patterns stage needs a run unless dry_run")
    c = counts if isinstance(counts, Counts) else Counts()
    meter = c.metered()
    store = Store(con)
    cs = cases(con, last_run_at(con) if since is None else since, cfg)
    c["cases"] += len(cs)
    reply = None
    if cs:
        v = patterns_input(con, cs, cfg)
        mark = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
        llm_con, scratch = _scratch(con, dry_run)
        try:
            reply = llm.complete_many(llm_con, None if dry_run else run_id, PROMPT, [v], check_patterns, workers=1,
                                      meter=meter, **llm_options(cfg, PROMPT))[0]
        finally:
            _done(con, llm_con, scratch, mark)
        if reply is None:
            c["pending"] += 1
        else:
            for n in reply.get("new", []):
                echo(f"new: {n['statement']} · scope {n['scope']} · supports {n['supports']}"
                     f" · contradicts {n.get('contradicts') or []}")
            for e in reply.get("evidence", []):
                echo(f"P{e['pattern']} {e['verdict']}: T{e.get('thread')} #{e.get('event')} {e.get('note') or ''}")
            for r in reply.get("retire", []):
                echo(f"retire P{r['pattern']}: {r['reason']}")
            if not dry_run:
                try:
                    with store.tx():
                        for n in reply.get("new", []):
                            store.add_pattern(run_id, n["statement"], n["scope"],
                                              _cases_of(n["supports"], "supports")
                                              + _cases_of(n.get("contradicts") or [], "contradicts"))
                        for e in reply.get("evidence", []):
                            store.add_pattern_evidence(run_id, e["pattern"], _cases_of([e], e["verdict"]))
                        for r in reply.get("retire", []):
                            store.revise_pattern(run_id, r["pattern"], status="retired", reason=r["reason"])
                except InvariantError as err:
                    c["write_failed"] += 1
                    log.warning("patterns: not written (%s)", err)
                    reply = None
            if reply is not None:
                c["new"] += len(reply.get("new", []))
                c["evidence"] += len(reply.get("evidence", []))
                c["retired"] += len(reply.get("retire", []))
    for p in active_patterns(con):
        if p["supports"] + p["contradicts"] >= cfg.poor_after and p["contradicts"] > p["supports"]:
            c["retired_by_code"] += 1
            echo(f"retire P{p['id']} by code: {p['contradicts']} of {p['supports'] + p['contradicts']} cases contradict it")
            if not dry_run:
                store.revise_pattern(run_id, p["id"], status="retired",
                                     reason=f"record poor: {p['contradicts']} of {p['supports'] + p['contradicts']}"
                                            " cases contradict it")
    if isinstance(counts, dict):
        counts.update(c.out())
    return reply


def run_patterns(con: sqlite3.Connection, run_id: int, cfg: Config = Config()) -> dict:
    store = Store(con)
    c = Counts()
    since = last_run_at(con)
    store.stage_start(run_id, "patterns")
    run(con, run_id, cfg, c, since=since)
    store.stage_end(run_id, "patterns", c.out())
    return c.out()
