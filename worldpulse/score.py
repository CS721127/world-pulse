"""M3-8 scoreboard (plan 8.8): every measure computed by code, per series, with its sample size.

Read-only over world.db (and user.db for audits and reported misses). What counts:
- A *commitment* is the first forecast per target and arm (`scored_forecasts.is_commitment`), and only a
  `scored` one counts: decided by code, or by evidence fetched after the probability was given. Later
  rows are revisions, scored only under "revision". A market review that saw the price is a revision.
- Calibration, Brier and log loss are over the `memory` arm's commitments; the `no_memory` arm (M3-10)
  appears only in the paired gain from memory.
- The base rate "so far" for a forecast is the share of earlier-resolved commitments of the series that
  came true, with one success and one failure added (so the first has 0.5).
"""
from __future__ import annotations

import json
import math
import random
import sqlite3
from collections import defaultdict
from datetime import datetime
from statistics import median

BUCKETS = 10
REVERSAL = 0.2


def _brier(p: float, o: int) -> float:
    return (p - o) ** 2


def _logloss(p: float, o: int) -> float:
    return -math.log(p if o else 1 - p)


def _mean(xs) -> float | None:
    xs = list(xs)
    return round(sum(xs) / len(xs), 4) if xs else None


def _week(ts: str) -> str:
    y, w, _ = datetime.fromisoformat(ts.replace("Z", "+00:00")).isocalendar()
    return f"{y}-W{w:02d}"


def _q(con, sql, *args):
    return con.execute(sql, args).fetchall()


def _has(con, table: str) -> bool:
    return bool(_q(con, "SELECT 1 FROM sqlite_master WHERE name = ?", table))


# ------------------------------------------------------------- forecasts --
def _kind(con, target_kind: str, target_id: int) -> str:
    if target_kind != "prediction":
        return target_kind
    r = _q(con, "SELECT kind FROM predictions WHERE id = ?", target_id)
    return f"prediction:{r[0][0]}" if r else "prediction"


def calibration(rows: list[dict]) -> list[dict]:
    """rows: {p, o}. Ten buckets of width 0.1; a probability of exactly 0.1 falls in the second."""
    b = defaultdict(list)
    for r in rows:
        b[min(int(r["p"] * BUCKETS), BUCKETS - 1)].append(r)
    return [{"bucket": f"{i / BUCKETS:.1f}-{(i + 1) / BUCKETS:.1f}", "n": len(b[i]),
             "mean_p": _mean(r["p"] for r in b[i]), "share_true": _mean(r["o"] for r in b[i])}
            for i in range(BUCKETS) if b[i]]


def base_rate_brier(rows: list[dict]) -> float | None:
    """Brier of predicting, for each forecast, the share true among those resolved before it."""
    if not rows:
        return None
    done, out = [], []
    for r in sorted(rows, key=lambda r: (r["resolved_at"], r["id"])):
        earlier = [d["o"] for d in done if d["resolved_at"] < r["resolved_at"]]
        out.append(_brier((sum(earlier) + 1) / (len(earlier) + 2), r["o"]))
        done.append(r)
    return _mean(out)


def bootstrap(diffs: list[float], *, n: int = 2000, seed: int = 0) -> list[float] | None:
    if len(diffs) < 2:
        return None
    rng = random.Random(seed)
    means = sorted(sum(rng.choice(diffs) for _ in diffs) / len(diffs) for _ in range(n))
    return [round(means[int(0.025 * n)], 4), round(means[int(0.975 * n) - 1], 4)]


