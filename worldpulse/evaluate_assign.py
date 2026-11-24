"""wp eval-assign: replay the assign stage (M2-4) on a date split and score it (plan 7.6 a).

    run(...) -> dict                   build the scratch replays, run the stage, score, save JSON
    render(result) -> str              the text report
    adjudicate(...) -> dict            blind synth-tier judgment of the disagreements (prompts/adjudicate_links.md)
    write_corrections(...)             the adjudication as curation/gold_thread_corrections_v1.json

The setting. Threads, their links and subjects as of the cutoff (2026-11-05, the routing
split); every live event that occurred after it is routed and offered to the stage, which
writes its judgments and links in a scratch database. The truth is world.db's formal links
("the draft"), optionally corrected by a blind adjudication (`corrections`).

The scratch database (one per card variant, `out_dir`/<variant>.db) is a copy of world.db
(opened read-only), reduced to the first week:
- every link of a later event is deleted. This is plain SQL on the disposable copy: the
  store rightly refuses to delete links, and its unlink is blocked by state points that
  cite later events. world.db is never written;
- a thread with no formal event by the cutoff did not exist yet: it is set dormant, so
  routing skips it (its later events are counted apart, not scored for recall);
- a thread's participants are cut to the entities of its first-week events (they were
  drafted with the whole window in view); subjects are kept: the stage needs them;
- thread cards are built with as_of = cutoff, so no stored state point reaches the prompt.
  The `scope` variant keeps the scope note (cards judgment="scope"); `bare` has neither.
  structure.assign builds its cards itself with no as_of, so run_stage swaps in a wrapper
  of cards.thread_card for the duration of the call (see _cards_as_of).

Model calls are logged in the scratch copy and harvested into `out_dir`/calls.db, which
seeds the cache of the next replay and which `wp cost --db` reads.

Scores. precision: of the formal links made, the share whose thread is a member thread of
the event; recall: of later events with a member thread that existed at the cutoff, the
share formally linked to it. Overall, the three focus domains pooled, each domain; on all,
tune (odd) and held-out (even) days. With corrections, membership of (event, thread) is the
adjudicator's yes / no; `unclear` pairs are left out of both numbers (counted).
"""
from __future__ import annotations

import json
import os
import sqlite3
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import cards, db, evaluate, llm, pipeline, structure
from .cards import within
from .store import Store

CUTOFF = structure.CUTOFF
FOCUS = ("AI Technology", "AI Finance & Investment", "Medical AI")
OUT_DIR = evaluate.EVAL_DIR / "assign"
LEDGER = "calls.db"
CORRECTIONS = db.ROOT / "curation" / "gold_thread_corrections_v1.json"
SUBJECTS_V2 = db.ROOT / "curation" / "thread_subjects_v2.json"
VARIANTS = {"scope": "scope", "bare": "none"}     # variant -> cards.thread_card(judgment=...)
VARIANT_TEXT = {"scope": "scope notes, no state points", "bare": "neither scope notes nor state points"}
ADJ_PROMPT = "adjudicate_links"
ADJ_EVENTS_PER_CALL = 6
ADJ_FACTS = 20               # FACTS lines on an adjudication card (the longest thread has 14 events)
ANSWERS = ("yes", "no", "unclear")
CAVEAT = ("The draft links, thread subjects and scope notes were drafted by a model with the whole window in view"
          " and never reviewed by a person; the adjudication is a second model's judgment, also unreviewed.")


# ------------------------------------------------------------------ world --
def ro(path: Path | str) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


@dataclass
class World:
    """What scoring needs from world.db, read once."""
    cutoff: str
    draft: dict[int, int]                  # live event -> its formal thread (one per event in this data)
    later: list[int]                       # live events after the cutoff
    born: set[int]                         # active threads with a formal event by the cutoff
    events: dict[int, dict]                # event -> {title, day, topic_id, domain}
    threads: dict[int, dict]               # thread -> {title, topic_id}

    @classmethod
    def load(cls, world: sqlite3.Connection, cutoff: str = CUTOFF) -> "World":
        events = {r["id"]: {"title": r["title"], "day": (r["occurred_at"] or "")[:10], "topic_id": r["topic_id"],
                            "domain": r["domain"], "occurred_at": r["occurred_at"]}
                  for r in world.execute("SELECT e.id, e.title, e.occurred_at, e.topic_id, d.name AS domain"
                                         " FROM events e JOIN topics t ON t.id = e.topic_id"
                                         " JOIN domains d ON d.id = t.domain_id WHERE e.retired_at IS NULL")}
        links = structure._formal_links(world)
        draft = dict(links)
        if len(draft) != len(links):
            raise ValueError("an event has more than one formal thread; the assign evaluation assumes one")
        later = sorted(e for e, x in events.items() if not within(x["occurred_at"], cutoff))
        born = {t for e, t in draft.items() if within(events[e]["occurred_at"], cutoff)}
        threads = {r["id"]: {"title": r["title"], "topic_id": r["topic_id"]}
                   for r in world.execute("SELECT id, title, topic_id FROM threads")}
        return cls(cutoff, draft, later, born, events, threads)


