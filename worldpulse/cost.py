"""Read-only cost report built from llm_calls, run_stages and runs (plan 5.2).

`report(con, ...)` returns plain data; `render(report)` returns text for the CLI.
Nothing here calls a model or writes to a database.

What is and is not recorded (as of migration 001):
- cache hits are not recorded: a cached answer reuses an old llm_calls row and
  writes no new one, so `cache_hits` is None everywhere;
- calls made outside a pipeline run have run_id NULL (probes, eval, gold work).
  They count in every total but cannot be tied to a run's item or event counts,
  so per-unit figures use only calls that belong to a run with a recorded count.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta

# (unit label, stage in run_stages / runs.note, key in its counts, prompt_name restriction or None)
UNITS = [
    ("per_item_triaged", "triage", "triaged", "triage"),
    ("per_event_created", "apply", "events_created", None),
]


def _table_exists(con, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _columns(con, table: str) -> set[str]:
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def _dicts(con, sql, args=()):
    cur = con.execute(sql, args)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def _period(con, days, since):
    """Return (since_day, last_day) as ISO dates, or (None, None) when there are no calls."""
    last = con.execute("SELECT MAX(substr(created_at,1,10)) FROM llm_calls").fetchone()[0]
    if last is None:
        return None, None
    if since:
        return since[:10], last
    if days is None:
        return None, last
    return (date.fromisoformat(last) - timedelta(days=max(days, 1) - 1)).isoformat(), last


def _run_counts(con) -> dict[int, dict[str, dict]]:
    """{run_id: {stage: counts}} from run_stages, falling back to a JSON runs.note."""
    out: dict[int, dict[str, dict]] = {}
    for run_id, note in con.execute("SELECT id, note FROM runs"):
        try:
            obj = json.loads(note) if note else None
        except (ValueError, TypeError):
            obj = None
        if isinstance(obj, dict):
            out[run_id] = {k: v for k, v in obj.items() if isinstance(v, dict)}
    if _table_exists(con, "run_stages"):
        for run_id, stage, counts in con.execute("SELECT run_id, stage, counts FROM run_stages"):
            try:
                c = json.loads(counts) if counts else None
            except (ValueError, TypeError):
                c = None
            if isinstance(c, dict) and c:
                out.setdefault(run_id, {})[stage] = c
    return out


def _agg(rows: list[dict]) -> dict:
    return {"calls": sum(r["calls"] for r in rows), "failed": sum(r["failed"] for r in rows),
            "input_tokens": sum(r["input_tokens"] for r in rows), "output_tokens": sum(r["output_tokens"] for r in rows),
            "model_seconds": round(sum(r["model_seconds"] for r in rows), 1),
            "cost_usd": round(sum(r["cost_usd"] for r in rows), 4)}


def report(con: sqlite3.Connection, *, days: int | None = 14, since: str | None = None,
           budget_tokens: int | None = None) -> dict:
    first, last = _period(con, days, since)
    out: dict = {"period": {"since": first, "until": last, "days_with_calls": 0},
                 "cache_hits": None,
                 "cache_hits_note": "not recorded: a cache hit reuses an old llm_calls row and writes none",
                 "has_variant": "variant" in _columns(con, "llm_calls"),
                 "rows": [], "by_stage": [], "by_day": [], "totals": _agg([]), "per_day_average": None,
                 "budget": None, "units": [], "funnel": {"available": False,
                 "note": "not available yet (table assignment_judgments does not exist)"}}
    if _table_exists(con, "assignment_judgments"):
        n = con.execute("SELECT COUNT(*) FROM assignment_judgments").fetchone()[0]
        out["funnel"] = {"available": True, "assignment_judgments": n,
                         "note": "table exists; funnel levels are not computed by this version"}
    if last is None:
        return out

    var = "COALESCE(variant,'')" if out["has_variant"] else "''"
    where, args = ("WHERE substr(created_at,1,10) >= ?", [first]) if first else ("", [])
    rows = _dicts(con,
        f"SELECT substr(created_at,1,10) day, CASE WHEN run_id IS NULL THEN 'outside a run' ELSE 'run' END scope,"
        f" prompt_name stage, tier, model, {var} variant, COUNT(*) calls,"
        f" SUM(CASE WHEN ok=1 THEN 0 ELSE 1 END) failed, SUM(COALESCE(input_tokens,0)) input_tokens,"
        f" SUM(COALESCE(output_tokens,0)) output_tokens, SUM(COALESCE(duration_ms,0))/1000.0 model_seconds,"
        f" SUM(COALESCE(cost_usd,0)) cost_usd FROM llm_calls {where}"
        f" GROUP BY day, scope, stage, tier, model, variant ORDER BY day, scope, stage, tier, model, variant", args)
    for r in rows:
        r["model_seconds"] = round(r["model_seconds"], 1)
        r["cost_usd"] = round(r["cost_usd"], 6)
        r["cache_hits"] = None
    out["rows"] = rows
    out["totals"] = _agg(rows)
    t = out["totals"]
    t["tokens"] = t["input_tokens"] + t["output_tokens"]

    def group(keys):
        acc: dict = {}
        for r in rows:
            acc.setdefault(tuple(r[k] for k in keys), []).append(r)
        return [{**dict(zip(keys, k)), **_agg(v)} for k, v in acc.items()]
    out["by_stage"] = group(["stage"])
    out["by_day"] = group(["day"])
    # Calls that belong to a pipeline run are what a daily budget is about. Replays, probes and
    # gold-set work are logged with no run and would swamp it.
    in_runs = {d["day"]: d["input_tokens"] + d["output_tokens"]
               for d in group(["day", "scope"]) if d["scope"] == "run"}
    for d in out["by_day"]:
        d["tokens"] = d["input_tokens"] + d["output_tokens"]
        d["run_tokens"] = in_runs.get(d["day"], 0)
    n_days = len(out["by_day"])
    out["period"]["days_with_calls"] = n_days
    out["per_day_average"] = {"tokens": round(t["tokens"] / n_days), "cost_usd": round(t["cost_usd"] / n_days, 4),
                              "model_seconds": round(t["model_seconds"] / n_days, 1)}
    run_days = [d for d in out["by_day"] if d["run_tokens"]]
    out["per_day_average"]["run_tokens"] = round(sum(d["run_tokens"] for d in run_days) / len(run_days)) if run_days else 0
    if budget_tokens:
        over = [d["day"] for d in out["by_day"] if d["run_tokens"] > budget_tokens]
        out["budget"] = {"daily_tokens": budget_tokens, "counts": "calls inside pipeline runs only",
                         "average_share": round(out["per_day_average"]["run_tokens"] / budget_tokens, 3),
                         "days_over": over, "within": not over}

    # Per-unit figures: calls of runs whose stage counts are recorded; day = the run's start day.
    counts = _run_counts(con)
    run_day = {r[0]: (r[1] or "")[:10] for r in con.execute("SELECT id, started_at FROM runs")}
    # Cache hits: each model stage writes llm_cache_hits into its run_stages counts (from 2026-11-16).
    # A stage row without the key predates that and means "not recorded", not zero.
    hits = [c["llm_cache_hits"] for run_id, stages in counts.items()
            if run_day.get(run_id) and (not first or run_day[run_id] >= first) and run_day[run_id] <= last
            for c in stages.values() if isinstance(c.get("llm_cache_hits"), int)]
    if hits:
        out["cache_hits"] = sum(hits)
        out["cache_hits_note"] = f"{sum(hits)} in {len(hits)} stage run(s) that recorded them; earlier runs did not"
    call_rows = _dicts(con,
        f"SELECT run_id, prompt_name, SUM(COALESCE(input_tokens,0)) tin, SUM(COALESCE(output_tokens,0)) tout,"
        f" SUM(COALESCE(cost_usd,0)) cost FROM llm_calls {where}"
        f"{' AND' if where else ' WHERE'} run_id IS NOT NULL GROUP BY run_id, prompt_name", args)
    for label, stage, key, prompt in UNITS:
        per_day: dict[str, dict] = {}
        for run_id, stages in counts.items():
            n = (stages.get(stage) or {}).get(key)
            day = run_day.get(run_id, "")
            if not isinstance(n, (int, float)) or not day or (first and day < first) or day > last:
                continue
            calls = [c for c in call_rows if c["run_id"] == run_id and (prompt is None or c["prompt_name"] == prompt)]
            if not calls:  # counts without attributable calls (e.g. replay calls carry no run_id): do not pretend zero cost
                continue
            d = per_day.setdefault(day, {"units": 0, "tokens": 0, "cost_usd": 0.0})
            d["units"] += n
            d["tokens"] += sum(c["tin"] + c["tout"] for c in calls)
            d["cost_usd"] += sum(c["cost"] for c in calls)

        def fin(d):
            u = d["units"]
            return {**d, "cost_usd": round(d["cost_usd"], 6),
                    "cost_per_unit": round(d["cost_usd"] / u, 6) if u else None,
                    "tokens_per_unit": round(d["tokens"] / u, 1) if u else None}
        tot = {"units": sum(d["units"] for d in per_day.values()), "tokens": sum(d["tokens"] for d in per_day.values()),
               "cost_usd": sum(d["cost_usd"] for d in per_day.values())}
        out["units"].append({"unit": label, "counts_from": f"{stage}.{key}" + (f", calls of prompt {prompt}" if prompt else ", all calls of those runs"),
                             "by_day": [{"day": k, **fin(v)} for k, v in sorted(per_day.items())], "total": fin(tot)})
    return out


def _fmt(v, nd=None):
    if v is None:
        return "-"
    if nd is not None and isinstance(v, float):
        return f"{v:.{nd}f}"
    return v


def render(rep: dict) -> str:
    import contextlib
    import io

    from .cli import _table

    def tbl(rows, cols):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            _table(rows, cols)
        return buf.getvalue().rstrip("\n")

    p = rep["period"]
    if p["until"] is None:
        return "== Cost\nno model calls recorded"
    L = [f"== Cost, {p['since'] or 'start'} to {p['until']} ({p['days_with_calls']} day(s) with calls)",
         "list-price dollars as reported by the CLI; the subscription is not billed per call.",
         f"cache hits: {rep['cache_hits_note']}"]
    show = [{**r, "cost_usd": f"{r['cost_usd']:.4f}", "cache_hits": "-"} for r in rep["rows"]]
    cols = ["day", "scope", "stage", "tier", "model"] + (["variant"] if rep["has_variant"] else []) + [
        "calls", "failed", "cache_hits", "input_tokens", "output_tokens", "model_seconds", "cost_usd"]
    L += ["", "== Per day, stage and tier", tbl(show, cols)]
    L += ["", "== Per stage", tbl([{**s, "cost_usd": f"{s['cost_usd']:.4f}"} for s in rep["by_stage"]],
                                 ["stage", "calls", "failed", "input_tokens", "output_tokens", "model_seconds", "cost_usd"])]
    L += ["", "== Per day", tbl([{**d, "cost_usd": f"{d['cost_usd']:.4f}"} for d in rep["by_day"]],
                              ["day", "calls", "failed", "tokens", "run_tokens", "model_seconds", "cost_usd"])]
    L += ["", "== Per unit of output (calls of runs with recorded counts; '-' = not recorded)"]
    for u in rep["units"]:
        rows = [{"day": d["day"], "units": d["units"], "tokens": d["tokens"], "cost_usd": f"{d['cost_usd']:.4f}",
                 "tokens/unit": _fmt(d["tokens_per_unit"]), "cost/unit": _fmt(d["cost_per_unit"])} for d in u["by_day"]]
        t = u["total"]
        rows.append({"day": "total", "units": t["units"], "tokens": t["tokens"], "cost_usd": f"{t['cost_usd']:.4f}",
                     "tokens/unit": _fmt(t["tokens_per_unit"]), "cost/unit": _fmt(t["cost_per_unit"])})
        L += [f"{u['unit']} (from {u['counts_from']})", tbl(rows, ["day", "units", "tokens", "cost_usd", "tokens/unit", "cost/unit"])]
        if len(rows) == 1:
            L[-1] = L[-1] + "\n(no counts recorded for this unit in the period)"
    t = rep["totals"]
    a = rep["per_day_average"]
    L += ["", "== Totals",
          f"calls {t['calls']} ({t['failed']} failed); tokens {t['tokens']} in {t['input_tokens']} / out {t['output_tokens']};"
          f" model seconds {t['model_seconds']}; list price ${t['cost_usd']:.4f}",
          f"per day average: {a['tokens']} tokens, {a['model_seconds']} model seconds, ${a['cost_usd']:.4f}"]
    b = rep["budget"]
    if b:
        L.append(f"budget {b['daily_tokens']} tokens/day, pipeline runs only: average run day is {b['average_share']:.0%} of it; "
                 + ("no day over budget" if b["within"] else f"over budget on {', '.join(b['days_over'])}"))
    else:
        L.append("budget: none given")
    f = rep["funnel"]
    L += ["", "== Funnel (plan 5.2)", f["note"]]
    return "\n".join(L)