def series_scores(con: sqlite3.Connection, series_id: int) -> dict:
    sf = [dict(r) for r in _q(con, "SELECT * FROM scored_forecasts WHERE series_id = ? ORDER BY id", series_id)]
    for r in sf:
        r["kind"] = _kind(con, r["target_kind"], r["target_id"])
    commits = [{"id": r["id"], "p": r["probability"], "o": r["outcome"], "resolved_at": r["resolved_at"],
                "kind": r["kind"], "target": (r["target_kind"], r["target_id"]), "by_code": r["by_code"]}
               for r in sf if r["arm"] == "memory" and r["is_commitment"] and r["scored"] and r["outcome"] is not None]
    pending = sum(1 for r in sf if r["arm"] == "memory" and r["is_commitment"] and r["outcome_status"] in (None, "open"))
    unscored = sum(1 for r in sf if r["arm"] == "memory" and r["is_commitment"] and r["outcome"] is not None
                   and not r["scored"])
    out = {"commitments": sum(1 for r in sf if r["arm"] == "memory" and r["is_commitment"]),
           "resolved": len(commits), "open": pending, "resolved_unscored": unscored,
           "timeouts": sum(1 for c in commits if c["by_code"] and c["o"] == 0 and not c["kind"].endswith("market")),
           "brier": _mean(_brier(c["p"], c["o"]) for c in commits),
           "log_loss": _mean(_logloss(c["p"], c["o"]) for c in commits),
           "base_rate_brier": base_rate_brier(commits),
           "calibration": calibration(commits),
           "by_kind": {}}
    for k in sorted({c["kind"] for c in commits}):
        cs = [c for c in commits if c["kind"] == k]
        out["by_kind"][k] = {"n": len(cs), "brier": _mean(_brier(c["p"], c["o"]) for c in cs),
                             "share_true": _mean(c["o"] for c in cs)}

    # Market questions: the blind commitment against the price read after it, and the sighted review.
    m = []
    for c in commits:
        if c["kind"] != "prediction:market":
            continue
        pid = c["target"][1]
        price = _q(con, "SELECT mp.price FROM market_prices mp JOIN predictions p ON p.market_question_id ="
                        " mp.market_question_id WHERE p.id = ? ORDER BY mp.id LIMIT 1", pid) if _has(con, "market_prices") else []
        review = [r for r in sf if r["target_kind"] == "prediction" and r["target_id"] == pid and not r["blind"]]
        if price:
            m.append({"model": c["p"], "market": price[0][0], "review": review[0]["probability"] if review else None,
                      "o": c["o"]})
    out["market"] = {"n": len(m), "model_brier": _mean(_brier(x["model"], x["o"]) for x in m),
                     "market_brier": _mean(_brier(x["market"], x["o"]) for x in m),
                     "reviewed": sum(1 for x in m if x["review"] is not None),
                     "review_brier": _mean(_brier(x["review"], x["o"]) for x in m if x["review"] is not None),
                     "blind_brier_where_reviewed": _mean(_brier(x["model"], x["o"]) for x in m if x["review"] is not None)}

    # Gain from memory (8.7): paired over targets with a scored commitment in both arms.
    by_target = defaultdict(dict)
    for r in sf:
        if r["is_commitment"] and r["scored"] and r["outcome"] is not None:
            by_target[(r["target_kind"], r["target_id"])][r["arm"]] = r
    diffs = [_brier(a["no_memory"]["probability"], a["no_memory"]["outcome"])
             - _brier(a["memory"]["probability"], a["memory"]["outcome"])
             for a in by_target.values() if "memory" in a and "no_memory" in a]
    out["memory_gain"] = {"n": len(diffs), "mean_brier_gain": _mean(diffs), "ci95": bootstrap(diffs),
                          "note": "no_memory Brier minus memory Brier: positive means the memory helped"}

    # Revision quality: targets forecast more than once in the memory arm.
    seq = defaultdict(list)
    for r in sf:
        if r["arm"] == "memory":
            seq[(r["target_kind"], r["target_id"])].append(r)
    revised = [v for v in seq.values() if len(v) > 1]
    resolved_rev = [v for v in revised if v[0]["scored"] and v[0]["outcome"] is not None]
    out["revision"] = {"revised": len(revised), "resolved": len(resolved_rev),
                       "first_brier": _mean(_brier(v[0]["probability"], v[0]["outcome"]) for v in resolved_rev),
                       "last_brier": _mean(_brier(v[-1]["probability"], v[-1]["outcome"]) for v in resolved_rev),
                       "reversals": sum(1 for v in revised for a, b in zip(v, v[1:])
                                        if abs(b["probability"] - a["probability"]) > REVERSAL)}

    # Pattern against history (M3-9 writes pattern_uses): the chosen side was right when the forecast
    # put more than half on what happened.
    pu = _q(con, "SELECT u.chose, s.probability, s.outcome FROM pattern_uses u JOIN scored_forecasts s ON"
                 " s.id = u.forecast_id WHERE s.series_id = ? AND s.scored = 1 AND s.outcome IS NOT NULL", series_id)
    out["patterns"] = {"n": len(pu)}
    for side in ("pattern", "history"):
        rs = [r for r in pu if r["chose"] == side]
        out["patterns"][f"chose_{side}"] = {"n": len(rs), "right": sum(
            1 for r in rs if (r["probability"] > 0.5) == bool(r["outcome"]))}
    return out


