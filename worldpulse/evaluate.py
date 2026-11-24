"""wp eval: replay the M0 window through stages 2-5 and score it against the gold set.

The replay runs in a scratch database (data/eval/replay.db), never in world.db.
Model calls are cached across replays (and shared with world.db's cache), so a
second replay with unchanged prompts costs nothing.

The gold set was drafted by a model and then corrected by the user, so agreement
with it is somewhat flattering to a model-based pipeline.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
from collections import Counter, defaultdict
from datetime import datetime
from itertools import combinations
from pathlib import Path

from . import db, entities, llm, pipeline
from .curation import export_gold
from .store import Store

EVAL_DIR = db.DATA / "eval"
CAVEAT = ("The gold set was drafted by a model and corrected by the user; agreement with it is somewhat"
          " flattering to a model-based pipeline.")


def _gold(path: Path | None) -> tuple[dict, str]:
    if path and path.exists():
        return json.loads(path.read_text()), str(path)
    default = db.ROOT / "curation" / "gold_v1.json"
    if default.exists():
        return json.loads(default.read_text()), str(default)
    tmp = Path(tempfile.mkdtemp(prefix="wp-gold-")) / "gold_draft.json"
    import contextlib
    import io
    with contextlib.redirect_stdout(io.StringIO()):
        g = export_gold(db.world(), tmp)
    g["_draft"] = True
    return g, f"{tmp} (uncorrected draft exported from world.db: curation/gold_v1.json does not exist yet)"


def _variant(row) -> str:
    return (row["variant"] or "") if "variant" in row.keys() else ""


def build_replay(world: sqlite3.Connection, gold: dict, path: Path,
                 extra_cache: list[sqlite3.Connection] | None = None) -> tuple[sqlite3.Connection, dict[int, int]]:
    """Fresh scratch database with the M0 raw items, sources, topics, seed entities,
    vectors and the shared model cache. Returns (connection, scratch id -> world id).
    `world` is only read. extra_cache: further databases whose successful llm_calls
    seed the cache (wp bench passes its own ledger and the eval replay)."""
    old_cache = []
    if path.exists():
        prev = sqlite3.connect(path)
        prev.row_factory = sqlite3.Row
        try:
            old_cache = prev.execute("SELECT * FROM llm_calls WHERE ok = 1").fetchall()
        except sqlite3.Error:
            pass
        prev.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(path) + suffix).unlink(missing_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    scon = db.world(path)
    store = Store(scon)
    run = store.start_run("human", "none", "eval-setup", note="copy of the M0 window for wp eval")
    src_map = {}
    for s in world.execute("SELECT * FROM sources"):
        src_map[s["id"]] = store.upsert_source({"key": s["key"], "name": s["name"], "tier": s["tier"],
                                                "domain": s["domain_hint"], "method": s["fetch_method"],
                                                "url": s["url"], "reference": s["is_reference"],
                                                "active": s["active"]})
    for d in world.execute("SELECT * FROM domains ORDER BY id"):
        store.add_domain(d["name"], d["position"])
    dom = {r["name"]: r["id"] for r in scon.execute("SELECT id, name FROM domains")}
    for t in world.execute("SELECT t.*, d.name dname FROM topics t JOIN domains d ON d.id = t.domain_id ORDER BY t.id"):
        store.add_topic(run, dom[t["dname"]], t["name"], t["position"], at=t["created_at"])
    gold_ids = [r["id"] for r in gold["raw_items"]]
    back = {}
    rows = pipeline._in(world, "SELECT * FROM raw_items WHERE id IN (?)", gold_ids)
    with store.tx():
        for r in sorted(rows, key=lambda r: r["id"]):
            it = {k: r[k] for k in ("url", "title", "summary", "content", "author", "published_at")}
            it["extra"] = json.loads(r["extra"] or "{}")
            new = store.add_raw_item(src_map[r["source_id"]], it, r["fetched_at"])
            back[new] = r["id"]
    fwd = {v: k for k, v in back.items()}
    store.end_run(run)
    entities.seed(scon)
    vecs = pipeline._in(world, "SELECT raw_item_id, model, vector FROM item_vectors WHERE raw_item_id IN (?)", gold_ids)
    by_model = defaultdict(list)
    for v in vecs:
        by_model[v["model"]].append((fwd[v["raw_item_id"]], v["vector"]))
    for model, items in by_model.items():
        store.put_vectors(model, items)
    cache = list(world.execute("SELECT * FROM llm_calls WHERE ok = 1")) + old_cache
    for extra in extra_cache or []:
        cache += list(extra.execute("SELECT * FROM llm_calls WHERE ok = 1"))
    seen = set()
    with store.tx():
        for c in cache:
            key = (c["prompt_name"], c["prompt_version"], c["model"], _variant(c), c["input_hash"])
            if key in seen:
                continue
            seen.add(key)
            store.log_llm_call(run_id=None, tier=c["tier"], model=c["model"], prompt_name=c["prompt_name"],
                               prompt_version=c["prompt_version"], input_hash=c["input_hash"], output=c["output"],
                               ok=True, input_tokens=c["input_tokens"], output_tokens=c["output_tokens"],
                               cost_usd=c["cost_usd"], duration_ms=c["duration_ms"], variant=_variant(c))
    return scon, back


def _pairs(groups: dict[int, list[int]]) -> set[tuple[int, int]]:
    out = set()
    for items in groups.values():
        out |= {tuple(sorted(p)) for p in combinations(items, 2)}
    return out


def _pr(tp, fp, fn):
    p = tp / (tp + fp) if tp + fp else 1.0
    r = tp / (tp + fn) if tp + fn else 1.0
    return round(p, 3), round(r, 3)


def score(scon: sqlite3.Connection, back: dict[int, int], gold: dict, world: sqlite3.Connection) -> dict:
    gold_event = {r["id"]: r["event_id"] for r in gold["raw_items"]}
    gold_events = {e["id"]: e for e in gold["events"]}
    g_groups = defaultdict(list)
    for i, e in gold_event.items():
        if e:
            g_groups[e].append(i)
    p_event, p_groups = {}, defaultdict(list)
    for r in scon.execute("SELECT event_id, raw_item_id FROM event_sources"):
        w = back[r["raw_item_id"]]
        p_event[w] = r["event_id"]
        p_groups[r["event_id"]].append(w)
    p_meta = {r["id"]: r for r in scon.execute(
        "SELECT e.id, e.title, e.status, t.name topic FROM events e JOIN topics t ON t.id = e.topic_id")}
    tri = {back[r["raw_item_id"]]: r for r in scon.execute(
        "SELECT t.*, tp.name topic FROM item_triage t LEFT JOIN topics tp ON tp.id = t.topic_id")}
    covered = lambda i: bool(tri.get(i) and (tri[i]["is_event"] or tri[i]["coverage"]))  # noqa: E731
    titles = {r["id"]: (r["title"], r["key"]) for r in world.execute(
        "SELECT r.id, r.title, s.key FROM raw_items r JOIN sources s ON s.id = r.source_id")}

    G, P = _pairs(g_groups), _pairs(p_groups)
    tp = len(G & P)
    merge_all = _pr(tp, len(P - G), len(G - P))
    both = {i for i in gold_event if gold_event[i] and i in p_event}
    Gb = {p for p in G if p[0] in both and p[1] in both}
    Pb = {p for p in P if p[0] in both and p[1] in both}
    merge_both = _pr(len(Gb & Pb), len(Pb - Gb), len(Gb - Pb))

    items = list(gold_event)
    is_ev = lambda i: bool(tri.get(i) and tri[i]["is_event"])  # noqa: E731
    ttp = sum(1 for i in items if gold_event[i] and is_ev(i))
    tfp = sum(1 for i in items if not gold_event[i] and is_ev(i))
    tfn = sum(1 for i in items if gold_event[i] and not is_ev(i))
    triage_pr = _pr(ttp, tfp, tfn)
    cov_pr = _pr(sum(1 for i in items if gold_event[i] and covered(i)),
                 sum(1 for i in items if not gold_event[i] and covered(i)),
                 sum(1 for i in items if gold_event[i] and not covered(i)))
    attached = sum(1 for i in items if gold_event[i] and i in p_event) / max(1, sum(1 for i in items if gold_event[i]))
    topic_hits = topic_n = 0
    for i in items:
        if not gold_event[i] or not is_ev(i):
            continue
        pred = p_meta[p_event[i]]["topic"] if i in p_event else tri[i]["topic"]
        topic_n += 1
        topic_hits += pred == gold_events[gold_event[i]]["topic"]
    status_hits = status_n = 0
    for ge, its in g_groups.items():
        pe = Counter(p_event[i] for i in its if i in p_event).most_common(1)
        if pe:
            status_n += 1
            status_hits += p_meta[pe[0][0]]["status"] == gold_events[ge]["status"]

    over = []
    for pe, its in p_groups.items():
        gs = Counter(gold_event.get(i) for i in its)
        real = [g for g in gs if g]
        if len(real) > 1 or (len(its) > 1 and None in gs and real):
            over.append({"pred_event": p_meta[pe]["title"], "gold_events": [gold_events[g]["title"] for g in real],
                         "items_not_in_gold_events": gs.get(None, 0), "size": len(its)})
    split = []
    for ge, its in g_groups.items():
        pes = Counter(p_event.get(i) for i in its)
        if len([p for p in pes if p]) > 1:
            split.append({"gold_event": gold_events[ge]["title"], "pred_events": len([p for p in pes if p]),
                          "titles": [p_meta[p]["title"] for p in pes if p][:4]})
    missed = [{"item": i, "source": titles[i][1], "title": titles[i][0], "gold_event": gold_events[gold_event[i]]["title"],
               "reason": tri[i]["reason"] if i in tri else "not triaged"}
              for i in items if gold_event[i] and not is_ev(i)]
    extra = [{"item": i, "source": titles[i][1], "title": titles[i][0], "reason": tri[i]["reason"]}
             for i in items if not gold_event[i] and is_ev(i)]
    return {
        "merge_pairwise_all": {"precision": merge_all[0], "recall": merge_all[1], "gold_pairs": len(G),
                               "pred_pairs": len(P)},
        "merge_pairwise_items_in_events_both_sides": {"precision": merge_both[0], "recall": merge_both[1]},
        "triage_is_event": {"precision": triage_pr[0], "recall": triage_pr[1], "tp": ttp, "fp": tfp, "fn": tfn},
        "triage_event_or_coverage": {"precision": cov_pr[0], "recall": cov_pr[1]},
        "gold_event_items_attached": round(attached, 3),
        "topic_accuracy": round(topic_hits / topic_n, 3) if topic_n else None,
        "status_accuracy": round(status_hits / status_n, 3) if status_n else None,
        "events": {"gold": len(g_groups), "pred": len(p_groups)},
        "not_triaged": sum(1 for i in items if i not in tri),
        "worst": {"over_merged": sorted(over, key=lambda x: -x["size"])[:15],
                  "split": sorted(split, key=lambda x: -x["pred_events"])[:15],
                  "missed": missed[:40], "false_events": extra[:40]},
        "counts": {"over_merged": len(over), "split": len(split), "missed": len(missed), "false_events": len(extra)},
    }


# Tune on items published on odd days of the month, hold out even days. Pairs that
# straddle the split count in neither part. Only general rules may be learned from
# the tuning part; the held-out part shows whether they generalise.
def _tune_day(day: str) -> bool:
    return bool(day) and int(day[8:10]) % 2 == 1


def split_scores(scon: sqlite3.Connection, back: dict[int, int], gold: dict, world: sqlite3.Connection,
                 include_all: bool = False) -> dict:
    """Core metrics on the tuning part and the held-out part of the window, plus where
    gold same-event pairs are lost (triage said not an event, no topic, merge kept apart).
    include_all adds an "all" part over the whole window, scored the same way."""
    gold_event = {r["id"]: r["event_id"] for r in gold["raw_items"]}
    day = {r[0]: (r[1] or "")[:10] for r in world.execute("SELECT id, published_at FROM raw_items")}
    p_event = {back[r[1]]: r[0] for r in scon.execute("SELECT event_id, raw_item_id FROM event_sources")}
    tri = {back[r[0]]: (r[1], r[2], r[3]) for r in scon.execute(
        "SELECT raw_item_id, is_event, topic_id, coverage FROM item_triage")}
    out = {}
    parts = [("tune", lambda i: _tune_day(day.get(i, ""))), ("holdout", lambda i: not _tune_day(day.get(i, "")))]
    if include_all:
        parts.insert(0, ("all", lambda i: True))
    for name, keep in parts:
        items = [i for i in gold_event if keep(i)]
        g, p = defaultdict(list), defaultdict(list)
        for i in items:
            if gold_event[i]:
                g[gold_event[i]].append(i)
            if i in p_event:
                p[p_event[i]].append(i)
        G, P = _pairs(g), _pairs(p)
        both = {i for i in items if gold_event[i] and i in p_event}
        Gb = {x for x in G if x[0] in both and x[1] in both}
        Pb = {x for x in P if x[0] in both and x[1] in both}
        is_ev = lambda i: bool(tri.get(i) and tri[i][0])  # noqa: E731
        tp = sum(1 for i in items if gold_event[i] and is_ev(i))
        fp = sum(1 for i in items if not gold_event[i] and is_ev(i))
        fn = sum(1 for i in items if gold_event[i] and not is_ev(i))
        cov = lambda i: bool(tri.get(i) and (tri[i][0] or tri[i][2]))  # noqa: E731
        ctp = sum(1 for i in items if gold_event[i] and cov(i))
        cfp = sum(1 for i in items if not gold_event[i] and cov(i))
        cfn = sum(1 for i in items if gold_event[i] and not cov(i))
        loss = Counter()
        for a, b in G:
            if a in p_event and b in p_event:
                loss["merged" if p_event[a] == p_event[b] else "kept apart by merge"] += 1
                continue
            why = set()
            for x in (a, b):
                if x in p_event:
                    continue
                why.add("not triaged" if x not in tri else "triage: coverage left out" if tri[x][2]
                        else "triage: not an event" if not tri[x][0]
                        else "triage: no topic" if tri[x][1] is None else "event item left out")
            loss["lost: " + " + ".join(sorted(why))] += 1
        # B-cubed over items that either side puts in an event (an item outside any event is a singleton)
        gi = {i: set(g[gold_event[i]]) if gold_event[i] else {i} for i in items}
        pi = {i: set(p[p_event[i]]) if i in p_event else {i} for i in items}
        scope = [i for i in items if gold_event[i] or i in p_event]
        b3p = sum(len(pi[i] & gi[i]) / len(pi[i]) for i in scope) / max(1, len(scope))
        b3r = sum(len(pi[i] & gi[i]) / len(gi[i]) for i in scope) / max(1, len(scope))
        out[name] = {
            "items": len(items), "gold_events": len(g), "pred_events": len(p),
            "bcubed": (round(b3p, 3), round(b3r, 3)),
            "merge_all": _pr(len(G & P), len(P - G), len(G - P)),
            "merge_both": _pr(len(Gb & Pb), len(Pb - Gb), len(Gb - Pb)),
            "triage": _pr(tp, fp, fn),
            "triage_with_coverage": _pr(ctp, cfp, cfn),
            "gold_items_attached": round(sum(1 for i in items if gold_event[i] and i in p_event)
                                         / max(1, sum(1 for i in items if gold_event[i])), 3),
            "gold_pair_outcomes": dict(loss.most_common()),
        }
    return out


def run_eval(gold_path: Path | None = None, cfg: pipeline.Config | None = None) -> dict:
    gold, gold_src = _gold(gold_path)
    world = db.world()
    path = EVAL_DIR / "replay.db"
    scon, back = build_replay(world, gold, path)
    cfg = cfg or pipeline.Config()
    cfg.eval_mode, cfg.cap = True, None
    store = Store(scon)
    run = store.start_run("daily", f"{llm.model_for('bulk')}+{llm.model_for('judge')}", pipeline.PROMPT_VERSIONS,
                          note="wp eval replay")
    t0 = datetime.now()
    stages = pipeline.run_stages(scon, run, cfg)
    secs = round((datetime.now() - t0).total_seconds(), 1)
    store.end_run(run)
    result = {
        "evaluated_at": db.now(), "gold": gold_src, "gold_is_uncorrected_draft": bool(gold.get("_draft")),
        "corrections_applied": gold.get("corrections_applied"), "caveat": CAVEAT,
        "config": {k: v for k, v in vars(cfg).items() if k not in ("now",)},
        "prompts": pipeline.PROMPT_VERSIONS, "stages": stages, "seconds": secs,
        "usage_new_calls": llm.usage(scon, run), **score(scon, back, gold, world),
        "splits": split_scores(scon, back, gold, world),
    }
    # keep the replay's new model calls in world.db's cache too (facts about the model, not the world)
    real = Store(world)
    have = {(r[0], r[1], r[2], r[3], r[4]) for r in world.execute(
        "SELECT prompt_name, prompt_version, model, variant, input_hash FROM llm_calls WHERE ok = 1")}
    for c in scon.execute("SELECT * FROM llm_calls WHERE run_id = ? AND ok = 1", (run,)):
        if (c["prompt_name"], c["prompt_version"], c["model"], _variant(c), c["input_hash"]) not in have:
            real.log_llm_call(run_id=None, tier=c["tier"], model=c["model"], prompt_name=c["prompt_name"],
                              prompt_version=c["prompt_version"], input_hash=c["input_hash"], output=c["output"],
                              ok=True, input_tokens=c["input_tokens"], output_tokens=c["output_tokens"],
                              cost_usd=c["cost_usd"], duration_ms=c["duration_ms"], variant=_variant(c))
    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    out = EVAL_DIR / f"eval-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(result, indent=1, ensure_ascii=False))
    result["_file"] = str(out)
    return result


def print_result(r: dict) -> None:
    print(f"gold: {r['gold']}")
    if r["gold_is_uncorrected_draft"]:
        print("  NOTE: scored against the uncorrected model draft, not a user-corrected gold set.")
    print(f"  {r['caveat']}")
    m, mb, t = r["merge_pairwise_all"], r["merge_pairwise_items_in_events_both_sides"], r["triage_is_event"]
    print(f"merge pairwise:      precision {m['precision']:.3f}  recall {m['recall']:.3f}"
          f"   (target >= 0.95 / >= 0.85; {m['pred_pairs']} predicted vs {m['gold_pairs']} gold pairs)")
    print(f"  items both sides call events: precision {mb['precision']:.3f}  recall {mb['recall']:.3f}")
    print(f"triage is_event:     precision {t['precision']:.3f}  recall {t['recall']:.3f}   (target recall >= 0.90;"
          f" tp {t['tp']} fp {t['fp']} fn {t['fn']})")
    if "triage_event_or_coverage" in r:
        tc = r["triage_event_or_coverage"]
        print(f"  event or coverage: precision {tc['precision']:.3f}  recall {tc['recall']:.3f};"
              f" gold-event items attached to some event {r['gold_event_items_attached']:.3f}")
    print(f"topic accuracy {r['topic_accuracy']}   status accuracy {r['status_accuracy']}   events gold"
          f" {r['events']['gold']} vs predicted {r['events']['pred']}   not triaged {r['not_triaged']}")
    u = r["usage_new_calls"]
    print(f"replay {r['seconds']}s; new model calls {u['calls']} ({u['input_tokens']} in / {u['output_tokens']} out"
          f" tokens)")
    print(f"disagreements: {json.dumps(r['counts'])}   details: {r['_file']}")
    print("split (tune = odd days, holdout = even days):")
    for name, x in r.get("splits", {}).items():
        print(f"  {name:<8} merge P/R all {x['merge_all'][0]:.3f}/{x['merge_all'][1]:.3f}"
              f"  both {x['merge_both'][0]:.3f}/{x['merge_both'][1]:.3f}"
              f"  triage P/R {x['triage'][0]:.3f}/{x['triage'][1]:.3f}"
              f" (+coverage {x['triage_with_coverage'][0]:.3f}/{x['triage_with_coverage'][1]:.3f})"
              f"  attached {x['gold_items_attached']:.3f}"
              f"  B3 P/R {x['bcubed'][0]:.3f}/{x['bcubed'][1]:.3f}"
              f"  events gold {x['gold_events']} pred {x['pred_events']}")
        print(f"           gold pairs: {json.dumps(x['gold_pair_outcomes'])}")
