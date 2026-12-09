"""M3-5 expectations and surprise marks (plan 8.5 M3-5; contracts 8.10).

    seed      judge   each active thread with a state and no expectation yet: one to three
                      checkable next steps from prompts/expect.md, each given a probability by
                      prompts/forecast.md (memory arm); statement and probability are written together
    compare   judge   each new live event formally filed in a thread with open expectations, against
                      the thread version current when the event was first seen (invariant 8):
                      expected, beyond, against or unanticipated (prompts/compare.md). Anything but
                      expected is a surprise: it writes a `surprise` change and goes to the deep path
                      (M3-6), which records in mark_outcomes whether a new version followed.
    replay    judge   the same two steps on the state as it stood at a past date, against the events
                      first seen after it; nothing is written (a rubric check, never evidence)

The plan has `deep` write the first expectations; deep needs new events and is built in M3-6, so the
first ones come from `expect`, a scored prompt like `claims` (it writes statements, not probabilities).
Not part of `wp daily` until the user's M2-10 audit has passed; `wp expect` and `wp compare` run
the steps alone (dry runs unless --write), `wp compare --replay DATE` the replay.
"""
from __future__ import annotations

import logging
import os
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from . import cards, credibility, llm, structure
from .db import now
from .pipeline import Counts, llm_options
from .store import MAX_OPEN_EXPECTATIONS, SURPRISE_MARKS, InvariantError, Store

log = logging.getLogger("worldpulse.surprise")

EXPECT, COMPARE = "expect", "compare"
GAP_HOURS = 36


@dataclass(frozen=True)
class Config:
    lookback_days: float = 3      # compare: events first seen this recently
    min_due_days: int = 7
    max_due_days: int = 180
    max_threads: int = 40         # threads seeded or compared per run
    events_per_call: int = 8
    card_recent: int = 5
    headlines: int = 3
    summary_chars: int = 300
    workers: int = 3
    llm: dict = field(default_factory=dict)


def _ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def _q(ids) -> str:
    return ",".join(str(int(i)) for i in ids) or "NULL"


def _scratch(con, dry_run):
    return structure._scratch_copy(con) if dry_run else (con, None)


def _done(con, llm_con, scratch, mark):
    if scratch:
        structure._keep_calls(llm_con, con, mark)
        llm_con.close()
        os.unlink(scratch)


# ------------------------------------------------------------------- seed --
def check_expect(obj, v: dict) -> list[str]:
    if not isinstance(obj, dict) or not isinstance(obj.get("expectations"), list):
        return ['reply with {"expectations": [...]}']
    xs = obj["expectations"]
    p = [] if 1 <= len(xs) <= MAX_OPEN_EXPECTATIONS else [f"give one to {MAX_OPEN_EXPECTATIONS} expectations"]
    for i, x in enumerate(xs, 1):
        if not isinstance(x, dict):
            p.append(f"expectation {i} is not an object")
            continue
        for k in ("statement", "criteria"):
            if not isinstance(x.get(k), str) or not x[k].strip():
                p.append(f"expectation {i}: {k} must be a non-empty string")
        try:
            d = date.fromisoformat(x.get("due") or "")
            if not v["min_due"] <= d.isoformat() <= v["max_due"]:
                p.append(f"expectation {i}: due must be between {v['min_due']} and {v['max_due']}")
        except (TypeError, ValueError):
            p.append(f"expectation {i}: due must be YYYY-MM-DD")
    return p


def seed_pool(con: sqlite3.Connection, thread_ids=None) -> list[int]:
    """Active threads with a current state and no expectation ever written."""
    rows = con.execute(
        "SELECT th.id FROM threads th WHERE th.status = 'active' AND th.merged_into IS NULL"
        " AND EXISTS (SELECT 1 FROM thread_versions v WHERE v.thread_id = th.id AND v.superseded_at IS NULL)"
        " AND NOT EXISTS (SELECT 1 FROM expectations x WHERE x.thread_id = th.id) ORDER BY th.id").fetchall()
    ids = [r[0] for r in rows]
    return ids if thread_ids is None else [t for t in ids if t in set(thread_ids)]


def _expect_input(card: str, today: str, cfg: Config) -> dict:
    d = date.fromisoformat(today)
    return {"card": card, "today": today, "min_due": (d + timedelta(days=cfg.min_due_days)).isoformat(),
            "max_due": (d + timedelta(days=cfg.max_due_days)).isoformat()}


