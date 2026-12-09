"""M3-7 directions (plan 8.5): weekly, the synthesis tier may state a direction forming across a topic's
threads, beyond any one thread's next step. Each is a prediction with a due date and criteria, given its
probability by `forecast` in the same transaction. The blind resolver settles it from later events of the
topic (`resolve.py`); one not shown true by its due date is false, by code.
"""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from . import cards, credibility, llm
from .db import now
from .pipeline import Counts, llm_options
from .store import InvariantError, Store
from .surprise import _done, _scratch

log = logging.getLogger("worldpulse.directions")

PROMPT = "directions"


@dataclass(frozen=True)
class Config:
    window_days: int = 7          # a topic is considered when its threads gained events this recently
    min_events: int = 3           # ... at least this many, in at least min_threads threads
    min_threads: int = 2
    max_cards: int = 6            # the topic's most active threads
    card_recent: int = 3
    max_new: int = 2              # per topic per week
    max_open: int = 3             # per topic
    min_due_days: int = 30
    max_due_days: int = 180
    workers: int = 2
    llm: dict = field(default_factory=dict)


def open_directions(con: sqlite3.Connection, topic_id: int | None = None) -> list[sqlite3.Row]:
    st = Store(con)
    rows = con.execute("SELECT * FROM predictions WHERE kind = 'direction'"
                       + (" AND topic_id = ?" if topic_id is not None else "") + " ORDER BY id",
                       (() if topic_id is None else (topic_id,))).fetchall()
    return [r for r in rows if st.target_status("prediction", r["id"]) == "open"]


def topics(con: sqlite3.Connection, cfg: Config = Config()) -> list[dict]:
    """Topics whose active threads gained enough events in the window, most active first: {topic, name, threads}."""
    since = (datetime.now(timezone.utc) - timedelta(days=cfg.window_days)).isoformat(timespec="seconds")
    rows = con.execute(
        "SELECT t.topic_id, et.thread_id, COUNT(DISTINCT e.id) n FROM event_threads et"
        " JOIN threads t ON t.id = et.thread_id JOIN events e ON e.id = et.event_id"
        " WHERE et.invalidated_at IS NULL AND t.status = 'active' AND e.retired_at IS NULL AND e.is_backfill = 0"
        " AND e.first_seen_at >= ? GROUP BY 1, 2", (since,)).fetchall()
    by: dict[int, list] = {}
    for r in rows:
        by.setdefault(r["topic_id"], []).append((r["n"], r["thread_id"]))
    names = {r[0]: r[1] for r in con.execute("SELECT id, name FROM topics")}
    out = []
    for tp, ths in by.items():
        if sum(n for n, _ in ths) < cfg.min_events or len(ths) < cfg.min_threads:
            continue
        if len(open_directions(con, tp)) >= cfg.max_open:
            continue
        ths.sort(key=lambda x: (-x[0], x[1]))
        out.append({"topic": tp, "name": names.get(tp, str(tp)), "events": sum(n for n, _ in ths),
                    "threads": [t for _, t in ths[:cfg.max_cards]]})
    out.sort(key=lambda d: (-d["events"], d["topic"]))
    return out


def directions_input(con, d: dict, cfg: Config) -> dict:
    st = Store(con)
    today = date.fromisoformat(now()[:10])
    exps = [f"- [T{t}] {x['statement']} (due {x['due']})" for t in d["threads"] for x in st.open_expectations(t)]
    opens = [f"- {r['statement']} (due {r['due']})" for r in open_directions(con, d["topic"])]
    events = set()
    for t in d["threads"]:
        events |= st.thread_event_ids(t)
    by_event = {}
    for r in con.execute("SELECT event_id, thread_id FROM event_threads WHERE invalidated_at IS NULL AND thread_id IN"
                         f" ({','.join(str(int(t)) for t in d['threads'])})"):
        by_event.setdefault(r[0], set()).add(r[1])
    return {"today": today.isoformat(), "topic": d["name"],
            "open_directions": "\n".join(opens) or "(none)", "expectations": "\n".join(exps) or "(none)",
            "cards": "\n\n".join(cards.thread_card(con, t, recent=cfg.card_recent) for t in d["threads"]),
            "min_due": (today + timedelta(days=cfg.min_due_days)).isoformat(),
            "max_due": (today + timedelta(days=cfg.max_due_days)).isoformat(),
            "_room": min(cfg.max_new, cfg.max_open - len(opens)), "_by_event": by_event, "_topic": d["topic"]}


def check_directions(obj, v: dict) -> list[str]:
    if not isinstance(obj, dict) or not isinstance(obj.get("directions"), list):
        return ['reply with {"directions": [...]}']
    xs = obj["directions"]
    p = []
    if len(xs) > v["_room"]:
        p.append(f"at most {v['_room']} direction(s) here")
    for i, x in enumerate(xs):
        if not isinstance(x, dict):
            p.append(f"directions[{i}] is an object")
            continue
        for k in ("statement", "criteria"):
            if not isinstance(x.get(k), str) or not x[k].strip():
                p.append(f"directions[{i}]: {k} must be a non-empty string")
        try:
            due = date.fromisoformat(x.get("due") or "").isoformat()
            if not v["min_due"] <= due <= v["max_due"]:
                p.append(f"directions[{i}]: due must be between {v['min_due']} and {v['max_due']}")
        except (TypeError, ValueError):
            p.append(f"directions[{i}]: due must be YYYY-MM-DD")
        cites = x.get("cites")
        if not isinstance(cites, list) or not all(isinstance(e, int) and not isinstance(e, bool) for e in cites):
            p.append(f"directions[{i}]: cites must be a list of event numbers")
            continue
        unknown = [e for e in cites if e not in v["_by_event"]]
        if unknown:
            p.append(f"directions[{i}]: {unknown} are not events on these cards")
        threads = set().union(*(v["_by_event"].get(e, set()) for e in cites)) if cites else set()
        if len(threads) < 2:
            p.append(f"directions[{i}]: cite events of at least two threads")
    return p


