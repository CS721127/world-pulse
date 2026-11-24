"""wp adjudicate: settle disagreements between the gold draft and a replay.

Every place where the latest replay (data/eval/replay.db) and the M0 draft gold set
disagree becomes a case judged blind by the synth tier under the curation rules of
plan section 7.3. Answers that contradict the draft become corrections, written to
curation/gold_corrections_v1.json. `wp export-gold --corrections FILE` applies them
on top of the draft to produce gold_v1.json. world.db is not changed: these are
model corrections, not human ones (invariant 10 keeps the human channel separate).

Bias to keep in mind: only disagreements are examined, and the adjudicating model
shares a family with the pipeline, so agreement with the corrected gold flatters
the pipeline more than agreement with the draft did.
"""
from __future__ import annotations

import json
import random
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path

from . import db, evaluate, llm

CORRECTIONS = db.ROOT / "curation" / "gold_corrections_v1.json"
NEW_EVENT_BASE = 100000


def _show_item(meta, i) -> dict:
    m = meta[i]
    return {"source": m["src"], "published": (m["published_at"] or "")[:16], "title": m["title"],
            "text": (m["summary"] or "")[:300]}


def _show_reports(meta, ids, title=None) -> dict:
    d = {"reports": [f"{meta[i]['src']} ({(meta[i]['published_at'] or '')[:10]}): {meta[i]['title']}"
                     for i in sorted(ids, key=lambda i: meta[i]["published_at"] or "")[:4]]}
    if title:
        d = {"event": title, **d}
    return d


def build_cases(world: sqlite3.Connection, replay: sqlite3.Connection, gold: dict) -> list[dict]:
    ge = {r["id"]: r["event_id"] for r in gold["raw_items"]}
    gev = {e["id"]: e for e in gold["events"]}
    w_url = {r[0]: r[1] for r in world.execute("SELECT id, url FROM raw_items")}
    for i, u in replay.execute("SELECT id, url FROM raw_items"):
        if w_url.get(i) != u:
            raise SystemExit("replay.db item ids do not match world.db; rerun wp eval first")
    pe = {r[1]: r[0] for r in replay.execute("SELECT event_id, raw_item_id FROM event_sources")}
    prole = {r[0]: r[1] for r in replay.execute("SELECT raw_item_id, role FROM event_sources")}
    pmeta = {r["id"]: r for r in replay.execute(
        "SELECT e.id, e.title, e.status, e.occurred_at, t.name topic, d.name domain FROM events e"
        " JOIN topics t ON t.id = e.topic_id JOIN domains d ON d.id = t.domain_id")}
    meta = {r["id"]: r for r in world.execute(
        "SELECT r.id, r.title, r.summary, r.published_at, s.name src FROM raw_items r"
        " JOIN sources s ON s.id = r.source_id")}
    gmem, pmem = defaultdict(list), defaultdict(list)
    for i, e in ge.items():
        if e:
            gmem[e].append(i)
    for i, p in pe.items():
        if i in ge:
            pmem[p].append(i)
    cases = []

    def add(kind, payload, apply_if, **extra):
        cases.append({"kind": kind, "payload": payload, "apply_if": apply_if, **extra})

    # A. gold-event items the replay left out of every event
    for i, e in ge.items():
        if not e or i in pe:
            continue
        others = [j for j in gmem[e] if j != i]
        if others:
            add("attach", {"item": _show_item(meta, i), "event": _show_reports(meta, others, gev[e]["title"])},
                False, op={"op": "detach", "item": i}, about=f"draft attaches item {i} to gold event {e}")
        else:
            add("is_event", {"item": _show_item(meta, i)}, False, op={"op": "detach", "item": i},
                about=f"draft makes item {i} its own event {e}")
    # B. replay-event items the draft left unattached
    for i, p in pe.items():
        if i not in ge or ge[i]:
            continue
        golds = Counter(ge[j] for j in pmem[p] if ge.get(j))
        if golds:
            e = golds.most_common(1)[0][0]
            add("attach", {"item": _show_item(meta, i), "event": _show_reports(meta, gmem[e], gev[e]["title"])},
                True, op={"op": "attach", "item": i, "event": e, "role": prole.get(i, "report")},
                about=f"replay attaches unattached item {i} to gold event {e}")
        else:
            pm = pmeta[p]
            add("is_event", {"item": _show_item(meta, i)}, True,
                op={"op": "new_event_item", "item": i, "pred_event": p, "role": prole.get(i, "report"),
                    "title": pm["title"], "topic": pm["topic"], "domain": pm["domain"], "status": pm["status"],
                    "date": pm["occurred_at"][:10]},
                about=f"replay makes unattached item {i} part of event '{pm['title'][:60]}'")
    # B2. replay events made only of items the draft left out: check the grouping too
    for p, its in pmem.items():
        if len(its) < 2 or any(ge.get(i) for i in its):
            continue
        first, *rest = sorted(its, key=lambda i: (meta[i]["published_at"] or "", i))
        for i in rest:
            add("same_event", {"A": _show_reports(meta, [first]), "B": _show_reports(meta, [i])}, False,
                op={"op": "separate", "item": i, "pred_event": p, "title": meta[i]["title"]},
                about=f"replay groups unattached items {first} and {i}")
    # C. gold events the replay split
    for e, its in gmem.items():
        parts = defaultdict(list)
        for i in its:
            if i in pe:
                parts[pe[i]].append(i)
        if len(parts) < 2:
            continue
        ordered = sorted(parts.values(), key=len, reverse=True)
        main = ordered[0]
        for part in ordered[1:]:
            pm = pmeta[pe[part[0]]]
            add("same_event", {"A": _show_reports(meta, main), "B": _show_reports(meta, part)}, False,
                op={"op": "split", "event": e, "items": part, "title": pm["title"], "topic": pm["topic"],
                    "domain": pm["domain"], "status": pm["status"], "date": pm["occurred_at"][:10]},
                about=f"replay splits gold event {e}")
    # D. replay events that span several gold events
    for p, its in pmem.items():
        gs = sorted({ge[i] for i in its if ge.get(i)}, key=lambda e: -len(gmem[e]))
        for e2 in gs[1:]:
            add("same_event", {"A": _show_reports(meta, gmem[gs[0]]), "B": _show_reports(meta, gmem[e2])}, True,
                op={"op": "merge", "into": gs[0], "from": e2}, about=f"replay merges gold events {gs[0]} and {e2}")
    return cases


