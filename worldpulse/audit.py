"""M2-10 audits: the user's verdicts on samples of what the model built (plan 7.5 M2-10).

    links    a random sample of formal links written by model runs (assign, discover)
    threads  every thread a model run created (discover), not sampled
    state    a random sample of thread versions written by model runs; one verdict per point
    missed   (M3-8, monthly) a sample of reference-outlet items from the last 30 days that back no event:
             `wrong` when leaving it out was a miss, `right` when it rightly stayed out

Verdicts go to user.db.audits through store.add_audit (append-only; the latest verdict counts):
right | wrong | unsure for links and threads (a thread is `wrong` when it is spurious); right |
hollow | wrong | unsure for state points (target: the thread version; the note starts
"point N"). Targets already audited are left out of a new sample. What the user
has since corrected stays in the population: dropping it would remove exactly the model's
mistakes and flatter the score. The model's own reason is not shown; it argues for its answer. An audit is a label, not a
correction: a wrong link stays until the user applies `wp correct`, which the report suggests.

Two ways to answer: interactively in a terminal (`ask`), or a fill-in sheet (`sheet`, then
`import_sheet`). `report` scores the verdicts against the M2 exit bars.
"""
from __future__ import annotations

import json
import random
import re
import sqlite3
from datetime import date
from pathlib import Path
from typing import Callable

from . import cards
from .store import add_audit

MODEL_RUNS = "SELECT id FROM runs WHERE kind IN ('daily', 'weekly')"
BARS = {"link": (45, 50), "thread": 0.2, "state_point": 0.1}     # 45 of 50 right; <= 1 in 5 spurious; <= 1 in 10 hollow
POINT = re.compile(r"^point (\d+)\b")


# --------------------------------------------------------------- samples --
def _audited(ucon, kind) -> set:
    return {r[0] for r in ucon.execute("SELECT DISTINCT target_id FROM audits WHERE kind = ?", (kind,))}


def sample_links(con, ucon, n: int = 50, seed: int | None = None) -> list[dict]:
    done = _audited(ucon, "link")
    rows = con.execute(
        "SELECT l.id, l.event_id, l.thread_id FROM event_threads l"
        " JOIN threads th ON th.id = l.thread_id JOIN events e ON e.id = l.event_id"
        f" WHERE l.kind = 'formal' AND l.run_id IN ({MODEL_RUNS}) ORDER BY l.id").fetchall()
    rows = [r for r in rows if r["id"] not in done]
    rng = random.Random(seed if seed is not None else date.today().toordinal())
    pick = sorted(rng.sample(rows, min(n, len(rows))), key=lambda r: r["id"])
    out = []
    for r in pick:
        out.append({"kind": "link", "target": r["id"], "event": r["event_id"], "thread": r["thread_id"]})
    return out


def sample_threads(con, ucon) -> list[dict]:
    done = _audited(ucon, "thread")
    return [{"kind": "thread", "target": r["id"]} for r in con.execute(
        f"SELECT id FROM threads WHERE run_id IN ({MODEL_RUNS}) ORDER BY id") if r["id"] not in done]


def sample_state(con, ucon, n: int = 20, seed: int | None = None) -> list[dict]:
    done = _audited(ucon, "state_point")
    answered: dict[int, set] = {}
    for (vid, pt) in _latest(ucon, "state_point"):
        answered.setdefault(vid, set()).add(pt)
    for vid in done:
        answered.setdefault(vid, set())
    rows = [r for r in con.execute(
        "SELECT v.id, v.thread_id, v.state_points FROM thread_versions v JOIN threads th ON th.id = v.thread_id"
        f" WHERE v.run_id IN ({MODEL_RUNS}) ORDER BY v.id")
        if r["id"] not in done or len(answered[r["id"]]) < len(json.loads(r["state_points"]))]
    rng = random.Random((seed if seed is not None else date.today().toordinal()) + 1)
    pick = sorted(rng.sample(rows, min(n, len(rows))), key=lambda r: r["id"])
    return [{"kind": "state_point", "target": r["id"], "thread": r["thread_id"], "points": json.loads(r["state_points"]),
             "todo": [i for i in range(1, len(json.loads(r["state_points"])) + 1) if i not in answered.get(r["id"], ())]}
            for r in pick]


def sample_missed(con, ucon, n: int = 30, seed: int | None = None, days: int = 30) -> list[dict]:
    done = _audited(ucon, "missed_story")
    rows = [r for r in con.execute(
        "SELECT ri.id FROM raw_items ri JOIN sources s ON s.id = ri.source_id WHERE s.is_reference = 1"
        " AND ri.fetched_at >= datetime('now', ?) AND NOT EXISTS (SELECT 1 FROM event_sources es"
        " WHERE es.raw_item_id = ri.id) ORDER BY ri.id", (f"-{days} days",)) if r["id"] not in done]
    rng = random.Random((seed if seed is not None else date.today().toordinal()) + 2)
    return [{"kind": "missed_story", "target": r["id"]} for r in sorted(rng.sample(rows, min(n, len(rows))),
                                                                       key=lambda r: r["id"])]


