"""M2-6 state: keep each thread's state current as it gains events (plan 7.5 M2-6; contract 7.8).

    pool     code    active threads with formal events linked after their state was last
                     written or reviewed ("new events")
    ask      judge   one call per thread (prompts/state.md): the card and its new events ->
                     point-level edits, or "no change"
    apply    code    edits applied to the current version; the result written through
                     Store.set_thread_state (invariant 5: every point cites an event of the
                     thread); every answer, "no change" included, recorded in state_reviews

Edits, not rewrites: kept points are copied word for word by code, so detail is not worn
away by repeated rewriting, and the model writes only what changed. A warning-only lint
flags new or replaced points with no named entity, number or date; it never rejects a
point until the user's audit has shown what it catches (plan M2-6).
M2 writes no probability or surprise mark: expected_next stays a list of statements.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass, field

from . import cards, llm, structure, verify
from .pipeline import Counts, llm_options
from .store import InvariantError, Store

log = logging.getLogger("worldpulse.threadstate")

PROMPT = "state"
CITE = re.compile(r"\[#(\d+)\]")
SPECIFIC = re.compile(r"\d|(?<!^)(?<![.!?] )\b[A-Z][\w&.-]+")   # a digit, or a capitalised word not opening a sentence


@dataclass(frozen=True)
class Config:
    max_threads: int = 15      # threads reviewed per run, those with the most new events first; the rest wait
    headlines: int = 5         # dated source headlines shown per event
    summary_chars: int = 600   # ... each with the source's own summary (raw items keep at most 600)
    card_recent: int = 8       # FACTS lines on the card (the new events are listed again below it)
    min_points: int = 2
    max_points: int = 5
    workers: int = 3
    verify: verify.Config = field(default_factory=verify.Config)
    llm: dict = field(default_factory=dict)


# ------------------------------------------------------------------ pool --
def pool(con: sqlite3.Connection, cfg: Config = Config()) -> dict[int, list[int]]:
    """{thread: [new event ids]} for active threads with a current version. New: formal links
    with an id above the thread's last review watermark; for a thread never reviewed, links
    recorded after its current version (the M0 import, discovery: their links precede it)."""
    version_at = {r[0]: r[1] for r in con.execute(
        "SELECT thread_id, recorded_at FROM thread_versions WHERE superseded_at IS NULL")}
    watermark = {r[0]: r[1] for r in con.execute(
        "SELECT thread_id, through_link_id FROM state_reviews r WHERE id ="
        " (SELECT MAX(id) FROM state_reviews s WHERE s.thread_id = r.thread_id)")}
    out: dict[int, list[int]] = {}
    for r in con.execute(
            "SELECT l.id, l.thread_id, l.event_id, l.recorded_at FROM event_threads l"
            " JOIN threads th ON th.id = l.thread_id JOIN events e ON e.id = l.event_id"
            " WHERE l.kind = 'formal' AND l.invalidated_at IS NULL AND e.retired_at IS NULL"
            " AND th.status = 'active' AND th.merged_into IS NULL ORDER BY l.thread_id, l.event_id"):
        t = r["thread_id"]
        if t not in version_at:
            continue
        new = r["id"] > watermark[t] if watermark.get(t) is not None else r["recorded_at"] > version_at[t]
        if new:
            out.setdefault(t, []).append(r["event_id"])
    return out


def extended(con: sqlite3.Connection) -> dict[int, dict[int, set[int]]]:
    """{thread: {event: raw items}} for formal events of active threads that absorbed further
    reports since the thread's last review. Merging joins a later development to an existing
    event when they read alike, so an event the state already covers can carry news it does not.
    A review saw the reports of its own run and earlier ones. Reviews under state-v1 were never
    shown them, so they do not count; a thread with no other review counts from its creation."""
    seen = {r[0]: r[1] for r in con.execute(
        "SELECT r.thread_id, MAX(r.run_id) FROM state_reviews r JOIN runs ON runs.id = r.run_id"
        " WHERE runs.prompt_version NOT LIKE '%state-v1%' GROUP BY r.thread_id")}
    out: dict[int, dict[int, set[int]]] = {}
    for r in con.execute(
            "SELECT l.thread_id, th.run_id born, c.event_id, c.run_id, c.detail FROM change_log c"
            " JOIN event_threads l ON l.event_id = c.event_id AND l.kind = 'formal' AND l.invalidated_at IS NULL"
            " JOIN threads th ON th.id = l.thread_id AND th.status = 'active' AND th.merged_into IS NULL"
            " JOIN events e ON e.id = c.event_id AND e.retired_at IS NULL"
            " WHERE c.change_type = 'sources_added' ORDER BY c.id"):
        if r["run_id"] > seen.get(r["thread_id"], r["born"]):
            out.setdefault(r["thread_id"], {}).setdefault(r["event_id"], set()).update(json.loads(r["detail"])["items"])
    return out


def _new_events_text(con, new: list[int], grown: dict[int, set[int]], cfg: Config) -> str:
    """The NEW EVENTS block: each event with its dated source headlines; an event the thread
    already held is marked, and shows only the reports added since."""
    ids = new + [e for e in grown if e not in new]
    lines = cards.event_lines(con, ids)
    full = cards.headlines(con, new, limit=cfg.headlines, summary_chars=cfg.summary_chars)
    added = cards.headlines(con, list(grown), limit=cfg.headlines, summary_chars=cfg.summary_chars, only=grown)
    out = []
    for e in ids:
        mark = "" if e in new else f"\n    ALREADY IN THE THREAD; {len(grown[e])} report(s) added since the last review:"
        out.append(lines[e] + mark + "".join("\n    source: " + h for h in (full[e] if e in new else added[e])))
    return "\n".join(out)


def _watermark(con, t: int) -> int:
    return con.execute("SELECT COALESCE(MAX(id), 0) FROM event_threads WHERE thread_id = ?", (t,)).fetchone()[0]


def _current(con, t: int) -> dict:
    v = con.execute("SELECT state_points, drivers, expected_next FROM thread_versions"
                    " WHERE thread_id = ? AND superseded_at IS NULL", (t,)).fetchone()
    return {"points": json.loads(v["state_points"]), "drivers": json.loads(v["drivers"]),
            "expected_next": json.loads(v["expected_next"])}


# ----------------------------------------------------------- check, apply --
def _list_op(x, name, lo, hi) -> list[str]:
    if not isinstance(x, dict) or x.get("op") not in ("keep", "replace"):
        return [f'"{name}" must be {{"op": "keep"}} or {{"op": "replace", "items": [...]}}']
    if x["op"] == "replace":
        items = x.get("items")
        if not isinstance(items, list) or not lo <= len(items) <= hi or \
                not all(isinstance(s, str) and s.strip() for s in items):
            return [f'"{name}" replace needs {lo} to {hi} non-empty strings']
    return []


def check_state(obj, v: dict) -> list[str]:
    """The `check` given to llm.complete_many. v: _n (current points), _events (event ids the
    thread holds), _min, _max."""
    if not isinstance(obj, dict) or not isinstance(obj.get("change"), bool):
        return ['the reply must have "change": true or false']
    if not obj["change"]:
        return []
    p = []
    ops = obj.get("points")
    if not isinstance(ops, list) or not ops:
        return ['"points" must be a list of edits']
    seen, result = [], 0
    for i, op in enumerate(ops):
        kind = op.get("op") if isinstance(op, dict) else None
        if kind not in ("keep", "replace", "drop", "add"):
            p.append(f"points[{i}]: op must be keep, replace, drop or add")
            continue
        if kind in ("keep", "replace", "drop"):
            idx = op.get("index")
            if not isinstance(idx, int) or not 1 <= idx <= v["_n"]:
                p.append(f"points[{i}]: index must be 1 to {v['_n']}")
                continue
            seen.append(idx)
        if kind in ("replace", "add"):
            text = op.get("text")
            if not isinstance(text, str) or not text.strip():
                p.append(f"points[{i}]: {kind} needs a text")
                continue
            cited = {int(x) for x in CITE.findall(text)}
            if not cited:
                p.append(f"points[{i}]: the point cites no event")
            elif cited <= v.get("_unverified", set()) and not verify.HEDGE.search(CITE.sub("", text)):
                p.append(f"points[{i}]: rests only on unverified events but tells them as fact; attribute it"
                         " (reportedly, sources say, the Times reports)")
            elif not cited <= v["_events"]:
                p.append(f"points[{i}]: cites {sorted(cited - v['_events'])}, which are not events of this thread")
        if kind != "drop":
            result += 1
    missing = sorted(set(range(1, v["_n"] + 1)) - set(seen))
    twice = sorted({i for i in seen if seen.count(i) > 1})
    if missing:
        p.append(f"existing points {missing} are not kept, replaced or dropped")
    if twice:
        p.append(f"existing points {twice} appear more than once")
    if not v["_min"] <= result <= v["_max"]:
        p.append(f"the result has {result} points; it must have {v['_min']} to {v['_max']}")
    p += _list_op(obj.get("drivers"), "drivers", 1, 3)
    p += _list_op(obj.get("expected_next"), "expected_next", 1, 3)
    return p


def apply_edits(cur: dict, obj: dict) -> tuple[dict, list[int]]:
    """The new state from a checked reply, and the 1-based numbers (in the new state) of the
    written points the lint flags."""
    points, flagged = [], []
    for op in obj["points"]:
        k = op["op"]
        if k == "keep":
            points.append(cur["points"][op["index"] - 1])
        elif k in ("replace", "add"):
            text = " ".join(op["text"].split())
            points.append(text)
            if not SPECIFIC.search(CITE.sub("", text)):
                flagged.append(len(points))
    new = {"points": points}
    for key in ("drivers", "expected_next"):
        x = obj.get(key) or {"op": "keep"}      # the M3 deep path writes no expected_next: code builds it
        new[key] = cur[key] if x["op"] == "keep" else [" ".join(s.split()) for s in x["items"]]
    return new, flagged


# ----------------------------------------------------------------- verify --
def _unverified(con, store: Store, t: int) -> set[int]:
    ids = sorted(store.thread_event_ids(t))
    return {r[0] for r in con.execute(f"SELECT id FROM events WHERE status != 'verified' AND id IN"
                                      f" ({','.join('?' * len(ids))})", ids)} if ids else set()


def _written(res: dict) -> list[tuple[int, str]]:
    return [(i, " ".join(op["text"].split())) for i, op in enumerate(res["points"]) if op["op"] in ("replace", "add")]


def without(res: dict, drop: set[int], v: dict) -> dict:
    """The reply with the edits at `drop` undone: a replaced point is kept as it was, an added one
    left out. Drivers and expected next were written together with them, so they are kept as they
    were. A dropped original comes back if the state would fall below its minimum."""
    ops = []
    for i, op in enumerate(res["points"]):
        if i not in drop:
            ops.append(op)
        elif op["op"] == "replace":
            ops.append({"op": "keep", "index": op["index"]})
    if sum(op["op"] != "drop" for op in ops) < v["_min"]:
        ops = [{"op": "keep", "index": op["index"]} if op["op"] == "drop" else op for op in ops]
    while sum(op["op"] != "drop" for op in ops) > v["_max"]:
        ops.pop(max(i for i, op in enumerate(ops) if op["op"] == "add"))
    return {**res, "points": ops, "drivers": {"op": "keep"}, "expected_next": {"op": "keep"}}


def _verified(con, llm_con, run_id, batch, results, cfg, c, meter, *, prompt: str = PROMPT,
              check=check_state) -> tuple[list, list]:
    """Check every newly written point against its sources with the verifier model. A fault goes
    back to the writer once, with the verifier's words; what still fails is left out, and the rest
    of the edit stands. Without a verdict nothing of that thread is written: it waits.
    Returns (replies, per-thread check records). prompt and check: the writer's (the M3 deep path
    passes its own; cfg then needs .llm, .verify and .workers)."""
    writer = (cfg.llm.get(prompt) or {}).get("model") or llm.model_for(llm.load_prompt(prompt).tier)
    marks: list[list[dict]] = [[] for _ in batch]
    out = list(results)

    def ask(which: list[int], skip: dict[int, set[str]]):
        jobs = [(k, i, text) for k in which if out[k] and out[k]["change"] for i, text in _written(out[k])
                if text not in skip.get(k, set())]
        got = verify.verify(llm_con, run_id, [(text, verify.source_block(con, text, cfg.verify)) for _, _, text in jobs],
                            cfg.verify, writer=writer, meter=meter)
        c["points_checked"] += len(jobs)
        return [(k, i, text, r) for (k, i, text), r in zip(jobs, got)]

    fine: dict[int, set[str]] = {}
    faults: dict[int, list[tuple[str, str, str]]] = {}
    for k, _, text, r in ask(range(len(batch)), {}):
        if r is None:
            out[k], marks[k] = None, []
        elif r["verdict"] == "supported":
            fine.setdefault(k, set()).add(text)
            marks[k].append({"text": text, "round": 1, **r, "outcome": "written"})
        else:
            faults.setdefault(k, []).append((text, r["verdict"], r["problem"]))
            marks[k].append({"text": text, "round": 1, **r, "outcome": "sent back"})
    back = [k for k in faults if out[k] is not None]
    c["points_sent_back"] += sum(len(faults[k]) for k in back)
    if back:
        again = [{**batch[k], "feedback": "\nA checker compared your previous reply with the sources and found faults. Write"
                  " the whole reply again. Fix these points, or leave them out; keep the rest of your reply as it was:\n"
                  + "\n".join(f"- {t}\n  ({verdict}) {problem}" for t, verdict, problem in faults[k])
                  + "\nYour previous reply: " + json.dumps(results[k], ensure_ascii=False)} for k in back]
        second = llm.complete_many(llm_con, run_id, prompt, again, check, workers=cfg.workers, meter=meter,
                                   **llm_options(cfg, prompt))
        for k, res in zip(back, second):
            if res is not None:
                out[k] = res
        bad: dict[int, set[int]] = {}
        for k, i, text, r in ask(back, fine):
            if r is None:
                out[k], marks[k] = None, []
            elif r["verdict"] == "supported":
                marks[k].append({"text": text, "round": 2, **r, "outcome": "written"})
            else:
                bad.setdefault(k, set()).add(i)
                marks[k].append({"text": text, "round": 2, **r, "outcome": "left out"})
        for k in back:
            if out[k] is not None and bad.get(k):
                out[k] = without(out[k], bad[k], batch[k])
                c["points_left_out"] += len(bad[k])
    for k, res in enumerate(out):                 # 'written' means it is in the state that gets written
        if res is not None:
            final = set(apply_edits(batch[k]["_cur"], res)[0]["points"]) if res["change"] else set()
            for m in marks[k]:
                if m["outcome"] == "written" and m["text"] not in final:
                    m["outcome"] = "left out"
    return out, marks


# ------------------------------------------------------------------ stage --
def update(con: sqlite3.Connection, run_id: int | None, cfg: Config = Config(), counts=None, *,
           dry_run: bool = False, echo=print) -> list[dict]:
    """The state stage. Returns one record per thread reviewed. Counts: threads_with_new_events,
    reviewed, changed, no_change, unchanged_edits (a 'change' that changed nothing), capped,
    pending, write_failed, hollow_lint, plus llm_* from the meter."""
    if not dry_run and run_id is None:
        raise ValueError("the state stage needs a run unless dry_run")
    c = counts if isinstance(counts, Counts) else Counts()
    meter = c.metered()
    store = Store(con)
    new, grown = pool(con, cfg), extended(con)
    todo = {t: new.get(t, []) + sorted(set(grown.get(t, {})) - set(new.get(t, []))) for t in {*new, *grown}}
    todo = {t: evs for t, evs in todo.items() if con.execute(
        "SELECT 1 FROM thread_versions WHERE thread_id = ? AND superseded_at IS NULL", (t,)).fetchone()}
    c["threads_with_new_events"] += len(todo)
    c["extended_events"] += sum(len(set(grown.get(t, {})) - set(new.get(t, []))) for t in todo)
    order = sorted(todo, key=lambda t: (-len(todo[t]), t))
    chosen = order[:cfg.max_threads]
    c["capped"] += len(order) - len(chosen)
    if not chosen:
        if isinstance(counts, dict):
            counts.update(c.out())
        return []
    batch = []
    for t in chosen:
        cur = _current(con, t)
        batch.append({"card": cards.thread_card(con, t, recent=cfg.card_recent),
                      "new_events": _new_events_text(con, new.get(t, []), grown.get(t, {}), cfg),
                      "_thread": t, "_cur": cur, "_n": len(cur["points"]), "_events": store.thread_event_ids(t),
                      "_mark": _watermark(con, t), "feedback": "", "_unverified": _unverified(con, store, t),
                      "_min": cfg.min_points, "_max": cfg.max_points})
    c["reviewed"] += len(batch)
    mark = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
    llm_con, scratch = (structure._scratch_copy(con) if dry_run else (con, None))
    try:
        results = llm.complete_many(llm_con, None if dry_run else run_id, PROMPT, batch, check_state,
                                    workers=cfg.workers, meter=meter, **llm_options(cfg, PROMPT))
        results, checked = _verified(con, llm_con, None if dry_run else run_id, batch, results, cfg, c, meter)
    finally:
        if scratch:
            structure._keep_calls(llm_con, con, mark)
            llm_con.close()
            os.unlink(scratch)
    out = []
    for b, res, marks in zip(batch, results, checked):
        t, cur = b["_thread"], b["_cur"]
        rec = {"thread": t, "new_events": todo[t], "decision": None, "note": None, "before": cur, "after": None,
               "hollow_lint": [], "checks": marks}
        if res is None:
            c["pending"] += 1
            rec["note"] = "no valid reply; waits"
            out.append(rec)
            continue
        if res["change"]:
            new, flagged = apply_edits(cur, res)
            if new == cur:
                c["unchanged_edits"] += 1
                res = {"change": False, "note": "edits changed nothing"}
            else:
                rec.update(decision="change", note=res.get("rationale"), after=new, hollow_lint=flagged)
        if not res["change"]:
            rec.update(decision="no_change", note=res.get("note"))
        if dry_run:
            echo(_describe(rec))
            c["changed" if rec["decision"] == "change" else "no_change"] += 1
            c["hollow_lint"] += len(rec["hollow_lint"])
            out.append(rec)
            continue
        try:
            with store.tx():
                vid = None
                if rec["decision"] == "change":
                    vid = store.set_thread_state(run_id, t, rec["after"]["points"], rec["after"]["drivers"],
                                                 rec["after"]["expected_next"], rationale=rec["note"])
                for m in marks:
                    store.add_point_check(run_id, t, m["text"], m["round"], m["verdict"], m["outcome"],
                                          verify.model(cfg.verify), m["problem"])
                store.add_state_review(run_id, t, rec["decision"], todo[t], version_id=vid, note=rec["note"],
                                       hollow_lint=rec["hollow_lint"], through_link_id=b["_mark"])
        except InvariantError as err:
            c["write_failed"] += 1
            rec["note"] = f"not written: {err}"
            log.warning("state: thread %d not written (%s)", t, err)
            out.append(rec)
            continue
        c["changed" if rec["decision"] == "change" else "no_change"] += 1
        c["hollow_lint"] += len(rec["hollow_lint"])
        out.append(rec)
    if isinstance(counts, dict):
        counts.update(c.out())
    return out


def _describe(rec: dict) -> str:
    head = f"T{rec['thread']} ({len(rec['new_events'])} new): {rec['decision']}: {rec['note']}"
    if rec["decision"] != "change":
        return "\n".join([head] + [f"    checker, round {m['round']}: {m['verdict']} -> {m['outcome']}: {m['problem']}"
                                   for m in rec.get("checks", ()) if m["verdict"] != "supported"])
    b, a = rec["before"], rec["after"]
    lines = [head]
    for p in b["points"]:
        if p not in a["points"]:
            lines.append(f"    - {p}")
    for i, p in enumerate(a["points"], 1):
        if p not in b["points"]:
            lines.append(f"    + {p}" + ("   [lint: no name, number or date]" if i in rec["hollow_lint"] else ""))
    if a["expected_next"] != b["expected_next"]:
        lines.append("    expected next now: " + " | ".join(a["expected_next"]))
    if a["drivers"] != b["drivers"]:
        lines.append("    drivers now: " + " | ".join(a["drivers"]))
    lines += [f"    checker, round {m['round']}: {m['verdict']} -> {m['outcome']}: {m['problem']}" for m in rec.get("checks", ())
              if m["verdict"] != "supported"]
    return "\n".join(lines)


def run_state(con: sqlite3.Connection, run_id: int, cfg: Config = Config()) -> dict:
    """update() as a recorded stage of a run."""
    store = Store(con)
    c = Counts()
    store.stage_start(run_id, "state")
    update(con, run_id, cfg, c)
    store.stage_end(run_id, "state", c.out())
    return c.out()