def seed(con: sqlite3.Connection, run_id: int | None, cfg: Config = Config(), counts=None, *, dry_run: bool = False,
         thread_ids=None, echo=print) -> list[dict]:
    """First expectations for threads that have none, with their probabilities. Counts: threads, capped,
    expectations, pending, write_failed, plus llm_*."""
    if not dry_run and run_id is None:
        raise ValueError("seeding needs a run unless dry_run")
    c = counts if isinstance(counts, Counts) else Counts()
    meter = c.metered()
    pool = seed_pool(con, thread_ids)
    chosen = pool[:cfg.max_threads]
    c["threads"] += len(chosen)
    c["capped"] += len(pool) - len(chosen)
    if not chosen:
        if isinstance(counts, dict):
            counts.update(c.out())
        return []
    today = now()[:10]
    cardtext = {t: cards.thread_card(con, t, recent=cfg.card_recent) for t in chosen}
    batch = [_expect_input(cardtext[t], today, cfg) for t in chosen]
    from . import record
    mem = record.Memory(con, run_id, dry_run=dry_run)
    mark = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
    llm_con, scratch = _scratch(con, dry_run)
    rid = None if dry_run else run_id
    try:
        answers = llm.complete_many(llm_con, rid, EXPECT, batch, check_expect, workers=cfg.workers, meter=meter,
                                    **llm_options(cfg, EXPECT))
        asks, shadows = [], []
        for t, a in zip(chosen, answers):
            if a is not None:
                sts = [{"id": f"exp:{t}.{i}", "statement": x["statement"], "criteria": x["criteria"], "due": x["due"]}
                       for i, x in enumerate(a["expectations"], 1)]
                memory = mem.block(t)
                asks.append((t, a, credibility.forecast_input(sts, cardtext[t], memory=memory,
                                                              patterns=mem.patterns(memory))))
                sh = record.shadow_input(mem, memory, sts, cardtext[t], "expectation")
                if sh:
                    shadows.append((t, sh))
        probs = llm.complete_many(llm_con, rid, credibility.FORECAST, [x for *_, x in asks] + [x for _, x in shadows],
                                  credibility.check_forecast, workers=cfg.workers, meter=meter,
                                  **llm_options(cfg, credibility.FORECAST)) if asks else []
        shadow = {t: record.shadow_probs(p) for (t, _), p in zip(shadows, probs[len(asks):])}
    finally:
        _done(con, llm_con, scratch, mark)
    store = Store(con)
    series = None if dry_run else store.ensure_series(run_id, llm.model_for(llm.load_prompt(credibility.FORECAST).tier),
                                                      credibility.scored_versions())
    out = []
    by_thread = {t: (a, p) for (t, a, _), p in zip(asks, probs)}
    for t in chosen:
        a, p = by_thread.get(t, (None, None))
        rec = {"thread": t, "expectations": []}
        out.append(rec)
        if a is None or p is None:
            c["pending"] += 1
            continue
        pr = {f["id"]: f for f in p["forecasts"]}
        rec["expectations"] = [{**x, "probability": pr[f"exp:{t}.{i}"]["probability"],
                                "rationale": pr[f"exp:{t}.{i}"]["rationale"]} for i, x in enumerate(a["expectations"], 1)]
        if dry_run:
            echo(f"T{t}: " + "\n    ".join(f"{x['statement']} (due {x['due']}; p {x['probability']:.2f})"
                                           f"\n      criteria: {x['criteria']}" for x in rec["expectations"]))
            c["expectations"] += len(rec["expectations"])
            continue
        try:
            with store.tx():
                fids = {}
                for i, x in enumerate(rec["expectations"], 1):
                    xid = store.add_expectation(run_id, t, x["statement"], x["due"], x["criteria"])
                    fids[f"exp:{t}.{i}"] = store.add_forecast(run_id, "expectation", xid, x["probability"],
                                                              series_id=series, arm="memory", rationale=x["rationale"])
                    sp = shadow.get(t, {}).get(f"exp:{t}.{i}")
                    if sp:
                        store.add_forecast(run_id, "expectation", xid, sp[0], series_id=series, arm="no_memory",
                                           rationale=sp[1])
                record.record_use(store, run_id, p, fids)
            c["expectations"] += len(rec["expectations"])
        except InvariantError as err:
            c["write_failed"] += 1
            log.warning("expect: thread %d not written (%s)", t, err)
    if isinstance(counts, dict):
        counts.update(c.out())
    return out


