"""Redo state points the verifier flagged (worldpulse/verify.py `sweep`): the writer corrects or
drops each, the verifier checks the correction, and a second correction follows a second fault.
What still fails is dropped. Only flagged points change; every other point, the drivers and the
expectations stay word for word, as a new thread version (invariant 2).

    plan    model calls, nothing written: {thread: {"before", "after", "items"}}
    write   the plan, through the store, under one run
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict

from . import cards, llm, verify
from .store import Store

PROMPT = "restate"


def check(obj, v: dict) -> list[str]:
    if not isinstance(obj, dict) or not isinstance(obj.get("items"), list):
        return ['the reply must be {"items": [...]}']
    p, seen = [], []
    for x in obj["items"]:
        n = x.get("item") if isinstance(x, dict) else None
        if n not in range(1, v["_n"] + 1):
            p.append(f"item {n!r} was not given")
            continue
        seen.append(n)
        if x.get("drop") is True:
            continue
        ids = set(verify.cited(x.get("text") or ""))
        if not ids:
            p.append(f"item {n}: the sentence cites no event")
        elif not ids <= v["_events"]:
            p.append(f"item {n}: cites {sorted(ids - v['_events'])}, which are not events of this thread")
        elif ids <= v["_unverified"] and not verify.HEDGE.search(verify.CITE.sub("", x["text"])):
            p.append(f"item {n}: rests only on unverified events but tells them as fact; say who reports it")
    if sorted(seen) != list(range(1, v["_n"] + 1)):
        p.append("every item must appear exactly once")
    return p


def plan(con: sqlite3.Connection, ledger: sqlite3.Connection, flagged: list[dict], *, meter=None) -> dict[int, dict]:
    """flagged: sweep records; a record may carry `start`, an earlier correction to go on from. Model calls are logged in `ledger`; `con` is only read."""
    writer = llm.model_for(llm.load_prompt(PROMPT).tier)
    store = Store(con)
    by = defaultdict(list)
    for x in flagged:
        by[x["thread"]].append(x)
    out: dict[int, dict] = {}
    for t, xs in by.items():
        cur = json.loads(con.execute("SELECT state_points FROM thread_versions WHERE thread_id = ? AND superseded_at"
                                     " IS NULL", (t,)).fetchone()[0])
        xs = [x for x in xs if x["text"] in cur]
        if xs:
            out[t] = {"before": cur, "items": [{"old": x["text"], "problem": x["problem"], "new": x.get("start") or x["text"], "round": 0,
                                                "state": "open"} for x in xs]}
    for rnd in (1, 2):
        todo = {t: [i for i in d["items"] if i["state"] == "open"] for t, d in out.items()}
        todo = {t: xs for t, xs in todo.items() if xs}
        if not todo:
            break
        batch, ts = [], sorted(todo)
        for t in ts:
            evs = sorted(store.thread_event_ids(t))
            lines, heads = cards.event_lines(con, evs), cards.headlines(con, evs, limit=2, summary_chars=300, site=True)
            st = {r[0]: r[1] for r in con.execute(f"SELECT id, status FROM events WHERE id IN ({','.join('?' * len(evs))})", evs)}
            redo = {i["old"] for i in out[t]["items"]}
            batch.append({
                "title": con.execute("SELECT title FROM threads WHERE id = ?", (t,)).fetchone()[0],
                "others": "\n".join(f"- {p}" for p in out[t]["before"] if p not in redo) or "(none)",
                "events": "\n".join(lines[e] + "".join("\n    source: " + h for h in heads[e]) for e in evs),
                "items": "\n\n".join(f"ITEM {n}\n  sentence: {i['new']}\n  checker: {i['problem']}\n"
                                     + verify.source_block(con, i["new"]) for n, i in enumerate(todo[t], 1)),
                "_n": len(todo[t]), "_events": set(evs), "_unverified": {e for e in evs if st[e] != "verified"}})
        res = llm.complete_many(ledger, None, PROMPT, batch, check, meter=meter)
        jobs = []
        for t, r in zip(ts, res):
            for n, i in enumerate(todo[t], 1):
                x = next((y for y in (r or {"items": []})["items"] if y["item"] == n), None)
                if x is None:
                    i["state"] = "unanswered"
                elif x.get("drop"):
                    i.update(state="dropped", new=None, reason=x.get("reason"), round=rnd)
                else:
                    i.update(new=" ".join(x["text"].split()), round=rnd)
                    jobs.append(i)
        got = verify.verify(ledger, None, [(i["new"], verify.source_block(con, i["new"])) for i in jobs], writer=writer,
                            meter=meter)
        for i, g in zip(jobs, got):
            if g is None:
                i["state"] = "unanswered"
            elif g["verdict"] == "supported":
                i["state"] = "fixed"
            else:
                i["problem"] = g["problem"]
                if rnd == 2:
                    i.update(state="dropped", reason=f"still faulty: {g['problem']}", tried=i["new"], new=None)
    for d in out.values():
        new = {i["old"]: i for i in d["items"]}
        after = []
        for p in d["before"]:
            i = new.get(p)
            if i is None or i["state"] == "unanswered":
                after.append(p)
            elif i["state"] == "fixed" and i["new"] not in after:
                after.append(i["new"])
        d["after"] = after
    return out


def write(con: sqlite3.Connection, plans: dict[int, dict]) -> dict:
    """Write each thread whose points changed as a new version. A thread left without any point is not
    written. Verdicts are recorded in point_checks."""
    store = Store(con)
    p = llm.load_prompt(PROMPT)
    run = store.start_run("daily", f"{llm.model_for(p.tier)}+{verify.model()}",
                          f"{p.version}+{llm.load_prompt(verify.PROMPT).version}", note="redo of flagged state points")
    done, skipped = [], []
    for t, d in plans.items():
        if d["after"] == d["before"]:
            continue
        if not d["after"]:
            skipped.append(t)
            continue
        v = con.execute("SELECT state_points, drivers, expected_next FROM thread_versions WHERE thread_id = ? AND"
                        " superseded_at IS NULL", (t,)).fetchone()
        if json.loads(v["state_points"]) != d["before"]:
            skipped.append(t)
            continue
        with store.tx():
            store.set_thread_state(run, t, d["after"], json.loads(v["drivers"]), json.loads(v["expected_next"]),
                                   rationale="flagged points corrected from their sources")
            for i in d["items"]:
                if i["state"] == "fixed":
                    store.add_point_check(run, t, i["new"], i["round"], "supported",
                                          "written" if i["new"] in d["after"] else "left out", verify.model())
                elif i["state"] == "dropped" and i.get("tried"):
                    store.add_point_check(run, t, i["tried"], 2, "unsupported", "left out", verify.model(), i["reason"])
        done.append(t)
    store.end_run(run, note=json.dumps({"threads": done, "skipped": skipped}))
    return {"run_id": run, "threads": done, "skipped": skipped}
