"""wp eval-discover: discovery from nothing (plan 7.6 b), scored against the existing threads.

A scratch copy of world.db (opened read-only) has every thread set `rejected`, so no event
has a thread and no title is taken. discover() then runs over the whole window, pass after
pass until a pass creates nothing (a daily run would see the same groups over several days;
leftovers of a group the model split are regrouped on the next pass). The truth is
world.db's formal links, overridden by the blind adjudication of thread membership
(curation/gold_thread_corrections_v1.json) where it exists.

This is a single sweep with the whole window in view, not a day-by-day walk: cheaper, and
the right question for a first measure ("does it find the stories?"), but it does not test
how early a thread is found. Calls are harvested into data/eval/discover/calls.db, which
seeds the cache of the next run.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from dataclasses import asdict, replace
from datetime import datetime
from itertools import combinations
from pathlib import Path

from . import db, discover, evaluate_assign as ea, structure
from .store import Store

OUT_DIR = ea.evaluate.EVAL_DIR / "discover"
CAVEAT = ("The reference threads were drafted by a model with the whole window in view and never reviewed by a"
          " person; their membership is partly corrected by a second model's blind adjudication, also unreviewed.")


def build_scratch(world: sqlite3.Connection, path: Path, extra_cache=()) -> sqlite3.Connection:
    path = Path(path)
    if path.resolve() in {Path(db.WORLD_DB).resolve(), Path(db.USER_DB).resolve()}:
        raise ValueError(f"{path}: the scratch database may not be world.db or user.db")
    ea._drop(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    dst = sqlite3.connect(path)
    world.backup(dst)
    dst.close()
    con = db.world(path)
    s = Store(con)
    run = s.start_run("human", "none", "eval-discover-setup", note="every thread rejected: discovery from nothing")
    for (t,) in con.execute("SELECT id FROM threads WHERE status != 'rejected' AND merged_into IS NULL").fetchall():
        s.set_thread_status(run, t, "rejected", "discovery from nothing (eval)")
    s.end_run(run)
    ea.seed_cache(con, extra_cache)
    return con


def _truth(world: sqlite3.Connection, corrections) -> tuple[dict[int, int], dict[int, str]]:
    """{event: reference thread} and {thread: title}. Formal links, then adjudicated verdicts:
    a `no` removes the event from that thread, a `yes` puts it there."""
    ref = dict(structure._formal_links(world))
    verdicts = ea.load_corrections(corrections) or {}
    for (e, t), v in verdicts.items():
        if v == "no" and ref.get(e) == t:
            del ref[e]
        elif v == "yes":
            ref[e] = t
    titles = {r[0]: r[1] for r in world.execute("SELECT id, title FROM threads")}
    return ref, titles


def _clusters(m: dict[int, int]) -> dict[int, set[int]]:
    out = defaultdict(set)
    for e, t in m.items():
        out[t].add(e)
    return out


def score(pred: dict[int, int], ref: dict[int, int], events: set[int]) -> dict:
    """Pairwise and B-cubed agreement of two event -> thread maps over `events`, plus which
    reference threads were found (a predicted thread holds at least half of the reference
    thread's events, and they are at least half of the predicted thread)."""
    pred = {e: t for e, t in pred.items() if e in events}
    ref = {e: t for e, t in ref.items() if e in events}
    pc, rc = _clusters(pred), _clusters(ref)
    pp = {frozenset(x) for c in pc.values() for x in combinations(sorted(c), 2)}
    rp = {frozenset(x) for c in rc.values() for x in combinations(sorted(c), 2)}
    both = pp & rp
    bp = [len(pc[pred[e]] & rc.get(ref.get(e), set())) / len(pc[pred[e]]) for e in pred]
    br = [len(rc[ref[e]] & pc.get(pred.get(e), set())) / len(rc[ref[e]]) for e in ref]
    found, matched = {}, set()
    for g, ge in rc.items():
        if len(ge) < 2:
            continue
        for p, pe in pc.items():
            k = len(ge & pe)
            if k * 2 >= len(ge) and k * 2 >= len(pe):
                found[g] = p
                matched.add(p)
                break
    scorable = [g for g, ge in rc.items() if len(ge) >= 2]
    r = lambda a, b: round(a / b, 4) if b else None  # noqa: E731
    return {"pairwise": {"precision": r(len(both), len(pp)), "recall": r(len(both), len(rp)),
                         "pred_pairs": len(pp), "ref_pairs": len(rp)},
            "bcubed": {"precision": r(sum(bp), len(bp)), "recall": r(sum(br), len(br))},
            "threads": {"reference": len(scorable), "found": len(found), "found_share": r(len(found), len(scorable)),
                        "predicted": len(pc), "without_counterpart": sorted(set(pc) - matched)},
            "found": found, "missed": sorted(set(scorable) - set(found)),
            "events_in_pred": len(pred), "events_in_ref": len(ref)}


def run(world_path: Path | str | None = None, *, cfg: discover.Config | None = None, passes: int = 3,
        corrections=ea.CORRECTIONS, out_dir: Path | str | None = None, label: str = "", echo=print) -> dict:
    cfg = cfg or discover.Config(max_new=100, max_calls=100)
    out_dir = Path(out_dir or OUT_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    world = ea.ro(world_path or db.WORLD_DB)
    ref, ref_titles = _truth(world, corrections)
    ledger = db.world(out_dir / ea.LEDGER)
    con = build_scratch(world, out_dir / "scratch.db", extra_cache=[ledger])
    cfg = replace(cfg, hide_threads_to=con.execute("SELECT MAX(id) FROM threads").fetchone()[0])
    events = set(discover.pool(con, cfg))
    s = Store(con)
    model = ea.llm.model_for(ea.llm.load_prompt(discover.PROMPT).tier)
    version = ea.llm.load_prompt(discover.PROMPT).version
    wm = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
    per_pass, records = [], []
    for i in range(passes):
        run_id = s.start_run("daily", model, version, note=f"eval-discover pass {i + 1}")
        c = {}
        recs = discover.discover(con, run_id, cfg, c)
        s.end_run(run_id)
        records += [{**r, "pass": i + 1} for r in recs]
        per_pass.append({k: c.get(k, 0) for k in ("pool", "groups", "asked", "proposed", "new_threads", "refused", "unsupported", "declined", "pending",
                                                  "write_failed", "llm_calls", "llm_cache_hits", "llm_input_tokens",
                                                  "llm_output_tokens", "llm_cost_usd")})
        echo(f"eval-discover: pass {i + 1}: {per_pass[-1]}")
        if not c.get("new_threads"):
            break
    ea.harvest(con, wm, ledger, label or "eval-discover")
    new = {r[0]: r[1] for r in con.execute("SELECT id, title FROM threads WHERE status = 'active'")}
    formal, anylink = {}, {}
    for r in con.execute("SELECT event_id, thread_id, kind FROM event_threads WHERE invalidated_at IS NULL"):
        if r["thread_id"] in new:
            anylink.setdefault(r["event_id"], r["thread_id"])
            if r["kind"] == "formal":
                formal[r["event_id"]] = r["thread_id"]
    members = _clusters(anylink)
    result = {"stage": "discover", "label": label, "started_at": datetime.now().isoformat(timespec="seconds"),
              "prompt_version": version, "model": model, "config": asdict(cfg), "caveat": CAVEAT,
              "corrections": str(corrections) if ea.load_corrections(corrections) else None,
              "pool": len(events), "passes": per_pass,
              "scores": {"formal links": score(formal, ref, events), "formal and candidate": score(anylink, ref, events)},
              "new_threads": {t: {"title": new[t], "events": sorted(members.get(t, ()))} for t in sorted(new)},
              "reference_titles": ref_titles, "reference": ref, "records": records}
    con.close()
    world.close()
    ledger.close()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    p = out_dir / f"discover-{stamp}{('-' + label) if label else ''}.json"
    p.write_text(json.dumps(result, indent=1, ensure_ascii=False, default=list))
    result["file"] = str(p)
    return result


def render(result: dict) -> str:
    L = [f"== wp eval-discover  ({result['started_at']}; {result['prompt_version']} on {result['model']})",
         f"NOTE: {result['caveat']}",
         f"Discovery from nothing over {result['pool']} events, one sweep of the whole window, up to"
         f" {len(result['passes'])} pass(es)."]
    for i, p in enumerate(result["passes"], 1):
        L.append(f"  pass {i}: {p['groups']} groups, {p['asked']} asked, {p['new_threads']} new threads,"
                 f" {p['declined']} declined, {p['refused']} refused by the judge, {p['unsupported']} unsupported, {p['pending']} pending, {p['write_failed']} failed;"
                 f" {p['llm_calls']} calls ({p['llm_cache_hits']} cached), {p['llm_input_tokens']} in /"
                 f" {p['llm_output_tokens']} out, ${p['llm_cost_usd']:.4f}")
    rt = result["reference_titles"]
    for name, sc in result["scores"].items():
        th = sc["threads"]
        L += ["", f"-- {name}",
              f"  pairwise P {sc['pairwise']['precision']} R {sc['pairwise']['recall']}"
              f" ({sc['pairwise']['pred_pairs']} predicted pairs, {sc['pairwise']['ref_pairs']} reference pairs);"
              f" B-cubed P {sc['bcubed']['precision']} R {sc['bcubed']['recall']}",
              f"  reference threads found: {th['found']} of {th['reference']} ({th['found_share']});"
              f" new threads {th['predicted']}, {len(th['without_counterpart'])} with no reference counterpart"]
    sc = result["scores"]["formal and candidate"]
    nt = result["new_threads"]
    L += ["", "-- new threads"]
    for t, x in nt.items():
        ref_of = Counter(result["reference"].get(e) for e in x["events"])
        g, n = ref_of.most_common(1)[0] if ref_of else (None, 0)
        tag = "matches" if int(t) in sc["found"].values() or t in sc["found"].values() else "no counterpart"
        L.append(f"  T{t} {x['title'][:60]!r}: {len(x['events'])} events; most from"
                 f" {('T' + str(g) + ' ' + repr(str(rt.get(g, rt.get(str(g), '')))[:40])) if g else 'no reference thread'}"
                 f" ({n}); {tag}")
    L += ["", "-- reference threads missed"]
    for g in sc["missed"]:
        L.append(f"  T{g} {str(rt.get(g, rt.get(str(g), '')))[:60]!r}")
    if result.get("file"):
        L += ["", f"result: {result['file']}"]
    return "\n".join(L)