# ---------------------------------------------------------------- compare --
def gap_runs(con: sqlite3.Connection) -> set[int]:
    """Runs that closed a collection gap: recorded since M3-1, and computed from earlier daily runs."""
    out = {r[0] for r in con.execute("SELECT run_id FROM collection_gaps")}
    prev = None
    for r in con.execute("SELECT id, started_at FROM runs WHERE kind = 'daily' ORDER BY started_at"):
        t = datetime.fromisoformat(r["started_at"])
        if prev is not None and (t - prev).total_seconds() > GAP_HOURS * 3600:
            out.add(r["id"])
        prev = t
    return out


def compare_pool(con: sqlite3.Connection, cfg: Config = Config(), *, since: str | None = None,
                 until: str | None = None, thread_ids=None) -> dict[tuple[int, int], list[int]]:
    """{(thread, version compared against): [new event ids]}: live events formally filed in a thread with
    open expectations, first seen since `since`, not yet marked, grouped by the version current when
    each was first seen."""
    st = Store(con)
    since = since or _ago(cfg.lookback_days)
    threads = sorted({x["thread_id"] for x in con.execute("SELECT DISTINCT thread_id FROM expectations")
                      if st.open_expectations(x["thread_id"])})
    if thread_ids is not None:
        threads = [t for t in threads if t in set(thread_ids)]
    out: dict[tuple[int, int], list[int]] = {}
    for t in threads:
        rows = con.execute(
            "SELECT e.id, e.first_seen_at FROM event_threads et JOIN events e ON e.id = et.event_id"
            " WHERE et.thread_id = ? AND et.kind = 'formal' AND et.invalidated_at IS NULL AND e.retired_at IS NULL"
            " AND e.is_backfill = 0 AND e.first_seen_at >= ? AND (? IS NULL OR e.first_seen_at <= ?)"
            " AND NOT EXISTS (SELECT 1 FROM surprise_marks m WHERE m.event_id = e.id AND m.thread_id = et.thread_id)"
            " ORDER BY e.first_seen_at, e.id", (t, since, until, until)).fetchall()
        for r in rows:
            v = st.version_at(t, r["first_seen_at"])
            if v is not None:
                out.setdefault((t, v["id"]), []).append(r["id"])
    return out


def _events_text(con, event_ids, cfg: Config) -> str:
    rows = {r["id"]: r for r in con.execute(f"SELECT * FROM events WHERE id IN ({_q(event_ids)})")}
    heads = cards.headlines(con, event_ids, limit=cfg.headlines, summary_chars=cfg.summary_chars, site=True)
    out = []
    for e in event_ids:
        r = rows[e]
        out.append(f"[#{e}] {r['occurred_at'][:10]} {r['status']}: {r['title']}")
        out += ["    source: " + h for h in heads[e]]
    return "\n".join(out)


def expectations_text(xs: list[dict]) -> str:
    return "\n".join(f"[{x['id']}] {x['statement']}\n    due: {x['due']}; criteria: {x['criteria']}" for x in xs) \
        or "(none)"


def compare_input(con, thread_id: int, version_id: int, event_ids: list[int], xs: list[dict], cfg: Config,
                  as_of: str | None = None) -> dict:
    card = cards.thread_card(con, thread_id, recent=cfg.card_recent, exclude_events=event_ids, as_of=as_of,
                             version_id=version_id)
    return {"card": card, "expectations": expectations_text(xs), "events": _events_text(con, event_ids, cfg),
            "_events": list(event_ids), "_exps": {int(x["id"]) for x in xs}}