def run(world: sqlite3.Connection, replay: sqlite3.Connection, gold: dict, out: Path = CORRECTIONS) -> dict:
    cases = build_cases(world, replay, gold)
    order = list(range(len(cases)))
    random.Random(11).shuffle(order)   # mix case types so neighbouring cases do not hint at each other
    lines = []
    for n, k in enumerate(order, 1):
        c = cases[k]
        c["n"] = n
        lines.append(json.dumps({"case": n, "kind": c["kind"], **c["payload"]}, ensure_ascii=False))
    batches = [{"cases": "\n".join(lines[s:s + 20]), "_n": list(range(s + 1, min(s + 21, len(lines) + 1)))}
               for s in range(0, len(lines), 20)]

    def check(o, v):
        got = set()
        for x in (o or {}).get("answers", []) if isinstance(o, dict) else []:
            if isinstance(x, dict) and (isinstance(x.get("answer"), bool) or x.get("answer") is None):
                try:
                    got.add(int(x["case"]))
                except (KeyError, TypeError, ValueError):
                    pass
        missing = set(v["_n"]) - got
        return [f"answer every case; missing {sorted(missing)[:10]}"] if missing else []

    res = llm.complete_many(world, None, "adjudicate", batches, check, workers=3)
    answers = {}
    for r in res:
        for x in (r or {}).get("answers", []):
            try:
                answers[int(x["case"])] = (x.get("answer"), str(x.get("why") or "")[:120])
            except (KeyError, TypeError, ValueError):
                pass
    ops, log_rows, tally = [], [], defaultdict(Counter)
    for c in cases:
        a, why = answers.get(c["n"], (None, "no answer"))
        label = c["about"].split(" ")[0] + " " + c["kind"]
        verdict = "unclear" if a is None else ("correct draft" if a == c["apply_if"] else "keep draft")
        tally[c["op"]["op"]][verdict] += 1
        if verdict == "correct draft":
            ops.append({**c["op"], "why": why})
        log_rows.append({"case": c["n"], "kind": c["kind"], "about": c["about"], "answer": a, "why": why,
                         "verdict": verdict, "payload": c["payload"]})
    p = llm.load_prompt("adjudicate")
    doc = {"version": "gold_corrections_v1", "created_at": db.now(),
           "made_by": f"{llm.model_for('synth')} with prompt {p.version}, blind, under plan section 7.3;"
                      " authorised by the user, not reviewed by the user",
           "cases": len(cases), "summary": {k: dict(v) for k, v in tally.items()}, "ops": ops, "log": log_rows}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=1, ensure_ascii=False))
    return doc