# ----------------------------------------------------------------- show --
def show(con, item: dict) -> str:
    k = item["kind"]
    if k == "link":
        ev = cards.event_line(con, item["event"])
        srcs = con.execute("SELECT s.name, ri.title, es.role FROM event_sources es JOIN raw_items ri ON"
                           " ri.id = es.raw_item_id JOIN sources s ON s.id = ri.source_id WHERE es.event_id = ?"
                           " ORDER BY ri.published_at LIMIT 4", (item["event"],)).fetchall()
        sc = con.execute("SELECT note FROM thread_scopes WHERE thread_id = ? AND superseded_at IS NULL",
                         (item["thread"],)).fetchone()
        title = con.execute("SELECT title FROM threads WHERE id = ?", (item["thread"],)).fetchone()[0]
        return "\n".join([f"LINK {item['target']}: is this event a development in this thread's story?",
                          f"  event   {ev}"] + [f"          · {s['name']} ({s['role']}): {s['title']}" for s in srcs]
                         + [f"  thread  T{item['thread']} {title}",
                            f"  scope   {sc['note'] if sc else '(none)'}"])
    if k == "missed_story":
        r = con.execute("SELECT s.name, ri.title, ri.summary, ri.url, ri.published_at FROM raw_items ri"
                        " JOIN sources s ON s.id = ri.source_id WHERE ri.id = ?", (item["target"],)).fetchone()
        return "\n".join([f"MISSED? item {item['target']} backs no event: should the world model hold it?"
                          " (wrong = it was a miss; right = rightly left out)",
                          f"  {r['name']} · {(r['published_at'] or '')[:10]} · {r['title']}",
                          f"  {(r['summary'] or '')[:300]}", f"  {r['url']}"])
    if k == "thread":
        return f"THREAD {item['target']}: is this a real continuing story with one subject? (wrong = spurious)\n" \
               + cards.thread_card(con, item["target"], recent=10)
    title = con.execute("SELECT title FROM threads WHERE id = ?", (item["thread"],)).fetchone()[0]
    return "\n".join([f"STATE version {item['target']} of T{item['thread']} {title}: judge each point"
                      " (right / hollow = true but says nothing specific / wrong)"]
                     + [f"  {i}. {p}" for i, p in enumerate(item["points"], 1)])


# ------------------------------------------------------------ interactive --
KEYS = {"r": "right", "w": "wrong", "u": "unsure", "h": "hollow"}


def ask(con, ucon, items: list[dict], *, read: Callable[[str], str] = input, write: Callable[[str], None] = print) -> dict:
    """Ask for each item in turn; every answer is stored at once, so quitting keeps progress.
    Answer with r / w / u (h for a hollow state point), optionally followed by a note; s skips, q quits."""
    n = 0
    for item in items:
        write("\n" + show(con, item))
        targets = [None] if item["kind"] != "state_point" else item["todo"]
        for point in targets:
            allowed = "r/h/w/u" if point else "r/w/u"
            while True:
                ans = read(f"  {'point ' + str(point) + ' ' if point else ''}[{allowed}, s skip, q quit] ").strip()
                key, _, note = ans.partition(" ")
                if key == "q":
                    return {"answered": n, "stopped": True}
                if key == "s":
                    break
                verdict = KEYS.get(key)
                if verdict and (point or verdict != "hollow"):
                    full = (f"point {point}" + (f": {note}" if note else "")) if point else note
                    add_audit(ucon, item["kind"], item["target"], verdict, full or None, world_con=con)
                    n += 1
                    break
                write(f"  answer one of {allowed}")
    return {"answered": n, "stopped": False}


# ------------------------------------------------------------------ sheet --
def sheet(con, items: list[dict]) -> str:
    """A fill-in text sheet: write right / wrong / unsure (or hollow, for a point) after each 'verdict:'."""
    L = ["# WorldPulse audit sheet. After each 'verdict:' write right, wrong or unsure (state points: right,",
         "# hollow, wrong or unsure); anything after the verdict is kept as a note. Blank lines are skipped.",
         "# Then: wp audit import THIS_FILE", ""]
    for item in items:
        L.append(show(con, item))
        if item["kind"] == "state_point":
            L += [f"@ state_point {item['target']} point {i}\nverdict: " for i in item["todo"]]
        else:
            L.append(f"@ {item['kind']} {item['target']}\nverdict: ")
        L.append("")
    return "\n".join(L) + "\n"