def check_compare(obj, v: dict) -> list[str]:
    if not isinstance(obj, dict) or not isinstance(obj.get("marks"), list):
        return ['reply with {"marks": [...]}']
    p, seen = [], []
    for m in obj["marks"]:
        if not isinstance(m, dict):
            p.append("each mark is an object")
            continue
        e, mk, x = m.get("event"), m.get("mark"), m.get("expectation")
        seen.append(e)
        if mk not in SURPRISE_MARKS:
            p.append(f"event {e}: mark must be one of {sorted(SURPRISE_MARKS)}")
        if mk in ("against", "beyond") and x not in v["_exps"]:
            p.append(f"event {e}: a mark of {mk!r} names one of the open expectations {sorted(v['_exps'])}")
        if mk == "unanticipated" and x is not None:
            p.append(f"event {e}: an unanticipated event names no expectation")
        if mk == "expected" and x is not None and x not in v["_exps"]:
            p.append(f"event {e}: expectation {x} is not one of {sorted(v['_exps'])}")
        if not isinstance(m.get("reason"), str) or not m["reason"].strip():
            p.append(f"event {e}: reason must be a non-empty string")
    if sorted(seen, key=str) != sorted(v["_events"], key=str):
        p.append(f"give exactly one mark for each of the events {v['_events']}")
    return p


def _chunks(xs, n):
    return [xs[i:i + n] for i in range(0, len(xs), n)]


def compare(con: sqlite3.Connection, run_id: int | None, cfg: Config = Config(), counts=None, *,
            dry_run: bool = False, thread_ids=None, echo=print) -> list[dict]:
    """Marks for new events on threads with open expectations. Counts: groups, events, expected, beyond,
    against, unanticipated, after_gap, pending, write_failed, plus llm_*."""
    if not dry_run and run_id is None:
        raise ValueError("compare needs a run unless dry_run")
    c = counts if isinstance(counts, Counts) else Counts()
    meter = c.metered()
    store = Store(con)
    pool = compare_pool(con, cfg, thread_ids=thread_ids)
    keys = sorted(pool)[:cfg.max_threads * 2]
    c["capped"] += len(pool) - len(keys)
    batch = []
    for t, v in keys:
        ev_seen = {r[0]: r[1] for r in con.execute(f"SELECT id, first_seen_at FROM events WHERE id IN ({_q(pool[(t, v)])})")}
        for part in _chunks(pool[(t, v)], cfg.events_per_call):
            first = min(ev_seen[e] for e in part)
            xs = [{"id": x["id"], "statement": x["statement"], "due": x["due"], "criteria": x["criteria"]}
                  for x in store.open_expectations(t) if x["recorded_at"] < first]
            if xs:
                batch.append({**compare_input(con, t, v, part, xs, cfg), "_thread": t, "_version": v})
    c["groups"] += len(batch)
    c["events"] += sum(len(b["_events"]) for b in batch)
    results = []
    if batch:
        mark = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
        llm_con, scratch = _scratch(con, dry_run)
        try:
            results = llm.complete_many(llm_con, None if dry_run else run_id, COMPARE, batch, check_compare,
                                        workers=cfg.workers, meter=meter, **llm_options(cfg, COMPARE))
        finally:
            _done(con, llm_con, scratch, mark)
    gaps = gap_runs(con)
    ev_run = {r[0]: r[1] for r in con.execute(
        f"SELECT id, run_id FROM events WHERE id IN ({_q([e for b in batch for e in b['_events']])})")}
    series = None if dry_run or not batch else store.ensure_series(
        run_id, llm.model_for(llm.load_prompt(COMPARE).tier), credibility.scored_versions())
    out = []
    for b, res in zip(batch, results):
        if res is None:
            c["pending"] += len(b["_events"])
            continue
        for m in res["marks"]:
            gap = ev_run.get(m["event"]) in gaps
            rec = {"thread": b["_thread"], "version": b["_version"], **m, "after_gap": gap}
            out.append(rec)
            c[m["mark"]] += 1
            c["after_gap"] += gap
            if dry_run:
                echo(f"T{rec['thread']} #{m['event']}: {m['mark']}"
                     + (f" (exp {m['expectation']})" if m["expectation"] else "") + f": {m['reason']}")
                continue
            try:
                store.add_surprise_mark(run_id, m["event"], b["_thread"], m["mark"], m["reason"], series_id=series,
                                        expectation_id=m["expectation"], after_gap=gap, version_id=b["_version"])
            except InvariantError as err:
                c["write_failed"] += 1
                log.warning("compare: event %d on thread %d not written (%s)", m["event"], b["_thread"], err)
    if isinstance(counts, dict):
        counts.update(c.out())
    return out