# ------------------------------------------------------------ projections --
def projection(con: sqlite3.Connection) -> dict:
    def latest(kind):
        return {r[0]: r[1] for r in _q(con, "SELECT target_id, status FROM outcomes o WHERE target_kind = ? AND id ="
                                            " (SELECT MAX(id) FROM outcomes x WHERE x.target_kind = o.target_kind"
                                            " AND x.target_id = o.target_id)", kind)}
    xs = latest("expectation")
    st = defaultdict(int)
    for s in xs.values():
        st[s] += 1
    n = st["met"] + st["missed"] + st["expired"]
    dirs = {r[0] for r in _q(con, "SELECT id FROM predictions WHERE kind = 'direction'")}
    ds = defaultdict(int)
    for t, s in latest("prediction").items():
        if t in dirs:
            ds[s] += 1
    dn = ds["true"] + ds["false"]
    return {"expectations": {"open": _q(con, "SELECT COUNT(*) FROM expectations")[0][0] - len(xs)
                             + st["open"], "met": st["met"], "missed": st["missed"], "expired": st["expired"],
                             "withdrawn": st["withdrawn"], "n": n, "hit_rate": round(st["met"] / n, 4) if n else None},
            "directions": {"open": len(dirs) - dn - ds["void"], "true": ds["true"], "false": ds["false"], "n": dn,
                           "hit_rate": round(ds["true"] / dn, 4) if dn else None}}


def surprise(con: sqlite3.Connection) -> list[dict]:
    """Per week: marks on live, non-backfill events outside collection gaps, and the share not 'expected'."""
    w = defaultdict(lambda: [0, 0])
    for r in _q(con, "SELECT m.mark, m.recorded_at FROM surprise_marks m JOIN events e ON e.id = m.event_id"
                     " WHERE m.after_gap = 0 AND e.is_backfill = 0 AND e.retired_at IS NULL"):
        w[_week(r["recorded_at"])][0] += 1
        w[_week(r["recorded_at"])][1] += r["mark"] != "expected"
    return [{"week": k, "n": n, "surprises": s, "share": round(s / n, 4)} for k, (n, s) in sorted(w.items())]


# --------------------------------------------------------------- coverage --
def lead_time(con: sqlite3.Connection) -> dict:
    """Threads created by model runs: hours from creation to the first reference-outlet item among their
    events (positive: the thread existed before a reference outlet carried the story)."""
    rows = _q(con, "SELECT t.id, t.created_at, MIN(ri.fetched_at) first_ref FROM threads t"
                   " JOIN runs r ON r.id = t.run_id AND r.kind IN ('daily', 'weekly')"
                   " JOIN event_threads et ON et.thread_id = t.id AND et.invalidated_at IS NULL"
                   " JOIN event_sources es ON es.event_id = et.event_id JOIN raw_items ri ON ri.id = es.raw_item_id"
                   " JOIN sources s ON s.id = ri.source_id AND s.is_reference = 1"
                   " WHERE t.status = 'active' GROUP BY t.id ORDER BY t.id")
    per = [{"thread": r["id"], "lead_hours": round((datetime.fromisoformat(r["first_ref"])
                                                    - datetime.fromisoformat(r["created_at"])).total_seconds() / 3600, 1)}
           for r in rows]
    return {"n": len(per), "median_lead_hours": median([p["lead_hours"] for p in per]) if per else None,
            "threads": per}