# ------------------------------------------------------------------- apply --
def expand_duplicates(ops: list[dict], draft_event: dict[int, int | None], dups: dict[int, int]) -> list[dict]:
    """An exact duplicate (same normalised URL or title, e.g. one article in two BBC feeds)
    shares its copy's fate: each item op is repeated for the copies that sat in the same
    place in the draft, and a split carries the copies along."""
    groups: dict[int, set[int]] = defaultdict(set)
    for d, k in dups.items():
        groups[k] |= {k, d}
    copies = {i: g for g in groups.values() for i in g}
    out, seen = [], set()
    for op in ops:
        if op["op"] == "split":
            extra = {c for i in op["items"] for c in copies.get(i, ()) if draft_event.get(c) == op["event"]}
            out.append({**op, "items": sorted(set(op["items"]) | extra)})
            continue
        if "item" not in op:
            out.append(op)
            continue
        for c in sorted(copies.get(op["item"], {op["item"]})):
            if c != op["item"] and draft_event.get(c) != draft_event.get(op["item"]):
                continue
            key = (op["op"], c)
            if key not in seen:
                seen.add(key)
                out.append({**op, "item": c, **({"via_duplicate_of": op["item"]} if c != op["item"] else {})})
    return out


def apply_corrections(gold: dict, doc: dict, dups: dict[int, int] | None = None) -> dict:
    """Return a new gold dict with the correction ops applied to the draft."""
    events = {e["id"]: {**e, "items": [dict(x) for x in e["items"]]} for e in gold["events"]}
    item_event = {r["id"]: r["event_id"] for r in gold["raw_items"]}
    counts = Counter()

    def detach(i):
        e = item_event.get(i)
        if e is None or e not in events:
            return
        events[e]["items"] = [x for x in events[e]["items"] if x["id"] != i]
        item_event[i] = None
        if not events[e]["items"]:
            del events[e]
            counts["events_removed"] += 1

    def attach(i, e, role):
        if e not in events:
            return False
        detach(i)
        events[e]["items"].append({"id": i, "role": role})
        item_event[i] = e
        return True

    new_by_pred: dict[int, int] = {}
    next_id = NEW_EVENT_BASE
    ops = expand_duplicates(doc["ops"], dict(item_event), dups or {})
    counts["ops_from_duplicates"] = sum(1 for op in ops if "via_duplicate_of" in op)
    for op in ops:                      # item level first
        if op["op"] == "detach":
            detach(op["item"])
            counts["detached"] += 1
        elif op["op"] == "attach":
            counts["attached"] += attach(op["item"], op["event"], op["role"])
    for op in ops:                      # then new events from items the draft left out
        if op["op"] == "new_event_item":
            p = op["pred_event"]
            if p not in new_by_pred:
                next_id += 1
                new_by_pred[p] = next_id
                events[next_id] = {"id": next_id, "title": op["title"], "date": op["date"], "domain": op["domain"],
                                   "topic": op["topic"], "status": op["status"], "thread_id": None, "thread": None,
                                   "link": None, "items": [], "added_by": "adjudication"}
                counts["events_added"] += 1
            attach(op["item"], new_by_pred[p], op["role"])
    for op in ops:                      # a new event's item that is a different event goes on its own
        if op["op"] == "separate" and op["pred_event"] in new_by_pred:
            e = new_by_pred[op["pred_event"]]
            if item_event.get(op["item"]) != e or len(events[e]["items"]) < 2:
                continue
            role = {x["id"]: x["role"] for x in events[e]["items"]}[op["item"]]
            next_id += 1
            events[next_id] = {**{k: events[e][k] for k in ("date", "domain", "topic", "status")},
                               "id": next_id, "title": op["title"], "thread_id": None, "thread": None,
                               "link": None, "items": [], "added_by": "adjudication (separated)"}
            attach(op["item"], next_id, role)
            counts["separated"] += 1
    for op in ops:                      # then event-level merges
        if op["op"] == "merge" and op["into"] in events and op["from"] in events:
            for x in list(events[op["from"]]["items"]):
                attach(x["id"], op["into"], x["role"])
            counts["merged"] += 1
    for op in ops:                      # then splits
        if op["op"] == "split" and op["event"] in events:
            moving = [i for i in op["items"] if item_event.get(i) == op["event"]]
            if not moving or len(moving) == len(events[op["event"]]["items"]):
                continue
            next_id += 1
            roles = {x["id"]: x["role"] for x in events[op["event"]]["items"]}
            events[next_id] = {"id": next_id, "title": op["title"], "date": op["date"], "domain": op["domain"],
                               "topic": op["topic"], "status": op["status"], "thread_id": None, "thread": None,
                               "link": None, "items": [], "added_by": "adjudication (split)"}
            for i in moving:
                attach(i, next_id, roles.get(i, "report"))
            counts["split"] += 1
    out = dict(gold)
    out["events"] = sorted(events.values(), key=lambda e: (e["date"], e["id"]))
    out["raw_items"] = [{**r, "event_id": item_event.get(r["id"])} for r in gold["raw_items"]]
    out["corrections"] = {"file": doc["version"], "made_by": doc["made_by"], "applied": dict(counts)}
    return out