# ----------------------------------------------------------------- replay --
def replay(con: sqlite3.Connection, start: str, end: str | None = None, cfg: Config = Config(), *,
           thread_ids=None, echo=print) -> dict:
    """The state as it stood at `start`: seed expectations from each active thread's version current
    then (cards as of that date), and mark the events first seen after it. Writes nothing; the calls
    are kept in the cache like any dry run. Returns the counts and the marks."""
    st = Store(con)
    c = Counts()
    meter = c.metered()
    threads = [r[0] for r in con.execute("SELECT id FROM threads WHERE status = 'active' AND merged_into IS NULL"
                                         " ORDER BY id")]
    if thread_ids is not None:
        threads = [t for t in threads if t in set(thread_ids)]
    plan = []
    for t in threads:
        v = st.version_at(t, start)
        if v is None:
            continue
        evs = [r[0] for r in con.execute(
            "SELECT e.id FROM event_threads et JOIN events e ON e.id = et.event_id WHERE et.thread_id = ?"
            " AND et.kind = 'formal' AND et.invalidated_at IS NULL AND e.retired_at IS NULL AND e.is_backfill = 0"
            " AND e.first_seen_at > ? AND (? IS NULL OR e.first_seen_at <= ?) ORDER BY e.first_seen_at, e.id",
            (t, start, end, end))]
        card = cards.thread_card(con, t, recent=cfg.card_recent, as_of=start, version_id=v["id"])
        plan.append((t, v["id"], card, evs))
    c["threads"] += len(plan)
    mark = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
    llm_con, scratch = _scratch(con, True)
    marks = []
    try:
        seeds = llm.complete_many(llm_con, None, EXPECT, [_expect_input(card, start[:10], cfg) for _, _, card, _ in plan],
                                  check_expect, workers=cfg.workers, meter=meter, **llm_options(cfg, EXPECT))
        batch = []
        for (t, v, card, evs), s in zip(plan, seeds):
            if s is None:
                c["seed_failed"] += 1
                continue
            xs = [{"id": i, **x} for i, x in enumerate(s["expectations"], 1)]
            echo(f"T{t} at {start[:10]}: " + " | ".join(f"[{x['id']}] {x['statement']} (due {x['due']})" for x in xs))
            for part in _chunks(evs, cfg.events_per_call):
                batch.append({"card": card, "expectations": expectations_text(xs),
                              "events": _events_text(con, part, cfg), "_events": part, "_exps": {x["id"] for x in xs},
                              "_thread": t})
        c["events"] += sum(len(b["_events"]) for b in batch)
        res = llm.complete_many(llm_con, None, COMPARE, batch, check_compare, workers=cfg.workers, meter=meter,
                                **llm_options(cfg, COMPARE)) if batch else []
    finally:
        _done(con, llm_con, scratch, mark)
    gaps = gap_runs(con)
    ev_run = {r[0]: r[1] for r in con.execute("SELECT id, run_id FROM events")}
    for b, r in zip(batch, res):
        if r is None:
            c["pending"] += len(b["_events"])
            continue
        for m in r["marks"]:
            gap = ev_run.get(m["event"]) in gaps
            marks.append({"thread": b["_thread"], **m, "after_gap": gap})
            c[m["mark"]] += 1
            c["after_gap"] += gap
            echo(f"  T{b['_thread']} #{m['event']}{' (after gap)' if gap else ''}: {m['mark']}"
                 + (f" (exp {m['expectation']})" if m["expectation"] else "") + f": {m['reason']}")
    total = sum(c[k] for k in SURPRISE_MARKS)
    surprises = total - c["expected"]
    out = c.out()
    out["surprise_share"] = round(surprises / total, 3) if total else None
    clean = [m for m in marks if not m["after_gap"]]
    out["surprise_share_without_gap"] = (round(sum(m["mark"] != "expected" for m in clean) / len(clean), 3)
                                         if clean else None)
    out["by_mark"] = dict(Counter(m["mark"] for m in marks))
    return {"counts": out, "marks": marks}


def run_compare(con: sqlite3.Connection, run_id: int, cfg: Config = Config()) -> dict:
    store = Store(con)
    c = Counts()
    store.stage_start(run_id, "compare")
    compare(con, run_id, cfg, c)
    store.stage_end(run_id, "compare", c.out())
    return c.out()


def run_seed(con: sqlite3.Connection, run_id: int, cfg: Config = Config()) -> dict:
    store = Store(con)
    c = Counts()
    store.stage_start(run_id, "expect")
    seed(con, run_id, cfg, c)
    store.stage_end(run_id, "expect", c.out())
    return c.out()