def import_sheet(con, ucon, text: str) -> dict:
    """Store every filled verdict of a sheet. Returns counts; a bad verdict is reported, not stored."""
    stored, problems, cur = 0, [], None
    for line in text.splitlines():
        m = re.match(r"^@ (\w+) (\d+)(?: point (\d+))?\s*$", line)
        if m:
            cur = m.groups()
            continue
        m = re.match(r"^verdict:\s*(\S*)\s*(.*)$", line)
        if not (m and cur):
            continue
        verdict, note = m.groups()
        kind, target, point = cur
        cur = None
        if not verdict:
            continue
        if verdict not in ("right", "wrong", "unsure", "hollow") or (verdict == "hollow" and kind != "state_point"):
            problems.append(f"{kind} {target}: {verdict!r} is not a verdict here")
            continue
        full = f"point {point}" + (f": {note}" if note else "") if point else (note or None)
        add_audit(ucon, kind, int(target), verdict, full, world_con=con)
        stored += 1
    return {"stored": stored, "problems": problems}


# ----------------------------------------------------------------- report --
def _latest(ucon, kind) -> dict:
    out = {}
    for r in ucon.execute("SELECT target_id, verdict, note FROM audits WHERE kind = ? ORDER BY id", (kind,)):
        if kind == "state_point":
            m = POINT.match(r["note"] or "")
            if m:
                out[(r["target_id"], int(m.group(1)))] = r["verdict"]
        else:
            out[r["target_id"]] = r["verdict"]
    return out


def report(con, ucon) -> dict:
    links, threads, points = _latest(ucon, "link"), _latest(ucon, "thread"), _latest(ucon, "state_point")
    lr = sum(v == "right" for v in links.values())
    lw = sum(v == "wrong" for v in links.values())
    tw = sum(v == "wrong" for v in threads.values())
    tr = sum(v == "right" for v in threads.values())
    ph = sum(v == "hollow" for v in points.values())
    pjudged = sum(v in ("right", "hollow", "wrong") for v in points.values())
    full = [vid for vid in {k[0] for k in points}
            if len([1 for k in points if k[0] == vid]) >= len(json.loads(con.execute(
                "SELECT state_points FROM thread_versions WHERE id = ?", (vid,)).fetchone()[0]))]
    wrong_links = []
    for lid, v in links.items():
        if v == "wrong":
            r = con.execute("SELECT event_id, thread_id, invalidated_at FROM event_threads WHERE id = ?", (lid,)).fetchone()
            if r and r["invalidated_at"] is None:
                wrong_links.append(f"wp correct unlink {r['event_id']} {r['thread_id']} --revise-state")
    spurious = [f"wp correct reject-thread {t}" for t, v in threads.items() if v == "wrong"
                and con.execute("SELECT status FROM threads WHERE id = ?", (t,)).fetchone()[0] == "active"]
    need, of = BARS["link"]
    return {
        "links": {"right": lr, "wrong": lw, "unsure": len(links) - lr - lw,
                  "precision": round(lr / (lr + lw), 4) if lr + lw else None,
                  "bar": f"at least {need} of {of} right", "met": (lr + lw) >= of and lr >= need * (lr + lw) / of},
        "threads": {"right": tr, "spurious": tw, "unsure": len(threads) - tr - tw,
                    "spurious_share": round(tw / (tr + tw), 4) if tr + tw else None,
                    "bar": "at most one in five spurious", "met": (tr + tw) > 0 and tw / (tr + tw) <= BARS["thread"]},
        "state_points": {"judged": pjudged, "hollow": ph, "wrong": sum(v == "wrong" for v in points.values()),
                         "hollow_share": round(ph / pjudged, 4) if pjudged else None,
                         "versions": len(full),
                         "bar": "at most one point in ten hollow, over 20 versions",
                         "met": len(full) >= 20 and pjudged > 0 and ph / pjudged <= BARS["state_point"]},
        "suggested_corrections": wrong_links + spurious}


def render(rep: dict) -> str:
    L, x = ["== Audit report (your verdicts in user.db.audits)"], rep["links"]
    L.append(f"links: {x['right']} right, {x['wrong']} wrong, {x['unsure']} unsure; precision {x['precision']};"
             f" bar {x['bar']}: {'met' if x['met'] else 'not met'}")
    x = rep["threads"]
    L.append(f"new threads: {x['right']} right, {x['spurious']} spurious, {x['unsure']} unsure; spurious share"
             f" {x['spurious_share']}; bar {x['bar']}: {'met' if x['met'] else 'not met'}")
    x = rep["state_points"]
    L.append(f"state points: {x['judged']} judged in {x['versions']} versions, {x['hollow']} hollow, {x['wrong']} wrong;"
             f" hollow share {x['hollow_share']}; bar {x['bar']}: {'met' if x['met'] else 'not met'}")
    if rep["suggested_corrections"]:
        L += ["", "Corrections your verdicts suggest (not applied):"] + [f"  {c}" for c in rep["suggested_corrections"]]
    return "\n".join(L)