def run(con: sqlite3.Connection, run_id: int | None, cfg: Config = Config(), counts=None, *, dry_run: bool = False,
        topic_ids=None, echo=print) -> list[dict]:
    """Counts: topics, directions, pending, write_failed, plus llm_*."""
    if not dry_run and run_id is None:
        raise ValueError("the directions stage needs a run unless dry_run")
    c = counts if isinstance(counts, Counts) else Counts()
    meter = c.metered()
    store = Store(con)
    chosen = [d for d in topics(con, cfg) if topic_ids is None or d["topic"] in set(topic_ids)]
    c["topics"] += len(chosen)
    if not chosen:
        if isinstance(counts, dict):
            counts.update(c.out())
        return []
    batch = [directions_input(con, d, cfg) for d in chosen]
    from . import record
    mem = record.Memory(con, run_id, dry_run=dry_run)
    mark = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
    llm_con, scratch = _scratch(con, dry_run)
    rid = None if dry_run else run_id
    try:
        answers = llm.complete_many(llm_con, rid, PROMPT, batch, check_directions, workers=cfg.workers, meter=meter,
                                    **llm_options(cfg, PROMPT))
        asks, shadows = [], []
        for d, b, a in zip(chosen, batch, answers):
            if a and a["directions"]:
                sts = [{"id": f"dir:{d['topic']}.{i}", "statement": x["statement"], "criteria": x["criteria"],
                        "due": x["due"]} for i, x in enumerate(a["directions"], 1)]
                memory = mem.block(topic=d["topic"])
                asks.append((d, a, credibility.forecast_input(sts, b["cards"], memory=memory,
                                                              patterns=mem.patterns(memory))))
                sh = record.shadow_input(mem, memory, sts, b["cards"], "direction")
                if sh:
                    shadows.append((d["topic"], sh))
        probs = llm.complete_many(llm_con, rid, credibility.FORECAST, [x for *_, x in asks] + [x for _, x in shadows],
                                  credibility.check_forecast, workers=cfg.workers, meter=meter,
                                  **llm_options(cfg, credibility.FORECAST)) if asks else []
        shadow = {tp: record.shadow_probs(p) for (tp, _), p in zip(shadows, probs[len(asks):])}
    finally:
        _done(con, llm_con, scratch, mark)
    series = None if dry_run else store.ensure_series(run_id, llm.model_for(llm.load_prompt(credibility.FORECAST).tier),
                                                      credibility.scored_versions())
    got = {d["topic"]: (a, p) for (d, a, _), p in zip(asks, probs)}
    out = []
    for d, a in zip(chosen, answers):
        rec = {"topic": d["topic"], "name": d["name"], "threads": d["threads"], "directions": []}
        out.append(rec)
        if a is None:
            c["pending"] += 1
            echo(f"{d['name']}: no valid reply; waits")
            continue
        if not a["directions"]:
            echo(f"{d['name']} (T{', T'.join(map(str, d['threads']))}): none")
            continue
        _, p = got[d["topic"]]
        if p is None:
            c["pending"] += 1
            echo(f"{d['name']}: no valid forecast; waits")
            continue
        pr = {f["id"]: f for f in p["forecasts"]}
        rec["directions"] = [{**x, "probability": float(pr[f"dir:{d['topic']}.{i}"]["probability"]),
                              "rationale": pr[f"dir:{d['topic']}.{i}"]["rationale"]}
                             for i, x in enumerate(a["directions"], 1)]
        if not dry_run:
            try:
                with store.tx():
                    fids = {}
                    for i, x in enumerate(rec["directions"], 1):
                        x["id"] = store.add_prediction(run_id, "direction", x["statement"], x["due"], x["criteria"],
                                                       topic_id=d["topic"])
                        fids[f"dir:{d['topic']}.{i}"] = store.add_forecast(
                            run_id, "prediction", x["id"], x["probability"], series_id=series, arm="memory",
                            rationale=x["rationale"])
                        sp = shadow.get(d["topic"], {}).get(f"dir:{d['topic']}.{i}")
                        if sp:
                            store.add_forecast(run_id, "prediction", x["id"], sp[0], series_id=series,
                                               arm="no_memory", rationale=sp[1])
                    record.record_use(store, run_id, p, fids)
            except InvariantError as err:
                c["write_failed"] += 1
                log.warning("directions: topic %d not written (%s)", d["topic"], err)
                continue
        c["directions"] += len(rec["directions"])
        echo(f"{d['name']} (T{', T'.join(map(str, d['threads']))}):" + "".join(
            f"\n    {x['statement']} (due {x['due']}; p {x['probability']:.2f}; cites {x['cites']})"
            f"\n      criteria: {x['criteria']}\n      why: {x['rationale']}" for x in rec["directions"]))
    if isinstance(counts, dict):
        counts.update(c.out())
    return out


def run_directions(con: sqlite3.Connection, run_id: int, cfg: Config = Config(), *, topic_ids=None) -> dict:
    store = Store(con)
    c = Counts()
    store.stage_start(run_id, "directions")
    run(con, run_id, cfg, c, topic_ids=topic_ids)
    store.stage_end(run_id, "directions", c.out())
    return c.out()