@dataclass
class Truth:
    """Membership of (event, thread): the draft, overridden by adjudicated verdicts."""
    draft: dict[int, int]
    born: set[int]
    verdicts: dict[tuple[int, int], str] = field(default_factory=dict)    # (event, thread) -> yes | no | unclear
    name: str = "draft"

    def member(self, e: int, t: int) -> bool | None:
        v = self.verdicts.get((e, t))
        if v is not None:
            return {"yes": True, "no": False}.get(v)
        return self.draft.get(e) == t

    def threads(self, e: int) -> set[int]:
        """Threads the event belongs to (any, born or not)."""
        out = {t for (ee, t), v in self.verdicts.items() if ee == e and v == "yes"}
        d = self.draft.get(e)
        if d is not None and self.member(e, d):
            out.add(d)
        return out

    def unclear(self, e: int) -> bool:
        """No member thread, and some pair of the event is unclear: left out of recall."""
        return not self.threads(e) and any(ee == e and v == "unclear" for (ee, _), v in self.verdicts.items())


def load_corrections(path: Path | str | None) -> dict[tuple[int, int], str] | None:
    if path is None or not Path(path).exists():
        return None
    doc = json.loads(Path(path).read_text())
    return {(c["event_id"], c["thread_id"]): c["answer"] for c in doc["cases"] if c.get("answer") in ANSWERS}