def misses(con: sqlite3.Connection, ucon: sqlite3.Connection | None) -> dict:
    """Per week, reference-outlet items that back no event; the monthly audit (kind missed_story, target the
    raw item: 'wrong' = it should have been kept) scales the share; plus stories the user reported missing."""
    w = defaultdict(lambda: [0, 0])
    for r in _q(con, "SELECT ri.fetched_at, EXISTS (SELECT 1 FROM event_sources es WHERE es.raw_item_id = ri.id) used"
                     " FROM raw_items ri JOIN sources s ON s.id = ri.source_id WHERE s.is_reference = 1"):
        w[_week(r["fetched_at"])][0] += 1
        w[_week(r["fetched_at"])][1] += not r["used"]
    audited = {"right": 0, "wrong": 0}
    reported = 0
    if ucon is not None:
        latest = {}
        for r in ucon.execute("SELECT target_id, verdict FROM audits WHERE kind = 'missed_story' ORDER BY id"):
            latest[r[0]] = r[1]
        for v in latest.values():
            if v in audited:
                audited[v] += 1
        reported = ucon.execute("SELECT COUNT(*) FROM corrections WHERE target_type = 'missing'").fetchone()[0]
    judged = audited["right"] + audited["wrong"]
    factor = audited["wrong"] / judged if judged else None
    return {"weeks": [{"week": k, "reference_items": n, "unattached": u, "share": round(u / n, 4),
                       "adjusted_share": round(u / n * factor, 4) if factor is not None else None}
                      for k, (n, u) in sorted(w.items())],
            "audit": {**audited, "real_miss_share": round(factor, 4) if factor is not None else None},
            "reported_missing": reported}


def connection(con: sqlite3.Connection, ucon: sqlite3.Connection | None) -> dict:
    if ucon is None:
        return {}
    from . import audit
    rep = audit.report(con, ucon)
    rep.pop("suggested_corrections", None)
    rep["corrections"] = {r[0]: r[1] for r in ucon.execute(
        "SELECT target_type, COUNT(*) FROM corrections GROUP BY 1 ORDER BY 1")}
    return rep


# ------------------------------------------------------------------ board --
def board(con: sqlite3.Connection, ucon: sqlite3.Connection | None = None, *, series_id: int | None = None) -> dict:
    out = {"series": [], "projection": None, "surprise": [], "lead_time": None, "misses": None, "connection": None}
    if _has(con, "scored_forecasts"):
        rows = _q(con, "SELECT * FROM series" + (" WHERE id = ?" if series_id else "") + " ORDER BY id",
                  *((series_id,) if series_id else ()))
        for s in rows:
            out["series"].append({"id": s["id"], "judge_model": s["judge_model"],
                                  "prompt_versions": json.loads(s["prompt_versions"]), "started_at": s["started_at"],
                                  "ended_at": s["ended_at"],
                                  **series_scores(con, s["id"])})
        out["projection"] = projection(con)
        out["surprise"] = surprise(con)
    out["lead_time"] = lead_time(con)
    out["misses"] = misses(con, ucon)
    out["connection"] = connection(con, ucon)
    return out


