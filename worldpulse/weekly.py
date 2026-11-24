"""M2-8 weekly review (plan 7.2 `wp weekly`, task M2-8).

    digest   code    what accumulated since each topic's narrative was written: new threads, thread
                     states that replaced or dropped a point; plus threads that look like duplicates
                     (same topic, same subject), quiet threads, alias clashes, topic suggestions
    propose  synth   for a topic whose evidence crossed the trigger, a narrative proposal
                     (prompts/narrative.md), stored through the store (invariant 12: every sentence
                     cites an event or thread of the topic; nothing becomes current)
    packet   code    curation/review/weekly-<year>-W<week>.md, decided with `wp review`

A narrative proposal is triggered by evidence, not by the calendar: a new thread in the topic, or
`revised_versions` or more thread versions in the topic that replaced or dropped a point, since
the current narrative was recorded. A topic with an undecided proposal is not proposed again.
Merges, dormancy and alias clashes are listed for the user with the command that applies each;
nothing in the packet is applied by this module.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from . import cards, corrections, db, llm, structure, verify
from .pipeline import Counts, llm_options
from .store import CITATION, THREAD_CITATION, InvariantError, Store, narrative_sentences

log = logging.getLogger("worldpulse.weekly")

PROMPT = "narrative"
REVIEW_DIR = db.ROOT / "curation" / "review"


@dataclass(frozen=True)
class Config:
    revised_versions: int = 3      # thread versions in a topic that replaced or dropped a point -> propose
    quiet_days: int = 30           # an active thread with no event for this long is listed as quiet
    events_per_topic: int = 15     # recent unattached events shown to the model
    event_days: int = 21           # ... from this many days back
    card_recent: int = 4
    workers: int = 3
    llm: dict = field(default_factory=dict)


# ----------------------------------------------------------------- digest --
def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().lower())


def digest(con: sqlite3.Connection, cfg: Config = Config()) -> dict:
    names = {r["id"]: r["name"] for r in con.execute("SELECT id, name FROM topics")}
    narr = {r["topic_id"]: r for r in con.execute(
        "SELECT topic_id, narrative, recorded_at, confirmed_by_human FROM topic_versions WHERE superseded_at IS NULL")}
    pending = {r[0] for r in con.execute("SELECT topic_id FROM narrative_proposals WHERE decision IS NULL")}
    live = con.execute("SELECT id, topic_id, title, created_at FROM threads WHERE status = 'active'"
                       " AND merged_into IS NULL ORDER BY id").fetchall()
    revised = defaultdict(list)
    for r in con.execute(
            "SELECT v.id, v.thread_id, v.state_points, v.recorded_at, th.topic_id,"
            " (SELECT p.state_points FROM thread_versions p WHERE p.thread_id = v.thread_id AND p.id < v.id"
            "  ORDER BY p.id DESC LIMIT 1) AS prev"
            " FROM thread_versions v JOIN threads th ON th.id = v.thread_id"
            " WHERE th.status = 'active' AND th.merged_into IS NULL"):
        if r["prev"] is None:
            continue
        before, after = set(json.loads(r["prev"])), set(json.loads(r["state_points"]))
        if before - after:
            revised[r["topic_id"]].append({"version": r["id"], "thread": r["thread_id"], "at": r["recorded_at"]})
    topics = []
    for tid, n in narr.items():
        new_threads = [r["id"] for r in live if r["topic_id"] == tid and r["created_at"] > n["recorded_at"]]
        rev = [x for x in revised.get(tid, []) if x["at"] > n["recorded_at"]]
        triggered = bool(new_threads) or len(rev) >= cfg.revised_versions
        topics.append({"topic": tid, "name": names[tid], "written": n["recorded_at"], "confirmed": bool(n["confirmed_by_human"]),
                       "new_threads": new_threads, "revised_versions": [x["version"] for x in rev],
                       "triggered": triggered and tid not in pending, "pending_proposal": tid in pending})
    subj = defaultdict(set)
    for r in con.execute("SELECT thread_id, entity_id FROM thread_entities WHERE removed_at IS NULL AND role = 'subject'"):
        subj[r[0]].add(r[1])
    ent_names = {r["id"]: r["name"] for r in con.execute("SELECT id, name FROM entities")}
    merges = []
    for i, a in enumerate(live):
        for b in live[i + 1:]:
            shared = subj[a["id"]] & subj[b["id"]]
            if a["topic_id"] == b["topic_id"] and shared:
                merges.append({"keep": a["id"], "absorb": b["id"], "titles": [a["title"], b["title"]],
                               "topic": names[a["topic_id"]], "shared": sorted(ent_names[e] for e in shared)})
    newest = con.execute("SELECT MAX(occurred_at) FROM events WHERE retired_at IS NULL").fetchone()[0]
    quiet = []
    if newest:
        cut = (date.fromisoformat(newest[:10]) - timedelta(days=cfg.quiet_days)).isoformat()
        for r in con.execute(
                "SELECT th.id, th.title, MAX(e.occurred_at) last FROM threads th JOIN event_threads l ON l.thread_id ="
                " th.id AND l.kind = 'formal' AND l.invalidated_at IS NULL JOIN events e ON e.id = l.event_id"
                " AND e.retired_at IS NULL WHERE th.status = 'active' AND th.merged_into IS NULL GROUP BY th.id"):
            if (r["last"] or "")[:10] < cut:
                quiet.append({"thread": r["id"], "title": r["title"], "last_event": (r["last"] or "")[:10]})
    owners = defaultdict(set)
    for r in con.execute("SELECT id, aliases FROM entities"):
        for a in json.loads(r["aliases"]):
            owners[_norm(a)].add(r["id"])
    clashes = [{"alias": a, "entities": sorted(ent_names[e] for e in es)} for a, es in sorted(owners.items())
               if len(es) > 1]
    sugg = defaultdict(lambda: {"count": 0, "domain": None, "examples": []})
    for r in con.execute("SELECT s.name, s.domain, s.reason, ri.title FROM topic_suggestions s JOIN raw_items ri"
                         " ON ri.id = s.raw_item_id ORDER BY s.id"):
        x = sugg[r["name"]]
        x["count"] += 1
        x["domain"] = x["domain"] or r["domain"]
        if len(x["examples"]) < 3:
            x["examples"].append(r["title"])
    return {"topics": topics, "merges": merges, "quiet": quiet, "alias_clashes": clashes,
            "topic_suggestions": [{"name": k, **v} for k, v in sorted(sugg.items(), key=lambda kv: -kv[1]["count"])]}


# ---------------------------------------------------------------- propose --
def check_narrative_reply(obj, v: dict) -> list[str]:
    if not isinstance(obj, dict) or "narrative" not in obj:
        return ['the reply must be {"narrative": "...", ...} or {"narrative": null, "reason": "..."}']
    text = obj["narrative"]
    if text is None:
        return []
    if not isinstance(text, str) or not text.strip():
        return ['"narrative" must be text or null']
    p = []
    sents = narrative_sentences(text)
    if not 2 <= len(sents) <= 4:
        p.append(f"the narrative has {len(sents)} sentences; it must have two to four")
    for i, s in enumerate(sents, 1):
        if not (CITATION.search(s) or THREAD_CITATION.search(s)):
            p.append(f"sentence {i} cites no event or thread")
    if re.search(r"\[T\d+\]", text):
        p.append("write thread citations as [T#7], not [T7]")
    bad_e = {int(x) for x in CITATION.findall(text)} - v["_events"]
    bad_t = {int(x) for x in THREAD_CITATION.findall(text)} - v["_threads"]
    if bad_e:
        p.append(f"events {sorted(bad_e)} are not events of this topic shown above")
    if bad_t:
        p.append(f"threads {sorted(bad_t)} are not threads of this topic")
    if not isinstance(obj.get("rationale"), str) or not obj["rationale"].strip():
        p.append('"rationale" is missing')
    return p


def _topic_input(con, d: dict, cfg: Config) -> dict:
    tid = d["topic"]
    threads = [r[0] for r in con.execute("SELECT id FROM threads WHERE topic_id = ? AND status = 'active'"
                                         " AND merged_into IS NULL ORDER BY id", (tid,))]
    newest = con.execute("SELECT MAX(occurred_at) FROM events WHERE retired_at IS NULL").fetchone()[0] or ""
    since = (date.fromisoformat(newest[:10]) - timedelta(days=cfg.event_days)).isoformat() if newest else ""
    loose = [r[0] for r in con.execute(
        "SELECT e.id FROM events e WHERE e.topic_id = ? AND e.retired_at IS NULL AND e.occurred_at >= ? AND NOT EXISTS"
        " (SELECT 1 FROM event_threads l JOIN threads th ON th.id = l.thread_id WHERE l.event_id = e.id"
        "  AND l.kind = 'formal' AND l.invalidated_at IS NULL AND th.status = 'active')"
        " ORDER BY e.occurred_at DESC, e.id DESC LIMIT ?", (tid, since, cfg.events_per_topic))]
    held = {r[0] for r in con.execute(
        "SELECT l.event_id FROM event_threads l WHERE l.invalidated_at IS NULL AND l.thread_id IN"
        f" ({','.join('?' * len(threads))})", threads)} if threads else set()
    shown_facts = set()
    card_text = []
    for t in threads:
        c = cards.thread_card(con, t, recent=cfg.card_recent)
        card_text.append(c)
        shown_facts |= {int(x) for x in CITATION.findall(c)}
    cur = con.execute("SELECT narrative FROM topic_versions WHERE topic_id = ? AND superseded_at IS NULL",
                      (tid,)).fetchone()[0]
    trig = []
    if d["new_threads"]:
        trig.append("new threads: " + ", ".join(f"T{t}" for t in d["new_threads"]))
    if d["revised_versions"]:
        trig.append(f"{len(d['revised_versions'])} thread state revisions that replaced or dropped a point")
    lines = cards.event_lines(con, loose) if loose else {}
    topic_events = {r[0] for r in con.execute("SELECT id FROM events WHERE topic_id = ? AND retired_at IS NULL", (tid,))}
    return {"topic": d["name"], "written": d["written"][:10], "current": cur,
            "threads": "\n\n".join(card_text) or "(none)",
            "events": "\n".join(lines[e] for e in loose) or "(none)", "trigger": "; ".join(trig) or "(none)",
            "_topic": tid, "_threads": set(threads),
            "_events": (set(loose) | (shown_facts & topic_events) | (held & topic_events))}


def check_sentences(con: sqlite3.Connection, run_id: int | None, texts: list[str], *, writer: str | None = None,
                    meter=None) -> list[list[dict]]:
    """The verifier on each sentence of each narrative: [[{sentence, verdict, problem}]]. A cited thread
    stands for its current points, which were checked when they were written."""
    items, where = [], []
    for k, text in enumerate(texts):
        for s in narrative_sentences(text):
            blk = verify.source_block(con, s)
            for t in dict.fromkeys(THREAD_CITATION.findall(s)):
                v = con.execute("SELECT state_points FROM thread_versions WHERE thread_id = ? AND superseded_at IS NULL",
                                (t,)).fetchone()
                if v:
                    blk += f"\n  [T#{t}] the thread's own points, each checked against its sources:\n" + \
                        "\n".join("    " + p for p in json.loads(v[0]))
            items.append((THREAD_CITATION.sub("", s), blk))
            where.append((k, s))
    out: list[list[dict]] = [[] for _ in texts]
    for (k, s), r in zip(where, verify.verify(con, run_id, items, writer=writer, meter=meter)):
        out[k].append({"sentence": s, "verdict": (r or {}).get("verdict", "none"),
                       "problem": (r or {}).get("problem") or ("" if r else "the checker gave no answer")})
    return out


def propose(con: sqlite3.Connection, run_id: int, dig: dict, cfg: Config = Config(), counts=None) -> list[dict]:
    """One synth call per triggered topic; valid proposals are stored. Returns one record per topic asked."""
    c = counts if isinstance(counts, Counts) else Counts()
    meter = c.metered()
    store = Store(con)
    todo = [d for d in dig["topics"] if d["triggered"]]
    c["topics_triggered"] += len(todo)
    if not todo:
        return []
    batch = [_topic_input(con, d, cfg) for d in todo]
    results = llm.complete_many(con, run_id, PROMPT, batch, check_narrative_reply, workers=cfg.workers,
                                meter=meter, **llm_options(cfg, PROMPT))
    texts = [r["narrative"] for r in results if r and r["narrative"]]
    checked = iter(check_sentences(con, run_id, texts, meter=meter))
    out = []
    for d, b, res in zip(todo, batch, results):
        rec = {"topic": d["topic"], "name": d["name"], "proposal": None, "reason": None, "faults": []}
        if res and res["narrative"]:
            rec["faults"] = [x for x in next(checked) if x["verdict"] != "supported"]
            c["sentences_flagged"] += len(rec["faults"])
        if res is None:
            c["pending"] += 1
            rec["reason"] = "no valid reply; asked again next week"
        elif res["narrative"] is None:
            c["no_revision"] += 1
            rec["reason"] = res.get("reason")
        else:
            try:
                rec["proposal"] = store.add_narrative_proposal(run_id, d["topic"], res["narrative"].strip(),
                                                               res["rationale"].strip(), res.get("evidence") or {})
                c["proposals"] += 1
            except InvariantError as err:
                c["write_failed"] += 1
                rec["reason"] = f"not stored: {err}"
        out.append(rec)
    if isinstance(counts, dict):
        counts.update(c.out())
    return out


# ----------------------------------------------------------------- packet --
def packet(con: sqlite3.Connection, dig: dict, proposals: list[dict], *, week: str) -> str:
    L = [f"# WorldPulse weekly review, {week}", "",
         "Decide each item. Nothing here is applied until you do. Narrative proposals: `wp review accept ID`,"
         " `wp review edit ID \"text\"`, `wp review reject ID`. Everything else: the command shown.", ""]
    faults = {r["proposal"]: r.get("faults", []) for r in proposals if r["proposal"]}
    open_p = con.execute("SELECT p.id, p.topic_id, p.narrative, p.rationale, t.name, v.narrative cur FROM"
                         " narrative_proposals p JOIN topics t ON t.id = p.topic_id LEFT JOIN topic_versions v ON"
                         " v.topic_id = p.topic_id AND v.superseded_at IS NULL WHERE p.decision IS NULL"
                         " ORDER BY p.id").fetchall()
    L += [f"## Narrative proposals ({len(open_p)} open)", ""]
    for p in open_p:
        L += [f"### Proposal {p['id']} · {p['name']}", "", f"Why: {p['rationale']}", "", "Current:", "",
              f"> {p['cur']}", "", "Proposed:", "", f"> {p['narrative']}", ""]
        if p["id"] in faults:
            L += ([f"Checker: {f['verdict']}: {f['problem']} (\"{f['sentence'][:90]}…\")" for f in faults[p["id"]]]
                  or ["Checker: every sentence is supported by its sources."]) + [""]
        else:
            L += ["Checker: not run on this one (proposed earlier).", ""]
    asked = [r for r in proposals if r["proposal"] is None]
    if asked:
        L += ["Topics reviewed with no proposal:", ""] + [f"- {r['name']}: {r['reason']}" for r in asked] + [""]
    L += [f"## Possible duplicate threads ({len(dig['merges'])})", "",
          "Same topic, same subject. Merge only if they are one story."] + [""]
    for m in dig["merges"]:
        L.append(f"- T{m['keep']} \"{m['titles'][0]}\" and T{m['absorb']} \"{m['titles'][1]}\" ({m['topic']};"
                 f" subject {', '.join(m['shared'])}): `wp correct merge-threads {m['keep']} {m['absorb']}`")
    L += ["", f"## Quiet threads ({len(dig['quiet'])})", ""]
    L += [f"- T{q['thread']} \"{q['title']}\", last event {q['last_event']}" for q in dig["quiet"]] or ["- none"]
    L += ["", f"## Alias clashes ({len(dig['alias_clashes'])})", "", "One alias names several entities; matching"
          " picks one of them."] + [""]
    L += [f"- \"{a['alias']}\": {', '.join(a['entities'])}" for a in dig["alias_clashes"]] or ["- none"]
    L += ["", f"## Topic suggestions from triage ({len(dig['topic_suggestions'])})", "",
          "New topics are decided in M4; listed here so they are seen."] + [""]
    for s in dig["topic_suggestions"]:
        L.append(f"- {s['name']} ({s['domain'] or 'no domain'}; {s['count']} item(s)), e.g. "
                 + "; ".join(f"\"{e}\"" for e in s["examples"]))
    return "\n".join(L) + "\n"


def run_weekly(con: sqlite3.Connection, cfg: Config = Config(), *, out_dir: Path | None = None) -> dict:
    store = Store(con)
    p = llm.load_prompt(PROMPT)
    dig = digest(con, cfg)
    run_id = store.start_run("weekly", llm.model_for(p.tier), p.version, note="wp weekly")
    c = Counts()
    store.stage_start(run_id, "weekly")
    recs = propose(con, run_id, dig, cfg, c)
    store.stage_end(run_id, "weekly", c.out())
    store.end_run(run_id)
    iso = date.today().isocalendar()
    week = f"{iso[0]}-W{iso[1]:02d}"
    out_dir = Path(out_dir or REVIEW_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"weekly-{week}.md"
    path.write_text(packet(con, dig, recs, week=week))
    return {"run_id": run_id, "packet": str(path), "counts": c.out(), "topics": recs,
            "merges": len(dig["merges"]), "quiet": len(dig["quiet"]), "alias_clashes": len(dig["alias_clashes"])}


# ----------------------------------------------------------------- review --
def open_proposals(con: sqlite3.Connection) -> list[sqlite3.Row]:
    return con.execute("SELECT p.*, t.name topic FROM narrative_proposals p JOIN topics t ON t.id = p.topic_id"
                       " WHERE p.decision IS NULL ORDER BY p.id").fetchall()


def decide(world: sqlite3.Connection, user: sqlite3.Connection, proposal_id: int, decision: str, *,
           narrative: str | None = None, reason: str = "") -> dict:
    """The user's decision on a proposal, under a human run, recorded in user.db.corrections."""
    if decision not in ("accepted", "edited", "rejected"):
        raise corrections.CorrectionError(f"unknown decision {decision!r}")
    s = Store(world)
    p = world.execute("SELECT topic_id FROM narrative_proposals WHERE id = ?", (proposal_id,)).fetchone()
    if p is None:
        raise corrections.CorrectionError(f"narrative proposal {proposal_id} does not exist")
    run = s.start_run("human", corrections.RUN_MODEL, corrections.RUN_VERSION, note=f"wp review {decision} {proposal_id}")
    try:
        vid = s.decide_narrative_proposal(run, proposal_id, decision, narrative=narrative, rationale=reason or None)
    except InvariantError:
        s.end_run(run, note=json.dumps({"failed": decision, "proposal": proposal_id}))
        raise
    s.end_run(run)
    cur = user.execute("INSERT INTO corrections (target_type, target_id, note, created_at, resolved_at)"
                       " VALUES ('topic', ?, ?, ?, ?)",
                       (p["topic_id"], f"narrative proposal {proposal_id} {decision}" + (f": {reason}" if reason else ""),
                        db.now(), db.now()))
    return {"run_id": run, "version_id": vid, "correction_id": cur.lastrowid}