# ---------------------------------------------------------------- scratch --
def _drop(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def _cache_key(c) -> tuple:
    return (c["prompt_name"], c["prompt_version"], c["model"], evaluate._variant(c), c["input_hash"])


def seed_cache(con: sqlite3.Connection, sources) -> int:
    """Copy the successful llm_calls of `sources` (connections) into `con`'s cache, skipping ones it has."""
    store = Store(con)
    have = {_cache_key(c) for c in con.execute("SELECT * FROM llm_calls WHERE ok = 1")}
    n = 0
    with store.tx():
        for src in sources:
            for c in src.execute("SELECT * FROM llm_calls WHERE ok = 1"):
                k = _cache_key(c)
                if k in have:
                    continue
                have.add(k)
                store.log_llm_call(run_id=None, tier=c["tier"], model=c["model"], prompt_name=c["prompt_name"],
                                   prompt_version=c["prompt_version"], input_hash=c["input_hash"],
                                   output=c["output"], ok=True, input_tokens=c["input_tokens"],
                                   output_tokens=c["output_tokens"], cost_usd=c["cost_usd"],
                                   duration_ms=c["duration_ms"], variant=evaluate._variant(c))
                n += 1
    return n


def build_scratch(world: sqlite3.Connection, path: Path, *, cutoff: str = CUTOFF,
                  extra_cache=()) -> tuple[sqlite3.Connection, dict]:
    """A copy of `world` reduced to the first week (module doc). Returns (connection, info).
    `world` is only read; `extra_cache`: connections whose successful calls seed the cache."""
    path = Path(path)
    if path.resolve() in {Path(db.WORLD_DB).resolve(), Path(db.USER_DB).resolve()}:
        raise ValueError(f"{path}: the scratch database may not be world.db or user.db")
    _drop(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    dst = sqlite3.connect(path)
    world.backup(dst)
    dst.close()
    con = db.world(path)
    store = Store(con)
    occurred = {r[0]: r[1] for r in con.execute("SELECT id, occurred_at FROM events")}
    later = sorted(e for e, ts in occurred.items() if not within(ts, cutoff))
    judged = con.execute(f"SELECT COUNT(*) FROM assignment_judgments WHERE event_id IN ({structure._in(later)})",
                         later).fetchone()[0] if later else 0
    if judged:
        raise ValueError(f"{judged} assignment judgments of later events exist; the replay assumes none")
    run = store.start_run("human", "none", "eval-assign-setup", note=f"assign replay: threads as of {cutoff}")
    info = {"cutoff": cutoff, "later_events": len(later), "links_removed": 0, "threads_not_born": [],
            "participants_removed": 0}
    with store.tx():
        if later:
            info["links_removed"] = con.execute(
                f"DELETE FROM event_threads WHERE event_id IN ({structure._in(later)})", later).rowcount
    first = defaultdict(set)
    for r in con.execute("SELECT et.thread_id, et.event_id FROM event_threads et JOIN events e ON e.id = et.event_id"
                         " WHERE et.kind = 'formal' AND et.invalidated_at IS NULL AND e.retired_at IS NULL"):
        first[r[0]].add(r[1])
    ents = defaultdict(set)
    for r in con.execute("SELECT event_id, entity_id FROM event_entities"):
        ents[r[0]].add(r[1])
    for t in [r[0] for r in con.execute("SELECT id FROM threads WHERE status = 'active' AND merged_into IS NULL"
                                        " ORDER BY id")]:
        if not first.get(t):
            store.set_thread_status(run, t, "dormant", f"no event by {cutoff} (assign replay)")
            info["threads_not_born"].append(t)
            continue
        roles = store.thread_entities(t)
        seen = set().union(*(ents[e] for e in first[t]))
        subj = {e for e, r in roles.items() if r == "subject"}
        part = {e for e, r in roles.items() if r == "participant"}
        keep = part & seen
        if keep != part:
            store.set_thread_entities(run, t, subj, keep, reason=f"participants seen by {cutoff} (assign replay)")
            info["participants_removed"] += len(part - keep)
    store.end_run(run)
    info["cache_seeded"] = seed_cache(con, extra_cache)
    return con, info


@contextmanager
def _cards_as_of(cutoff: str, judgment: str):
    """Every card built inside is as of `cutoff`, with EARLIER JUDGMENT per `judgment`."""
    orig = cards.thread_card

    def card(con, thread_id, **kw):
        kw.setdefault("as_of", cutoff)
        kw.setdefault("judgment", judgment)
        return orig(con, thread_id, **kw)

    cards.thread_card = card
    try:
        yield
    finally:
        cards.thread_card = orig


def stage_model(cfg: structure.Config) -> tuple[str, str]:
    p = llm.load_prompt(structure.ASSIGN_PROMPT)
    o = cfg.llm.get(structure.ASSIGN_PROMPT) or {}
    return o.get("model") or llm.model_for(p.tier), p.version


def run_stage(con: sqlite3.Connection, cfg: structure.Config, *, cutoff: str, judgment: str,
              event_ids, counts: pipeline.Counts | None = None, run_id: int | None = None) -> tuple[list[dict], dict]:
    """structure.assign over `event_ids` in the scratch database, cards as of the cutoff."""
    store = Store(con)
    model, version = stage_model(cfg)
    own_run = run_id is None
    if own_run:
        run_id = store.start_run("daily", model, version, note=f"assign replay, cards judgment={judgment}")
    c = counts if counts is not None else pipeline.Counts()
    store.stage_start(run_id, "assign")
    with _cards_as_of(cutoff, judgment):
        plans = structure.assign(con, run_id, cfg, c, event_ids=event_ids)
    store.stage_end(run_id, "assign", c.out())
    if own_run:
        store.end_run(run_id)
    return plans, c.out()


def plans_from_db(con: sqlite3.Connection, event_ids) -> dict[int, dict]:
    """The latest judgment of each event, as plans (the downgrade marker is not stored)."""
    out = {}
    ids = set(event_ids)
    for r in con.execute("SELECT * FROM assignment_judgments ORDER BY id"):
        if r["event_id"] in ids:
            out[r["event_id"]] = {"event": r["event_id"], "decision": r["decision"], "thread": r["thread_id"],
                                  "confidence": r["confidence"], "reason": r["reason"]}
    return out


def harvest(con: sqlite3.Connection, watermark: int, ledger: sqlite3.Connection, label: str) -> int:
    rows = con.execute("SELECT * FROM llm_calls WHERE id > ? ORDER BY id", (watermark,)).fetchall()
    if not rows:
        return 0
    st = Store(ledger)
    models = sorted({r["model"] for r in rows})
    versions = sorted({r["prompt_version"] for r in rows})
    lrun = st.start_run("daily", ",".join(models), ",".join(versions), note=f"eval-assign {label}")
    for r in rows:
        st.log_llm_call(run_id=lrun, tier=r["tier"], model=r["model"], prompt_name=r["prompt_name"],
                        prompt_version=r["prompt_version"], input_hash=r["input_hash"], output=r["output"],
                        ok=bool(r["ok"]), input_tokens=r["input_tokens"], output_tokens=r["output_tokens"],
                        cost_usd=r["cost_usd"], duration_ms=r["duration_ms"], error=r["error"],
                        variant=r["variant"] or "")
    st.end_run(lrun)
    return len(rows)


# ---------------------------------------------------------------- scoring --
def _ratio(k: int, n: int) -> float | None:
    return round(k / n, 4) if n else None


def _pr(links: dict[int, int], events: list[int], truth: Truth) -> dict:
    """Precision and recall of `links` (event -> thread) over `events`."""
    ev = set(events)
    correct = wrong = unclear_links = 0
    for e, t in links.items():
        if e not in ev:
            continue
        m = truth.member(e, t)
        if m is None:
            unclear_links += 1
        elif m:
            correct += 1
        else:
            wrong += 1
    gold = hit = unborn = unclear = 0
    for e in ev:
        ts = truth.threads(e)
        reach = ts & truth.born
        if not ts:
            unclear += truth.unclear(e)
            continue
        if not reach:
            unborn += 1
            continue
        gold += 1
        hit += links.get(e) in reach
    return {"links": correct + wrong, "correct": correct, "wrong": wrong, "unclear_links": unclear_links,
            "precision": _ratio(correct, correct + wrong), "gold": gold, "hit": hit, "recall": _ratio(hit, gold),
            "unborn": unborn, "unclear_events": unclear}


def scopes(w: World, events: list[int]) -> dict[str, list[int]]:
    out = {"all": list(events), "focus": [e for e in events if w.events[e]["domain"] in FOCUS]}
    for d in sorted({w.events[e]["domain"] for e in w.events}):
        out[d] = [e for e in events if w.events[e]["domain"] == d]
    return out


def parts(w: World, events: list[int]) -> dict[str, list[int]]:
    return {"all": list(events), "tune": [e for e in events if evaluate._tune_day(w.events[e]["day"])],
            "holdout": [e for e in events if not evaluate._tune_day(w.events[e]["day"])]}


def score_links(w: World, links: dict[int, int], truth: Truth) -> dict:
    """{scope: {part: _pr}}."""
    return {s: {p: _pr(links, evs, truth) for p, evs in parts(w, ids).items()}
            for s, ids in scopes(w, w.later).items()}


def links_of(plans: dict[int, dict], *, undo: tuple[str, ...] = ()) -> dict[int, int]:
    """Formal links the plans make; with the downgrades named in `undo` taken back."""
    return {e: p["thread"] for e, p in plans.items()
            if p["decision"] == "attach" or (p.get("downgraded") in undo and p["thread"] is not None)}


HYPOTHETICAL = {"as made": (), "no cross-topic downgrade": ("cross_topic",),
                "no low-confidence downgrade": ("low_confidence",),
                "neither downgrade": ("cross_topic", "low_confidence")}


def evaluate_plans(w: World, plans: dict[int, dict], truth: Truth) -> dict:
    """Scores as made and without each downgrade, decision counts, disagreements."""
    out = {"scores": score_links(w, links_of(plans), truth)}
    out["hypothetical"] = {name: {s: score_links(w, links_of(plans, undo=u), truth)[s]["all"]
                                  for s in ("all", "focus")} for name, u in HYPOTHETICAL.items()}
    dec = Counter(plans[e]["decision"] if e in plans else "pending" for e in w.later)
    out["decisions"] = dict(dec)
    out["by_code_none"] = sum(1 for p in plans.values() if p.get("by_code"))
    out["downgraded"] = dict(Counter(p["downgraded"] for p in plans.values() if p.get("downgraded")))
    # recall the store's topic rule makes unreachable: member threads in another topic than the event
    gold = [e for e in w.later if truth.threads(e) & truth.born]
    cross = [e for e in gold if all(w.threads[t]["topic_id"] != w.events[e]["topic_id"]
                                    for t in truth.threads(e) & truth.born)]
    out["cross_topic_members"] = {"gold": len(gold), "cross_topic": len(cross), "events": cross}
    out["soft_hits"] = sum(1 for e in gold if e in plans and plans[e]["decision"] == "candidate"
                           and plans[e]["thread"] in truth.threads(e))
    out["disagreements"] = disagreements(w, plans, truth)
    return out


def disagreements(w: World, plans: dict[int, dict], truth: Truth) -> list[dict]:
    """Every later event where the stage's formal link (or would-be link, when downgraded) and the truth differ."""
    rows = []
    for e in w.later:
        p = plans.get(e)
        members = truth.threads(e) & truth.born
        linked = p["thread"] if p and (p["decision"] == "attach" or p.get("downgraded")) else None
        if p and p["decision"] == "attach" and truth.member(e, p["thread"]) is False:
            kind = "attached, not a member"
        elif members and (not p or p["decision"] != "attach" or p["thread"] not in members):
            kind = "member missed"
        elif p and p.get("downgraded") and truth.member(e, p["thread"]) is False:
            kind = "downgraded attach, not a member"
        else:
            continue
        rows.append({"event": e, "kind": kind, "title": w.events[e]["title"], "domain": w.events[e]["domain"],
                     "day": w.events[e]["day"], "members": sorted(members), "draft": truth.draft.get(e),
                     "decision": p["decision"] if p else "pending", "thread": p["thread"] if p else None,
                     "would_link": linked, "confidence": p.get("confidence") if p else None,
                     "downgraded": p.get("downgraded") if p else None,
                     "reason": p.get("reason") if p else "no valid reply"})
    return rows


def pairs_to_adjudicate(w: World, plans: dict[int, dict]) -> set[tuple[int, int]]:
    """(event, thread) pairs where stage and draft disagree: the stage attached (or would have,
    before a downgrade) to a thread the draft does not give; the draft gives a thread that
    existed at the cutoff and the stage said none, candidate or another thread."""
    out = set()
    for e in w.later:
        p = plans.get(e)
        if p is None:
            continue
        d = w.draft.get(e)
        if (p["decision"] == "attach" or p.get("downgraded")) and p["thread"] != d:
            out.add((e, p["thread"]))
        if d is not None and d in w.born and not (p["decision"] == "attach" and p["thread"] == d):
            out.add((e, d))
    return out


# -------------------------------------------------------------------- run --
def usage(counts: dict) -> dict:
    g = lambda k: counts.get(f"llm_{k}", 0) or 0  # noqa: E731
    return {"calls": g("calls"), "failed": g("failed"), "cache_hits": g("cache_hits"), "unanswered": g("unanswered"),
            "input_tokens": g("input_tokens"), "output_tokens": g("output_tokens"),
            "model_seconds": round(g("model_ms") / 1000, 1), "cost_usd": round(g("cost_usd"), 4),
            "cached_input_tokens": g("cached_input_tokens"), "cached_output_tokens": g("cached_output_tokens"),
            "cached_cost_usd": round(g("cached_cost_usd"), 4),
            "groups": counts.get("calls", 0), "events_without_call": counts.get("no_candidates", 0)}


def run(world_path: Path | str | None = None, *, variants=tuple(VARIANTS), cfg: structure.Config | None = None,
        cutoff: str = CUTOFF, corrections: Path | str | None = CORRECTIONS, out_dir: Path | str | None = None,
        label: str = "", save: bool = True, echo: Callable[[str], None] = print) -> dict:
    """Replay and score the assign stage for each card variant. Writes only under out_dir."""
    cfg = cfg or structure.Config()
    out_dir = Path(out_dir or OUT_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    world_path = Path(world_path or db.WORLD_DB)
    world = ro(world_path)
    w = World.load(world, cutoff)
    verdicts = load_corrections(corrections)
    truths = {"draft": Truth(w.draft, w.born)}
    if verdicts is not None:
        truths["adjudicated"] = Truth(w.draft, w.born, verdicts, "adjudicated")
    ledger = db.world(out_dir / LEDGER)
    model, version = stage_model(cfg)
    result = {"stage": "assign", "label": label, "started_at": datetime.now().isoformat(timespec="seconds"),
              "cutoff": cutoff, "world": str(world_path), "prompt_version": version, "model": model,
              "config": asdict(cfg), "corrections": str(corrections) if verdicts is not None else None,
              "caveat": CAVEAT, "later_events": len(w.later),
              "draft_later_links": sum(1 for e in w.later if e in w.draft),
              "draft_later_unborn": sum(1 for e in w.later if e in w.draft and w.draft[e] not in w.born),
              "threads": {t: x["title"] for t, x in w.threads.items()}, "variants": {}}
    for name in variants:
        judgment = VARIANTS[name]
        path = out_dir / f"{name}.db"
        echo(f"eval-assign: {name} ({VARIANT_TEXT[name]}): building {path}")
        con, info = build_scratch(world, path, cutoff=cutoff, extra_cache=[ledger])
        live_later = [r[0] for r in con.execute("SELECT event_id FROM event_threads")
                      if r[0] in set(w.later)]
        if live_later:
            raise AssertionError(f"scratch still links later events {live_later[:5]}")
        wm = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
        plans_list, counts = run_stage(con, cfg, cutoff=cutoff, judgment=judgment, event_ids=w.later)
        harvested = harvest(con, wm, ledger, f"{label or 'replay'}:{name}")
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.close()
        plans = {p["event"]: p for p in plans_list}
        v = {"cards": VARIANT_TEXT[name], "scratch": str(path), "setup": info, "counts": counts,
             "usage": usage(counts), "harvested": harvested,
             "plans": {str(e): {k: p.get(k) for k in ("decision", "thread", "relation", "subject", "confidence",
                                                      "reason", "downgraded", "by_code")} for e, p in plans.items()},
             "pairs": sorted(pairs_to_adjudicate(w, plans)),
             "eval": {k: evaluate_plans(w, plans, t) for k, t in truths.items()}}
        result["variants"][name] = v
        u = v["usage"]
        echo(f"  decisions {v['eval']['draft']['decisions']}; {u['calls']} calls, {u['cache_hits']} cached")
    world.close()
    try:
        ledger.execute("PRAGMA journal_mode=DELETE")
    except sqlite3.OperationalError:
        pass
    ledger.close()
    if save:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        p = out_dir / f"assign-{stamp}{('-' + label) if label else ''}.json"
        p.write_text(json.dumps(result, indent=1, ensure_ascii=False, default=list))
        result["file"] = str(p)
    return result


def rescore(result: dict, world_path: Path | str | None = None, corrections: Path | str | None = CORRECTIONS) -> dict:
    """Score a saved result again (no model call), e.g. once the adjudication exists."""
    world = ro(world_path or result["world"])
    w = World.load(world, result["cutoff"])
    world.close()
    verdicts = load_corrections(corrections)
    truths = {"draft": Truth(w.draft, w.born)}
    if verdicts is not None:
        truths["adjudicated"] = Truth(w.draft, w.born, verdicts, "adjudicated")
        result["corrections"] = str(corrections)
    for v in result["variants"].values():
        plans = {int(e): {"event": int(e), **p} for e, p in v["plans"].items()}
        v["eval"] = {k: evaluate_plans(w, plans, t) for k, t in truths.items()}
    return result


# ------------------------------------------------------------- adjudicate --
def check_adjudication(obj, v: dict) -> list[str]:
    if not isinstance(obj, dict) or not isinstance(obj.get("answers"), list):
        return ['the reply must be {"answers": [...]}']
    p, seen = [], set()
    for i, a in enumerate(obj["answers"]):
        e = structure._as_id(a.get("event")) if isinstance(a, dict) else None
        if e not in v["_events"]:
            p.append(f"answers[{i}] names event {a.get('event') if isinstance(a, dict) else a!r}, which was not given")
            continue
        if e in seen:
            p.append(f"event {e} appears more than once")
        seen.add(e)
        if a.get("answer") not in ANSWERS:
            p.append(f"event {e}: answer must be one of {ANSWERS}")
        if not isinstance(a.get("reason"), str) or not a["reason"].strip():
            p.append(f"event {e}: reason is missing")
    missing = sorted(set(v["_events"]) - seen)
    if missing:
        p.append(f"events missing from the reply: {missing}")
    return p


def doubts(path: Path | str = SUBJECTS_V2) -> list[tuple[int, int]]:
    doc = json.loads(Path(path).read_text())
    return [(d["event_id"], d["thread_id"]) for d in doc.get("membership_doubts") or []]


def adjudication_batch(world: sqlite3.Connection, pairs) -> list[dict]:
    """One call per thread and up to ADJ_EVENTS_PER_CALL events. The card leaves out every
    event asked about for that thread, and all EARLIER JUDGMENT, so nothing shows which side
    proposed the pair; events are in id order."""
    by_t = defaultdict(set)
    for e, t in pairs:
        by_t[t].add(e)
    batch = []
    for t in sorted(by_t):
        asked = sorted(by_t[t])
        card = cards.thread_card(world, t, recent=ADJ_FACTS, exclude_events=asked, judgment="none")
        lines = cards.event_lines(world, asked)
        for i in range(0, len(asked), ADJ_EVENTS_PER_CALL):
            chunk = asked[i:i + ADJ_EVENTS_PER_CALL]
            batch.append({"card": card, "events": "\n".join(lines[e] for e in chunk), "_thread": t,
                          "_events": {e: True for e in chunk}})
    return batch


def adjudicate(world: sqlite3.Connection, pairs, ledger: sqlite3.Connection, *, model: str | None = None,
               effort: str | None = None, workers: int = 3) -> dict:
    """{(event, thread): {"answer", "reason"}} from the synth tier (or `model`), plus "_usage"."""
    batch = adjudication_batch(world, sorted(set(pairs)))
    p = llm.load_prompt(ADJ_PROMPT)
    mdl = model or llm.model_for(p.tier)
    store = Store(ledger)
    run_id = store.start_run("daily", mdl, p.version, note="eval-assign: blind adjudication of thread links")
    meter = llm.Meter()
    res = llm.complete_many(ledger, run_id, ADJ_PROMPT, batch, check_adjudication, model=mdl, effort=effort,
                            workers=workers, meter=meter)
    store.end_run(run_id)
    out: dict = {}
    for b, r in zip(batch, res):
        if r is None:
            continue
        for a in r["answers"]:
            e = structure._as_id(a["event"])
            out[(e, b["_thread"])] = {"answer": a["answer"], "reason": a["reason"].strip()}
    out["_usage"] = {"calls": meter.calls, "cache_hits": meter.cache_hits, "failed": meter.failed,
                     "unanswered": meter.unanswered, "input_tokens": meter.input_tokens,
                     "output_tokens": meter.output_tokens, "model_seconds": round(meter.model_ms / 1000, 1),
                     "cost_usd": round(meter.cost_usd, 4), "model": mdl, "prompt_version": p.version,
                     "groups": len(batch)}
    return out


def write_corrections(path: Path | str, world: sqlite3.Connection, answers: dict, origins: dict, *,
                      cutoff: str = CUTOFF, sources: list[str] = ()) -> dict:
    """The adjudication as a gold-corrections file. origins: {(event, thread): [why asked]}."""
    w = World.load(world, cutoff)
    titles = {r[0]: r[1] for r in world.execute("SELECT id, title FROM events")}
    u = answers.get("_usage", {})
    cases = []
    for (e, t) in sorted(k for k in answers if k != "_usage"):
        a = answers[(e, t)]
        cases.append({"event_id": e, "thread_id": t, "event_title": titles.get(e), "thread_title":
                      w.threads.get(t, {}).get("title"), "event_day": w.events.get(e, {}).get("day"),
                      "later": e in set(w.later), "draft_member": w.draft.get(e) == t,
                      "asked_because": sorted(origins.get((e, t), [])), "answer": a["answer"], "reason": a["reason"]})
    unanswered = sorted([list(k) for k in origins if k not in answers])
    doc = {"version": "gold_thread_corrections_v1", "human_reviewed": False,
           "written_by": u.get("model"), "prompt_version": u.get("prompt_version"),
           "note": ("A model's blind correction of a model's draft of thread membership: each (event, thread) pair"
                    " where the assign replay and the drafted links disagree, plus the membership doubts of"
                    " thread_subjects_v2.json. The adjudicator saw the thread's card (its other events, no earlier"
                    " judgment) and the event, and was not told which side proposed the pair. Not applied to"
                    " world.db; not reviewed by a person."),
           "cutoff": cutoff, "sources": list(sources), "counts": dict(Counter(c["answer"] for c in cases)),
           "unanswered": unanswered, "usage": u, "cases": cases}
    Path(path).write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n")
    return doc


# ----------------------------------------------------------------- render --
def _cell(x: dict) -> str:
    p = "  -  " if x["precision"] is None else f"{x['precision']:.3f}"
    r = "  -  " if x["recall"] is None else f"{x['recall']:.3f}"
    return f"P {p} ({x['correct']}/{x['links']})  R {r} ({x['hit']}/{x['gold']})"


def table(result: dict, truth: str, scope_names=None) -> list[str]:
    names = list(result["variants"])
    first = result["variants"][names[0]]["eval"].get(truth)
    if first is None:
        return []
    scope_names = scope_names or [s for s in first["scores"] if result["variants"][names[0]]["eval"][truth]
                                  ["scores"][s]["all"]["gold"] or result["variants"][names[0]]["eval"][truth]
                                  ["scores"][s]["all"]["links"] or s in ("all", "focus")]
    L = []
    for part in ("all", "tune", "holdout"):
        L.append(f"  [{part} days]".ljust(28) + "".join(f"{n:<36}" for n in names))
        for s in scope_names:
            L.append(f"    {s:<24}" + "".join(f"{_cell(result['variants'][n]['eval'][truth]['scores'][s][part]):<36}"
                                            for n in names))
    return L


def render(result: dict, *, disagreements_of: str = "draft") -> str:
    L = [f"== wp eval-assign  ({result['started_at']}; {result['prompt_version']} on {result['model']})",
         f"NOTE: {result['caveat']}",
         f"Date split at {result['cutoff']}: {result['later_events']} later events offered;"
         f" the draft links {result['draft_later_links']} of them, {result['draft_later_unborn']} to threads that had"
         f" no event by then (not scored for recall).",
         "P = formal links whose thread is a member thread (correct/links); R = events with a member thread that"
         " existed at the cutoff, linked to it (hit/gold)."]
    for truth in ("draft", "adjudicated"):
        rows = table(result, truth)
        if rows:
            L += ["", f"-- against the {'drafted links' if truth == 'draft' else 'adjudicated membership'}"
                      + (f" ({result['corrections']})" if truth == "adjudicated" else "")] + rows
    for name, v in result["variants"].items():
        L += ["", f"-- variant {name}: {v['cards']}"]
        s = v["setup"]
        L.append(f"  scratch {v['scratch']}: {s['links_removed']} later links removed, threads not born"
                 f" {s['threads_not_born']}, {s['participants_removed']} later-only participants removed")
        for truth, ev in v["eval"].items():
            L.append(f"  [{truth}] decisions {ev['decisions']} ({ev['by_code_none']} none by code, no call);"
                     f" downgraded {ev['downgraded'] or {}}; candidate naming a member thread: {ev['soft_hits']}")
            ct = ev["cross_topic_members"]
            L.append(f"  [{truth}] events whose member thread is in another topic (unreachable by the store's"
                     f" rule): {ct['cross_topic']} of {ct['gold']} {ct['events']}")
            for hyp, sc in ev["hypothetical"].items():
                L.append(f"  [{truth}] {hyp:<28} all {_cell(sc['all'])}   focus {_cell(sc['focus'])}")
        u = v["usage"]
        L.append(f"  cost: {u['groups']} groups, {u['calls']} calls made ({u['failed']} failed), {u['cache_hits']}"
                 f" cached, {u['unanswered']} unanswered; {u['input_tokens']} in / {u['output_tokens']} out tokens,"
                 f" {u['model_seconds']} model s, ${u['cost_usd']:.4f} list price now; cached answers first cost"
                 f" ${u['cached_cost_usd']:.4f} ({u['cached_input_tokens']} in); {u['events_without_call']} events"
                 " decided by code with no call")
    for name, v in result["variants"].items():
        ev = v["eval"].get(disagreements_of) or v["eval"]["draft"]
        th = result["threads"]
        L += ["", f"-- disagreements, variant {name}, against the {disagreements_of} ({len(ev['disagreements'])})"]
        for d in ev["disagreements"]:
            mem = ", ".join(f"T{t} {str(th.get(t, th.get(str(t), '')))[:40]!r}" for t in d["members"]) or "none"
            got = (f"{d['decision']} T{d['thread']} {str(th.get(d['thread'], th.get(str(d['thread']), '')))[:40]!r}"
                   if d["thread"] else d["decision"])
            down = f" [downgraded: {d['downgraded']}]" if d["downgraded"] else ""
            L.append(f"  #{d['event']} {d['day']} {d['domain']}: {d['title'][:80]!r}")
            L.append(f"      {d['kind']}; member: {mem}; stage: {got} ({d['confidence']}){down}: {d['reason']}")
    if result.get("file"):
        L += ["", f"result: {result['file']}"]
    return "\n".join(L)
