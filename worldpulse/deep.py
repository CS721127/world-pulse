"""M3-6 the deep path (plan 8.2, 8.5 M3-6; contract 8.10).

    queue     code    (event, thread) items not yet taken: an event marked against or unanticipated
                      (weight 3) or beyond (2); a likely unverified claim, its committed probability
                      at least claim_floor, on an event filed in a thread (2); an event filed in
                      several threads (1). The heaviest `cap` items are taken, grouped by thread; the
                      rest carry over to the next run.
    deep      judge   one call per thread (prompts/deep.md): point edits as in the M2 state stage,
                      the accounting of every open expectation (keep, or withdraw citing an event),
                      new expectations, pattern notes (none until M3-9 gives patterns)
    verify    synth   every new or replaced point checked against its sources, as in M2-6
                      (threadstate._verified); a fault goes back once, what still fails is left out
    forecast  judge   a probability for each new expectation (memory arm)
    write     code    in one transaction: withdrawals (a withdrawal citing an event marked against
                      that expectation is recorded as missed), the new version with expected_next
                      built from the open expectations, new expectations with their probabilities,
                      mark_outcomes for the surprise marks taken, and the deep review

Not part of `wp daily` until the user's M2-10 audit has passed; `wp deep` runs it alone (a dry run
unless --write).
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from . import cards, credibility, llm, structure, threadstate, verify
from .db import now
from .pipeline import Counts, llm_options
from .store import MAX_OPEN_EXPECTATIONS, InvariantError, Store

log = logging.getLogger("worldpulse.deep")

PROMPT = "deep"
WEIGHTS = {"against": 3, "unanticipated": 3, "beyond": 2, "claim": 2, "several_threads": 1}


@dataclass(frozen=True)
class Config:
    cap: int = 15                 # queued items taken per run; the rest carry over, heaviest first
    lookback_days: float = 3      # claims and several-thread events this recent join the queue
    claim_floor: float = 0.5      # a claim joins when its committed probability is at least this
    card_recent: int = 6
    headlines: int = 4
    summary_chars: int = 300
    content_chars: int = 1500     # stored article text shown per source
    history: int = 3              # earlier versions shown
    min_points: int = 2
    max_points: int = 5
    min_due_days: int = 7
    max_due_days: int = 180
    workers: int = 3
    verify: verify.Config = field(default_factory=verify.Config)
    llm: dict = field(default_factory=dict)


def _ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


# ------------------------------------------------------------------ queue --
def queue(con: sqlite3.Connection, cfg: Config = Config()) -> list[dict]:
    """Every item waiting for the deep path, heaviest first, then earliest first seen."""
    done = {(r[0], r[1]) for r in con.execute("SELECT event_id, thread_id FROM deep_review_events")}
    live = {r[0] for r in con.execute(
        "SELECT th.id FROM threads th WHERE th.status = 'active' AND th.merged_into IS NULL AND EXISTS"
        " (SELECT 1 FROM thread_versions v WHERE v.thread_id = th.id AND v.superseded_at IS NULL)")}
    seen = {}
    items: dict[tuple[int, int], dict] = {}

    def add(e, t, reason, weight, mark_id=None):
        if t not in live or (e, t) in done:
            return
        cur = items.get((e, t))
        if cur is None or weight > cur["weight"]:
            items[(e, t)] = {"event": e, "thread": t, "reason": reason, "weight": weight,
                             "mark": mark_id if mark_id else (cur or {}).get("mark")}
        elif mark_id:
            cur["mark"] = mark_id

    for r in con.execute("SELECT m.id, m.event_id, m.thread_id, m.mark FROM surprise_marks m WHERE m.mark != 'expected'"
                         " AND NOT EXISTS (SELECT 1 FROM mark_outcomes o WHERE o.mark_id = m.id)"):
        add(r["event_id"], r["thread_id"], "surprise", WEIGHTS[r["mark"]], r["id"])
    st = Store(con)
    for r in con.execute(
            "SELECT c.id, c.event_id, et.thread_id, f.probability FROM claims c"
            " JOIN event_threads et ON et.event_id = c.event_id AND et.kind = 'formal' AND et.invalidated_at IS NULL"
            " JOIN forecasts f ON f.id = (SELECT MIN(id) FROM forecasts g WHERE g.target_kind = 'claim'"
            "   AND g.target_id = c.id AND g.arm = 'memory')"
            " WHERE c.recorded_at >= ?", (_ago(cfg.lookback_days),)):
        if r["probability"] >= cfg.claim_floor and st.target_status("claim", r["id"]) == "open":
            add(r["event_id"], r["thread_id"], "claim", WEIGHTS["claim"])
    for r in con.execute(
            "SELECT et.event_id, et.thread_id FROM event_threads et JOIN events e ON e.id = et.event_id"
            " WHERE et.kind = 'formal' AND et.invalidated_at IS NULL AND e.retired_at IS NULL AND e.is_backfill = 0"
            " AND e.first_seen_at >= ? AND (SELECT COUNT(*) FROM event_threads x WHERE x.event_id = et.event_id"
            "   AND x.kind = 'formal' AND x.invalidated_at IS NULL) >= 2", (_ago(cfg.lookback_days),)):
        add(r["event_id"], r["thread_id"], "several_threads", WEIGHTS["several_threads"])
    for e, _ in items:
        if e not in seen:
            seen[e] = (con.execute("SELECT first_seen_at FROM events WHERE id = ?", (e,)).fetchone() or ["9999"])[0]
    return sorted(items.values(), key=lambda i: (-i["weight"], seen[i["event"]], i["event"], i["thread"]))


def take(items: list[dict], cap: int) -> tuple[dict[int, list[dict]], list[dict]]:
    """The heaviest `cap` items grouped by thread, and the items that carry over."""
    chosen, rest = items[:cap], items[cap:]
    by_thread: dict[int, list[dict]] = {}
    for i in chosen:
        by_thread.setdefault(i["thread"], []).append(i)
    return by_thread, rest


# ------------------------------------------------------------------ input --
def _history(con, t: int, n: int) -> str:
    rows = con.execute("SELECT recorded_at, state_points FROM thread_versions WHERE thread_id = ?"
                       " AND superseded_at IS NOT NULL ORDER BY id DESC LIMIT ?", (t, n)).fetchall()
    return "\n".join(f"  as of {r['recorded_at'][:10]}:\n" + "\n".join(f"    - {p}" for p in json.loads(r["state_points"]))
                     for r in rows) or "  (none)"


def _flag(con, item: dict) -> str:
    if item["reason"] == "surprise":
        m = con.execute("SELECT mark, expectation_id FROM surprise_marks WHERE id = ?", (item["mark"],)).fetchone()
        return f"marked {m['mark']}" + (f" (expectation {m['expectation_id']})" if m["expectation_id"] else "")
    return {"claim": "an unverified claim likely to be true", "several_threads": "filed in several threads"}[item["reason"]]


def _events_text(con, items: list[dict], cfg: Config) -> str:
    ids = [i["event"] for i in items]
    lines = cards.event_lines(con, ids)
    heads = cards.headlines(con, ids, limit=cfg.headlines, summary_chars=cfg.summary_chars, site=True,
                            content_chars=cfg.content_chars)
    return "\n".join(lines[i["event"]] + f"\n    flagged (earlier judgment): {_flag(con, i)}"
                     + "".join("\n    source: " + h for h in heads[i["event"]]) for i in items)


def deep_input(con, t: int, items: list[dict], cfg: Config, *, memory: str = "", patterns=()) -> dict:
    store = Store(con)
    cur_v = con.execute("SELECT id FROM thread_versions WHERE thread_id = ? AND superseded_at IS NULL", (t,)).fetchone()[0]
    today = date.fromisoformat(now()[:10])
    xs = store.open_expectations(t)
    cur = threadstate._current(con, t)
    return {
        "card": cards.thread_card(con, t, recent=cfg.card_recent, exclude_events=[i["event"] for i in items],
                                  version_id=cur_v),
        "history": _history(con, t, cfg.history),
        "expectations": "\n".join(f"[{x['id']}] {x['statement']}\n    due: {x['due']}; criteria: {x['criteria']}"
                                  for x in xs) or "(none)",
        "memory": ("\nYOUR RECORD AND PATTERNS (earlier judgments, not evidence)\n" + memory + "\n") if memory else "",
        "pattern_rule": ("For a pattern above that this case supports or contradicts, add {\"pattern\": id, \"verdict\":"
                         " \"supports\" or \"contradicts\", \"event\": id, \"note\": \"...\"}.") if patterns else
                        "No patterns are given: return an empty list.",
        "events": _events_text(con, items, cfg), "today": today.isoformat(),
        "min_due": (today + timedelta(days=cfg.min_due_days)).isoformat(),
        "max_due": (today + timedelta(days=cfg.max_due_days)).isoformat(), "feedback": "",
        "_thread": t, "_items": items, "_cur": cur, "_version": cur_v, "_n": len(cur["points"]),
        "_events": store.thread_event_ids(t), "_unverified": threadstate._unverified(con, store, t),
        "_min": cfg.min_points, "_max": cfg.max_points, "_open": [x["id"] for x in xs], "_memory": bool(memory), "_patterns": list(patterns), "_memory_text": memory,
        "_later": {x["id"]: _later_events(con, t, x["recorded_at"]) for x in xs}}


def _later_events(con, t: int, since: str) -> set[int]:
    """Events of thread t first seen after an expectation was recorded: the only ones that can withdraw it."""
    return {r[0] for r in con.execute(
        "SELECT e.id FROM events e JOIN event_threads et ON et.event_id = e.id AND et.thread_id = ?"
        " AND et.invalidated_at IS NULL WHERE e.first_seen_at > ? AND e.retired_at IS NULL", (t, since))}


# ------------------------------------------------------------------ check --
def check_deep(obj, v: dict) -> list[str]:
    if not isinstance(obj, dict) or not isinstance(obj.get("change"), bool):
        return ['the reply must have "change": true or false']
    p = []
    if obj["change"]:
        p += threadstate.check_state({**obj, "expected_next": {"op": "keep"}}, v)
    xs = obj.get("expectations")
    if not isinstance(xs, list):
        return p + ['"expectations" must be a list']
    named, kept, new = [], 0, 0
    for i, x in enumerate(xs):
        op = x.get("op") if isinstance(x, dict) else None
        if op in ("keep", "withdraw"):
            named.append(x.get("id"))
            if x.get("id") not in v["_open"]:
                p.append(f"expectations[{i}]: {x.get('id')} is not an open expectation ({v['_open']})")
            if op == "keep":
                kept += 1
            else:
                if not isinstance(x.get("cites"), int) or x["cites"] not in v["_events"]:
                    p.append(f"expectations[{i}]: a withdrawal cites an event of this thread by its number")
                elif x.get("id") in v.get("_later", {}) and x["cites"] not in v["_later"][x["id"]]:
                    p.append(f"expectations[{i}]: a withdrawal cites an event first seen after expectation"
                             f" {x['id']} was recorded; #{x['cites']} is older, so keep it")
                if not isinstance(x.get("reason"), str) or not x["reason"].strip():
                    p.append(f"expectations[{i}]: a withdrawal gives a reason")
        elif op == "new":
            new += 1
            for k in ("statement", "criteria"):
                if not isinstance(x.get(k), str) or not x[k].strip():
                    p.append(f"expectations[{i}]: {k} must be a non-empty string")
            try:
                due = date.fromisoformat(x.get("due") or "").isoformat()
                if not v["min_due"] <= due <= v["max_due"]:
                    p.append(f"expectations[{i}]: due must be between {v['min_due']} and {v['max_due']}")
            except (TypeError, ValueError):
                p.append(f"expectations[{i}]: due must be YYYY-MM-DD")
        else:
            p.append(f"expectations[{i}]: op must be keep, withdraw or new")
    missing = sorted(set(v["_open"]) - set(named))
    if missing:
        p.append(f"open expectations {missing} are not accounted for: keep or withdraw each (invariant 17)")
    if len(named) != len(set(named)):
        p.append("an expectation is named more than once")
    if kept + new > MAX_OPEN_EXPECTATIONS:
        p.append(f"{kept + new} expectations would be open; at most {MAX_OPEN_EXPECTATIONS}")
    notes = obj.get("pattern_notes", [])
    if not isinstance(notes, list):
        p.append("pattern_notes must be a list")
    elif notes and not v.get("_patterns"):
        p.append("pattern_notes must be empty: no pattern was given")
    else:
        for i, n in enumerate(notes):
            if not isinstance(n, dict) or n.get("pattern") not in v["_patterns"]:
                p.append(f"pattern_notes[{i}]: name one of the patterns shown ({v['_patterns']})")
            elif n.get("verdict") not in ("supports", "contradicts"):
                p.append(f"pattern_notes[{i}]: verdict is \"supports\" or \"contradicts\"")
            elif n.get("event") not in v["_events"]:
                p.append(f"pattern_notes[{i}]: cite an event of this thread by its number")
    return p


# ----------------------------------------------------------------- stage --
def run(con: sqlite3.Connection, run_id: int | None, cfg: Config = Config(), counts=None, *, dry_run: bool = False,
        echo=print) -> list[dict]:
    """Counts: queued, taken, carried_over, threads, changed, no_change, withdrawn, missed, new_expectations,
    pending, write_failed, points_checked/sent_back/left_out, plus llm_*."""
    if not dry_run and run_id is None:
        raise ValueError("the deep path needs a run unless dry_run")
    c = counts if isinstance(counts, Counts) else Counts()
    meter = c.metered()
    store = Store(con)
    items = queue(con, cfg)
    by_thread, rest = take(items, cfg.cap)
    c["queued"] += len(items)
    c["taken"] += len(items) - len(rest)
    c["carried_over"] += len(rest)
    c["threads"] += len(by_thread)
    if not by_thread:
        if isinstance(counts, dict):
            counts.update(c.out())
        return []
    from . import record
    mem = record.Memory(con, run_id, dry_run=dry_run)
    batch = []
    for t, its in sorted(by_thread.items()):
        memory = mem.block(t)
        batch.append(deep_input(con, t, its, cfg, memory=memory, patterns=mem.patterns(memory)))
    mark = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
    llm_con, scratch = (structure._scratch_copy(con) if dry_run else (con, None))
    rid = None if dry_run else run_id
    try:
        results = llm.complete_many(llm_con, rid, PROMPT, batch, check_deep, workers=cfg.workers, meter=meter,
                                    **llm_options(cfg, PROMPT))
        results, checked = threadstate._verified(con, llm_con, rid, batch, results, cfg, c, meter,
                                                 prompt=PROMPT, check=check_deep)
        asks, shadows = [], []
        for k, (b, res) in enumerate(zip(batch, results)):
            new = [x for x in (res or {}).get("expectations", []) if x.get("op") == "new"]
            if res is not None and new:
                sts = [{"id": f"exp:new{n}", "statement": x["statement"], "criteria": x["criteria"], "due": x["due"]}
                       for n, x in enumerate(new, 1)]
                asks.append((k, credibility.forecast_input(sts, b["card"], memory=b["_memory_text"],
                                                           patterns=b["_patterns"])))
                sh = record.shadow_input(mem, b["_memory_text"], sts, b["card"], "expectation")
                if sh:
                    shadows.append((k, sh))
        probs = llm.complete_many(llm_con, rid, credibility.FORECAST, [x for _, x in asks] + [x for _, x in shadows],
                                  credibility.check_forecast, workers=cfg.workers, meter=meter,
                                  **llm_options(cfg, credibility.FORECAST)) if asks else []
        shadow = {k: record.shadow_probs(p) for (k, _), p in zip(shadows, probs[len(asks):])}
    finally:
        if scratch:
            structure._keep_calls(llm_con, con, mark)
            llm_con.close()
            os.unlink(scratch)
    prob = {k: p for (k, _), p in zip(asks, probs)}
    series = None if dry_run else store.ensure_series(run_id, llm.model_for(llm.load_prompt(PROMPT).tier),
                                                      credibility.scored_versions())
    out = []
    for k, (b, res, marks) in enumerate(zip(batch, results, checked)):
        t, cur = b["_thread"], b["_cur"]
        rec = {"thread": t, "items": [(i["event"], i["reason"]) for i in b["_items"]], "decision": None,
               "note": None, "before": cur, "after": None, "expectations": [], "checks": marks}
        out.append(rec)
        new_x = [x for x in (res or {}).get("expectations", []) if x.get("op") == "new"]
        if res is None or (new_x and prob.get(k) is None):
            c["pending"] += 1
            rec["note"] = "no valid reply; waits"
            continue
        if new_x:
            pr = {f["id"]: f for f in prob[k]["forecasts"]}
            for n, x in enumerate(new_x, 1):
                x["probability"], x["rationale_p"] = pr[f"exp:new{n}"]["probability"], pr[f"exp:new{n}"]["rationale"]
        rec["expectations"] = res["expectations"]
        rec["note"] = res.get("rationale")
        after = None
        if res["change"]:
            after, _ = threadstate.apply_edits(cur, {**res, "expected_next": {"op": "keep"}})
            if after["points"] == cur["points"] and after["drivers"] == cur["drivers"]:
                after = None
        rec["decision"] = "change" if after else "no_change"
        rec["after"] = after
        if dry_run:
            echo(_describe(rec))
            c["changed" if after else "no_change"] += 1
            continue
        try:
            with store.tx():
                keep = [x["id"] for x in res["expectations"] if x["op"] == "keep"]
                wd = [(x["id"], x["cites"], x["reason"]) for x in res["expectations"] if x["op"] == "withdraw"]
                statuses = store.account_expectations(run_id, t, keep, wd)
                vid = None
                if after:
                    kept_text = [x["statement"] for x in store.open_expectations(t)]
                    vid = store.set_thread_state(run_id, t, after["points"], after["drivers"],
                                                 kept_text + [x["statement"] for x in new_x],
                                                 rationale=res.get("rationale"))
                fids = {}
                for n, x in enumerate(new_x, 1):
                    xid = store.add_expectation(run_id, t, x["statement"], x["due"], x["criteria"], version_id=vid)
                    fids[f"exp:new{n}"] = store.add_forecast(run_id, "expectation", xid, x["probability"],
                                                             series_id=series, arm="memory", rationale=x["rationale_p"])
                    sp = shadow.get(k, {}).get(f"exp:new{n}")
                    if sp:
                        store.add_forecast(run_id, "expectation", xid, sp[0], series_id=series, arm="no_memory",
                                           rationale=sp[1])
                if new_x:
                    record.record_use(store, run_id, prob[k], fids)
                for n in res.get("pattern_notes") or []:
                    store.add_pattern_evidence(run_id, n["pattern"], [{"thread_id": t, "event_id": n["event"],
                                                                       "verdict": n["verdict"], "note": n.get("note")}])
                for m in marks:
                    store.add_point_check(run_id, t, m["text"], m["round"], m["verdict"], m["outcome"],
                                          verify.model(cfg.verify), m["problem"])
                for i in b["_items"]:
                    if i.get("mark"):
                        store.set_mark_outcome(run_id, i["mark"], vid)
                store.add_deep_review(run_id, t, rec["decision"], [(i["event"], i["reason"]) for i in b["_items"]],
                                      version_id=vid, rationale=res.get("rationale"))
        except InvariantError as err:
            c["write_failed"] += 1
            rec["note"] = f"not written: {err}"
            log.warning("deep: thread %d not written (%s)", t, err)
            continue
        c["changed" if vid else "no_change"] += 1
        c["withdrawn"] += sum(s == "withdrawn" for s in statuses.values())
        c["missed"] += sum(s == "missed" for s in statuses.values())
        c["new_expectations"] += len(new_x)
    if isinstance(counts, dict):
        counts.update(c.out())
    return out


def _describe(rec: dict) -> str:
    head = f"T{rec['thread']} ({', '.join(f'#{e} {r}' for e, r in rec['items'])}): {rec['decision']}: {rec['note']}"
    lines = [head]
    b, a = rec["before"], rec["after"]
    if a:
        lines += [f"    - {p}" for p in b["points"] if p not in a["points"]]
        lines += [f"    + {p}" for p in a["points"] if p not in b["points"]]
        if a["drivers"] != b["drivers"]:
            lines.append("    drivers now: " + " | ".join(a["drivers"]))
    for x in rec["expectations"]:
        if x["op"] == "withdraw":
            lines.append(f"    withdraw exp {x['id']} [#{x['cites']}]: {x['reason']}")
        elif x["op"] == "new":
            lines.append(f"    new: {x['statement']} (due {x['due']}; p {x.get('probability', 0):.2f})")
        else:
            lines.append(f"    keep exp {x['id']}")
    lines += [f"    checker, round {m['round']}: {m['verdict']} -> {m['outcome']}: {m['problem']}"
              for m in rec.get("checks", ()) if m["verdict"] != "supported"]
    return "\n".join(lines)


def run_deep(con: sqlite3.Connection, run_id: int, cfg: Config = Config()) -> dict:
    store = Store(con)
    c = Counts()
    store.stage_start(run_id, "deep")
    run(con, run_id, cfg, c)
    store.stage_end(run_id, "deep", c.out())
    return c.out()