def render(b: dict) -> str:
    L = ["== Scoreboard (computed by code; n beside every number)"]
    if not b["series"]:
        L.append("no series yet: nothing has been forecast")
    for s in b["series"]:
        L.append(f"\nseries {s['id']} · {s['judge_model']} · from {s['started_at'][:10]}"
                 + (f" to {s['ended_at'][:10]}" if s.get("ended_at") else ""))
        L.append(f"  commitments {s['commitments']}: resolved and scored {s['resolved']}, open {s['open']},"
                 f" resolved but not scored {s['resolved_unscored']} (timeouts among scored: {s['timeouts']})")
        if s["resolved"]:
            L.append(f"  Brier {s['brier']} (base rate so far {s['base_rate_brier']}); log loss {s['log_loss']}")
            L.append("  calibration: " + "; ".join(f"{c['bucket']} n={c['n']} p={c['mean_p']} true={c['share_true']}"
                                                  for c in s["calibration"]))
            L.append("  by kind: " + "; ".join(f"{k} n={v['n']} Brier {v['brier']}" for k, v in s["by_kind"].items()))
        m = s["market"]
        if m["n"]:
            L.append(f"  markets n={m['n']}: model {m['model_brier']}, market {m['market_brier']};"
                     f" reviewed {m['reviewed']}: blind {m['blind_brier_where_reviewed']} vs review {m['review_brier']}")
        g = s["memory_gain"]
        L.append(f"  gain from memory: n={g['n']}" + (f", mean {g['mean_brier_gain']}, 95% {g['ci95']}" if g["n"] else ""))
        r = s["revision"]
        L.append(f"  revisions: {r['revised']} targets revised, {r['resolved']} resolved"
                 + (f" (first {r['first_brier']} vs last {r['last_brier']})" if r["resolved"] else "")
                 + f"; reversals over {REVERSAL}: {r['reversals']}")
        if s["patterns"]["n"]:
            p = s["patterns"]
            L.append(f"  pattern vs history n={p['n']}: chose pattern {p['chose_pattern']['right']}/"
                     f"{p['chose_pattern']['n']} right, history {p['chose_history']['right']}/{p['chose_history']['n']}")
    if b["projection"]:
        x, d = b["projection"]["expectations"], b["projection"]["directions"]
        L.append(f"\nprojection: expectations met {x['met']}, missed {x['missed']}, expired {x['expired']}"
                 f" (n={x['n']}, hit rate {x['hit_rate']}); withdrawn {x['withdrawn']}, open {x['open']}")
        L.append(f"            directions true {d['true']}, false {d['false']} (n={d['n']}, hit rate {d['hit_rate']});"
                 f" open {d['open']}")
    if b["surprise"]:
        L.append("surprise share by week: " + "; ".join(f"{w['week']} {w['surprises']}/{w['n']}" for w in b["surprise"]))
    lt = b["lead_time"]
    L.append(f"lead time: n={lt['n']} threads, median {lt['median_lead_hours']} h"
             " (positive: the thread existed before a reference outlet carried it)")
    mi = b["misses"]
    if mi["weeks"]:
        last = mi["weeks"][-4:]
        L.append("reference items backing no event, last weeks: " + "; ".join(
            f"{w['week']} {w['unattached']}/{w['reference_items']}"
            + (f" (adjusted {w['adjusted_share']})" if w["adjusted_share"] is not None else "") for w in last))
    L.append(f"  missed-story audit: {mi['audit']['wrong']} real misses of {mi['audit']['wrong'] + mi['audit']['right']}"
             f" judged; stories you reported missing: {mi['reported_missing']}")
    c = b["connection"]
    if c:
        L.append(f"connection accuracy (your audits): links precision {c['links']['precision']}"
                 f" (n={c['links']['right'] + c['links']['wrong']}); spurious threads {c['threads']['spurious_share']}"
                 f" (n={c['threads']['right'] + c['threads']['spurious']}); hollow points"
                 f" {c['state_points']['hollow_share']} (n={c['state_points']['judged']}); corrections {c['corrections']}")
    return "\n".join(L)
