"""M1 pipeline stages 2-5: prepare -> triage -> merge -> apply.

    prepare  code    pick pending items, exact dedup, entity match, embed
    triage   bulk    chunks of items -> is_event, topic, claim type, title
    merge    code +  exact / near-identical in code; ambiguous groups -> judge tier
             judge
    apply    code    create or extend events through store.py

Every stage is resumable. Triage rows are written per item, so a rerun only
triages what is still missing; merge decisions come from the llm_calls cache
on a rerun; apply only touches items that do not yet back an event.
M1 never assigns events to threads: new events land unattached under a topic.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import numpy as np

from . import embed, entities, llm
from .curation import norm_title, norm_url, tokens
from .store import CLAIM_TYPES, ENTITY_KINDS, Store

log = logging.getLogger("worldpulse.pipeline")

TIER_RANK = {"official": 0, "filing": 1, "journal": 2, "media": 3, "aggregator": 4, "community": 5}
FIRST_PARTY = {"official", "filing", "journal"}
RELAY_TIERS = {"aggregator", "community"}
PROMPT_VERSIONS = "triage-v6+merge-v4+consolidate-v1+assign-v2+discover-v2+gate-v1+state-v4+verify-v2+code-r5"

# Per-prompt settings a run may override (wp bench). Each maps to the complete_many argument of
# the same name. With none given, a stage calls the model exactly as it always has.
LLM_OVERRIDES = ("model", "effort", "tag", "no_cache", "cache_only")


@dataclass
class Config:
    lookback_days: int = 14        # candidate events and pending items considered
    low: float = 0.65              # below: different events
    high: float = 0.92             # at or above (+ shared entity, within code_window_h): same event in code
    code_window_h: int = 72
    late_h: int = 36               # a report this long after an event's first report is not that event (a repeat
                                   # of the same headline or link excepted): it is later news about it
    judge_window_h: int = 96
    top_k: int = 6                 # candidate neighbours per item
    max_group: int = 30            # largest group sent to the judge in one call
    title_jaccard: float = 0.5     # first pass: headline word overlap at or above this is also a candidate
    consolidate: bool = True       # second pass: ask the judge about close provisional events
    cons_centroid: float = 0.72    # second-pass candidates: centroid similarity at or above this ...
    cons_pair: float = 0.75        # ... or best report-pair similarity at or above this ...
    cons_jaccard: float = 0.4      # ... or best headline word overlap at or above this
    cons_same_call: float = 0.80   # pieces of one first-pass call are re-asked at this centroid similarity ...
    cons_same_call_jaccard: float = 0.5   # ... or this headline overlap
    cons_window_h: int = 72
    cons_top: int = 3              # candidate partners per provisional event
    cons_batch: int = 15           # pairs per judge call
    triage_chunk: int = 40
    triage_workers: int = 4
    judge_workers: int = 3
    cap: int | None = 500          # items triaged per run; overflow carries over
    floor: str | None = None       # only items fetched after this (None: since the last backfill run)
    now: datetime | None = None    # None: real time. Eval sets far future to disable the age limit.
    eval_mode: bool = False        # no age limit, no floor
    # {prompt name: {model, effort, tag, no_cache, cache_only}}; empty = each prompt's own tier and effort.
    # Batch sizes are the fields above: triage_chunk, max_group (merge), cons_batch (consolidate).
    llm: dict = field(default_factory=dict)


def llm_options(cfg: Config, prompt: str) -> dict:
    """The complete_many keyword arguments a run overrides for one prompt ({} by default)."""
    o = cfg.llm.get(prompt) or {}
    unknown = set(o) - set(LLM_OVERRIDES)
    if unknown:
        raise ValueError(f"Config.llm[{prompt!r}]: unknown setting(s) {sorted(unknown)} (allowed: {LLM_OVERRIDES})")
    return {k: v for k, v in o.items() if v not in (None, False, "")}


@dataclass
class Counts:
    data: dict = field(default_factory=lambda: defaultdict(int))
    meter: llm.Meter | None = None     # model use of the stage; its llm_* counts join the stage's counts

    def __getitem__(self, k):
        return self.data[k]

    def __setitem__(self, k, v):
        self.data[k] = v

    def metered(self) -> llm.Meter:
        if self.meter is None:
            self.meter = llm.Meter()
        return self.meter

    def out(self):
        return {**self.data, **(self.meter.counts() if self.meter is not None else {})}


def _t(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _signal(extra: str | None) -> int:
    e = json.loads(extra or "{}")
    return int(e.get("points") or e.get("upvotes") or 0)


def _rows(con, sql, args=()):
    return con.execute(sql, args).fetchall()


def _in(con, sql_prefix: str, ids: list[int], extra_args=()) -> list[sqlite3.Row]:
    out = []
    for c in range(0, len(ids), 900):
        part = ids[c:c + 900]
        out += con.execute(sql_prefix.replace("(?)", "(" + ",".join("?" * len(part)) + ")"),
                           (*extra_args, *part)).fetchall()
    return out


ITEM_COLS = ("r.id, r.url, r.title, r.summary, r.published_at, r.fetched_at, r.extra, s.key source,"
             " s.name source_name, s.tier")


def topics(con) -> list[sqlite3.Row]:
    return _rows(con, "SELECT t.id, t.name, d.name domain FROM topics t JOIN domains d ON d.id = t.domain_id"
                      " ORDER BY d.position, t.position")


# ================================================================ prepare ===
def floor_of(con, cfg: Config) -> str | None:
    if cfg.eval_mode:
        return None
    if cfg.floor:
        return cfg.floor
    # The floor is the last curation import: items fetched before it were curated by hand.
    # Only a backfill run that wrote events counts. Other backfill runs (thread subjects,
    # scope notes) curate structure, not items, and must not move the floor.
    r = con.execute("SELECT MAX(r.started_at) FROM runs r WHERE r.kind = 'backfill'"
                    " AND EXISTS (SELECT 1 FROM events e WHERE e.run_id = r.id)").fetchone()[0]
    return r


def pending_items(con, cfg: Config) -> tuple[list[sqlite3.Row], int]:
    """Untriaged raw items not backing an event. Returns (chosen, carried over)."""
    now = cfg.now or datetime.now(timezone.utc)
    floor = floor_of(con, cfg)
    sql = (f"SELECT {ITEM_COLS} FROM raw_items r JOIN sources s ON s.id = r.source_id"
           " WHERE NOT EXISTS (SELECT 1 FROM item_triage t WHERE t.raw_item_id = r.id)"
           " AND NOT EXISTS (SELECT 1 FROM event_sources es WHERE es.raw_item_id = r.id)")
    args: list = []
    if floor:
        sql += " AND r.fetched_at > ?"
        args.append(floor)
    if not cfg.eval_mode:
        sql += " AND (r.published_at IS NULL OR r.published_at >= ?)"
        args.append(_iso(now - timedelta(days=cfg.lookback_days)))
    rows = _rows(con, sql, args)
    rows.sort(key=lambda r: (TIER_RANK.get(r["tier"], 9), -_signal(r["extra"]), r["published_at"] or "", r["id"]))
    if cfg.cap is not None and len(rows) > cfg.cap:
        return rows[:cfg.cap], len(rows) - cfg.cap
    return rows, 0


def pool_events(con, since: str) -> dict[int, list[sqlite3.Row]]:
    """Existing events since a date, with their source items."""
    out: dict[int, list] = defaultdict(list)
    for r in _rows(con, f"SELECT es.event_id, {ITEM_COLS} FROM events e JOIN event_sources es ON es.event_id = e.id"
                        " JOIN raw_items r ON r.id = es.raw_item_id JOIN sources s ON s.id = r.source_id"
                        " WHERE e.occurred_at >= ? ORDER BY r.id", (since,)):
        out[r["event_id"]].append(r)
    return out


def exact_key(r) -> tuple[str, str]:
    return norm_url(r["url"]), norm_title(r["title"])


def exact_followers(items: list, known: dict[str, int] | None = None) -> dict[int, int]:
    """Map item -> leader for items whose normalised URL or title equals an earlier one.
    `known` maps keys of already-decided items (e.g. event sources) to their raw id."""
    seen: dict[str, int] = dict(known or {})
    follow = {}
    for r in sorted(items, key=lambda r: (r["published_at"] or "", r["id"])):
        u, t = exact_key(r)
        leader = seen.get("u:" + u) or (seen.get("t:" + t) if len(t) > 15 else None)
        if leader is not None and leader != r["id"]:
            follow[r["id"]] = leader
        else:
            seen["u:" + u] = r["id"]
            if len(t) > 15:
                seen["t:" + t] = r["id"]
    return follow


def prepare(con, run_id: int, cfg: Config, c: Counts) -> dict:
    items, carried = pending_items(con, cfg)
    c["pending"] = len(items)
    c["carried_over"] = carried
    if not items:
        return {"items": [], "reps": [], "follow": {}}
    earliest = min((r["published_at"] or r["fetched_at"]) for r in items)
    since = _iso(_t(earliest) - timedelta(days=cfg.lookback_days))
    pool = pool_events(con, since)
    known = {}
    for its in pool.values():
        for r in its:
            u, t = exact_key(r)
            known.setdefault("u:" + u, r["id"])
            if len(t) > 15:
                known.setdefault("t:" + t, r["id"])
    follow = exact_followers(items, known)
    c["exact_duplicates"] = len(follow)
    matcher = entities.Matcher(con)
    entities.match_items(con, items, matcher)
    pool_ids = [r["id"] for its in pool.values() for r in its]
    c["embedded"] = embed.ensure_vectors(con, [r["id"] for r in items] + pool_ids)
    reps = [r for r in items if r["id"] not in follow]
    c["to_triage"] = len(reps)
    return {"items": items, "reps": reps, "follow": follow}


# ================================================================= triage ===
def topic_listing(con) -> tuple[str, dict[str, int], list[str]]:
    by_domain: dict[str, list[str]] = defaultdict(list)
    lookup = {}
    for t in topics(con):
        by_domain[t["domain"]].append(t["name"])
        lookup[t["name"].lower()] = t["id"]
    text = "\n".join(f"- {d}: " + "; ".join(names) for d, names in by_domain.items())
    return text, lookup, list(by_domain)


def item_line(r, ents: dict[int, str], ent_ids: set[int]) -> str:
    return json.dumps({
        "id": r["id"], "source": r["source_name"], "tier": r["tier"], "published": (r["published_at"] or "")[:16],
        "signal": _signal(r["extra"]) or None, "title": r["title"], "text": (r["summary"] or "")[:280],
        "entities": sorted(ents[e] for e in ent_ids if e in ents)[:6],
    }, ensure_ascii=False)


def _valid_entry(x) -> bool:
    return (isinstance(x, dict) and isinstance(x.get("is_event"), bool) and x.get("claim_type") in CLAIM_TYPES
            and (not x["is_event"] or (isinstance(x.get("title"), str) and x["title"].strip() != "")))


def _check_triage(lookup: dict[str, int]):
    """Reject a reply only when it is broken as a whole (wrong shape, or more than 15% of
    the items missing or malformed). Single bad entries are left pending instead."""
    def check(obj, variables) -> list[str]:
        want = {str(i) for i in variables["_ids"]}
        if not isinstance(obj, dict) or not isinstance(obj.get("items"), list):
            return ['expected {"items": [...]}']
        good = {str(x.get("id")) for x in obj["items"] if _valid_entry(x)} & want
        bad = want - good
        if len(bad) > max(1, 0.15 * len(want)):
            return [f"{len(bad)} of {len(want)} items are missing or malformed (e.g. ids {sorted(bad)[:8]}); every"
                    " input id needs is_event (true/false), claim_type, and a title when is_event is true"]
        return []
    return check


def triage(con, run_id: int, prep: dict, cfg: Config, c: Counts) -> None:
    store = Store(con)
    meter = c.metered()
    reps = prep["reps"]
    text, lookup, domains = topic_listing(con)
    ents = entities.names(con)
    remaining = list(reps)
    for round_ in (1, 2):   # a second round re-asks for entries the first round dropped
        if not remaining:
            break
        ent_of = entities.item_entities(con, [r["id"] for r in remaining])
        chunks = [remaining[i:i + cfg.triage_chunk] for i in range(0, len(remaining), cfg.triage_chunk)]
        batch = [{"topics": text, "items": "\n".join(item_line(r, ents, ent_of[r["id"]]) for r in ch),
                  "_ids": [r["id"] for r in ch]} for ch in chunks]
        c["triage_calls"] += len(batch)
        log.info("triage round %d: %d items in %d chunks", round_, len(remaining), len(batch))
        results = llm.complete_many(con, run_id, "triage", batch, _check_triage(lookup), workers=cfg.triage_workers,
                                    on_done=lambda d, n: log.info("triage chunk %d/%d done", d, n), meter=meter,
                                    **llm_options(cfg, "triage"))
        done = set()
        for ch, res in zip(chunks, results):
            if res is None:
                continue
            want = {r["id"] for r in ch}
            for x in res["items"]:
                try:
                    rid = int(x.get("id"))
                except (TypeError, ValueError, AttributeError):
                    continue
                if rid not in want or rid in done or not _valid_entry(x):
                    continue
                done.add(rid)
                cover = bool(x.get("coverage")) and not x["is_event"]
                topic_name = x.get("topic") if isinstance(x.get("topic"), str) else None
                topic_id = lookup.get(topic_name.lower()) if ((x["is_event"] or cover) and topic_name) else None
                nt = x.get("new_topic")
                if x["is_event"] and topic_id is None and topic_name and not isinstance(nt, dict):
                    nt = {"name": topic_name, "domain": None}   # an invented topic name becomes a suggestion
                with store.tx():
                    store.add_triage(run_id, rid, is_event=x["is_event"], topic_id=topic_id,
                                     claim_type=x["claim_type"], cites=(x.get("cites") or None),
                                     title=(x.get("title") or None), reason=str(x.get("reason") or "")[:200],
                                     coverage=cover)
                    entities.add_proposed(con, run_id, rid, [e for e in (x.get("entities") or [])
                                                             if isinstance(e, dict) and e.get("kind") in ENTITY_KINDS])
                    if x["is_event"] and isinstance(nt, dict) and nt.get("name"):
                        store.add_topic_suggestion(run_id, rid, str(nt["name"])[:80], nt.get("domain"),
                                                   x.get("reason"))
                        c["topic_suggestions"] += 1
                c["triaged"] += 1
                c["events" if x["is_event"] else "coverage" if cover else "not_events"] += 1
                if x["is_event"] and topic_id is None:
                    c["events_without_topic"] += 1
        remaining = [r for r in remaining if r["id"] not in done]
        if meter.refused:   # cache_only: a refused chunk was not answered at all, so re-asking cannot help
            break
    c["triage_failed_items"] = len(remaining)
    # Exact duplicates inherit their leader's decision (no model call).
    for rid, leader in prep["follow"].items():
        tri = con.execute("SELECT * FROM item_triage WHERE raw_item_id = ?", (leader,)).fetchone()
        ev = con.execute("SELECT e.topic_id FROM event_sources es JOIN events e ON e.id = es.event_id"
                         " WHERE es.raw_item_id = ?", (leader,)).fetchone()
        if tri is None and ev is None:
            continue  # leader still pending; try again next run
        store.add_triage(run_id, rid, is_event=bool(ev) or bool(tri["is_event"]),
                         topic_id=ev["topic_id"] if ev else tri["topic_id"],
                         claim_type=tri["claim_type"] if tri else "reported", cites=None,
                         title=tri["title"] if tri else None, reason=f"exact duplicate of item {leader}",
                         coverage=bool(tri and tri["coverage"]) and not ev)
        c["triaged_as_duplicate"] += 1


# ================================================================== merge ===
class _UF:
    def __init__(self):
        self.p = {}

    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb, key=str)] = min(ra, rb, key=str)


def work_set(con, run_id: int) -> list[sqlite3.Row]:
    """Items triaged as events (with a topic) not yet backing an event, plus coverage
    items triaged in this run (they may join an event, never start one)."""
    return _rows(con, f"SELECT {ITEM_COLS}, t.topic_id, t.claim_type, t.cites, t.title triage_title, t.coverage"
                      " FROM item_triage t JOIN raw_items r ON r.id = t.raw_item_id JOIN sources s ON s.id = r.source_id"
                      " WHERE ((t.is_event = 1 AND t.topic_id IS NOT NULL) OR (t.coverage = 1 AND t.run_id = ?))"
                      " AND NOT EXISTS (SELECT 1 FROM event_sources es WHERE es.raw_item_id = r.id)"
                      " ORDER BY r.published_at, r.id", (run_id,))


def _hours(a, b) -> float:
    ta, tb = _t(a["published_at"] or a["fetched_at"]), _t(b["published_at"] or b["fetched_at"])
    return abs((ta - tb).total_seconds()) / 3600 if ta and tb else 0.0


def _entries(unit_rows: dict, events: dict, ev_titles: dict, members: list) -> str:
    lines = []
    for m in members:
        if m.startswith("e"):
            eid = int(m[1:])
            its = events[eid]
            lines.append(json.dumps({"id": m, "kind": "existing event", "date": ev_titles[eid][1][:10],
                                     "title": ev_titles[eid][0],
                                     "reports": [f"{r['source_name']}: {r['title']}" for r in its[:3]]},
                                    ensure_ascii=False))
        else:
            rows = unit_rows[m]
            lead = rows[0]
            kind = "new commentary/analysis" if all(r["coverage"] for r in rows) else "new report"
            d = {"id": m, "kind": kind, "source": lead["source_name"],
                 "published": (lead["published_at"] or "")[:16], "title": lead["title"],
                 "text": (lead["summary"] or "")[:250]}
            if len(rows) > 1:
                d["also_reported_by"] = [f"{r['source_name']}: {r['title']}" for r in rows[1:4]]
            lines.append(json.dumps(d, ensure_ascii=False))
    return "\n".join(lines)


def _check_groups(obj, variables) -> list[str]:
    news, olds = set(variables["_new"]), set(variables["_old"])
    if not isinstance(obj, dict) or not isinstance(obj.get("groups"), list):
        return ['expected {"groups": [...]}']
    seen, used, problems = [], [], []
    for g in obj["groups"]:
        if not isinstance(g, dict) or not isinstance(g.get("new"), list) or not g["new"]:
            problems.append("every group needs a non-empty 'new' list")
            continue
        seen += [str(x) for x in g["new"]]
        ex = g.get("existing")
        if ex is not None:
            if str(ex) not in olds:
                problems.append(f"existing {ex!r} is not one of the existing events given")
            used.append(str(ex))
    if sorted(seen) != sorted(news):
        problems.append(f"every new id must appear exactly once (expected {sorted(news)})")
    if len(used) != len(set(used)):
        problems.append("an existing event may be joined by at most one group")
    return problems


def merge(con, run_id: int, cfg: Config, c: Counts) -> list[tuple[list[int], int | None]]:
    """Return groups of raw item ids, each with the existing event it joins (or None).

    1. Exact duplicates (normalised URL or title) and near-identical reports
       (similarity >= high, within code_window_h, sharing an entity) merge in code.
    2. Remaining candidate pairs (similarity >= low, within judge_window_h, top_k
       neighbours) form connected groups; each group with more than one member goes
       to the judge tier, which partitions it into events. Two existing events are
       never merged.
    """
    store = Store(con)
    meter = c.metered()   # merge and consolidate calls together
    work = work_set(con, run_id)
    c["work_items"] = len(work)
    c["coverage_items"] = sum(1 for r in work if r["coverage"])
    if not work:
        return []
    earliest = min((r["published_at"] or r["fetched_at"]) for r in work)
    pool = pool_events(con, _iso(_t(earliest) - timedelta(days=cfg.lookback_days)))
    ev_meta = {r["id"]: (r["title"], r["occurred_at"]) for r in _in(
        con, "SELECT id, title, occurred_at FROM events WHERE id IN (?)", list(pool))}
    item_event = {r["id"]: eid for eid, its in pool.items() for r in its}
    by_id = {r["id"]: r for r in work}
    for its in pool.values():
        for r in its:
            by_id.setdefault(r["id"], r)
    embed.ensure_vectors(con, list(by_id))
    vec_ids, M = embed.load(con, list(by_id))
    vpos = {i: k for k, i in enumerate(vec_ids)}
    ent = entities.item_entities(con, list(by_id))

    first_at = {eid: min(_t(r["published_at"] or r["fetched_at"]) for r in its) for eid, its in pool.items()}

    def gap(a, oid) -> float:
        """Hours between a report and another, or the first report of the event that one backs: an
        event that keeps absorbing reports must not stretch its own window."""
        if oid in item_event:
            return abs((_t(a["published_at"] or a["fetched_at"]) - first_at[item_event[oid]]).total_seconds()) / 3600
        return _hours(a, by_id[oid])

    def window(oid) -> float:
        return min(cfg.late_h, cfg.judge_window_h) if oid in item_event else cfg.judge_window_h

    def node(rid):  # an item already in an event is represented by that event
        return f"e{item_event[rid]}" if rid in item_event else f"n{rid}"

    uf = _UF()

    def join(a: str, b: str) -> bool:
        ra, rb = uf.find(a), uf.find(b)
        if ra == rb or (ra.startswith("e") and rb.startswith("e")):
            return False
        # keep an event as the root so the unit is known to join it
        if rb.startswith("e"):
            ra, rb = rb, ra
        uf.p[rb] = ra
        return True

    # 1a. exact duplicates among work items and event items
    known = {}
    for its in pool.values():
        for r in its:
            u, t = exact_key(r)
            known.setdefault("u:" + u, r["id"])
            if len(t) > 15:
                known.setdefault("t:" + t, r["id"])
    for rid, leader in exact_followers(work, known).items():
        c["merged_exact"] += join(node(rid), node(leader))

    # 1b / 2. similarity neighbours of each work item
    W = [r["id"] for r in work if r["id"] in vpos]
    P = [i for i in by_id if i in vpos]
    S = M[[vpos[i] for i in W]] @ M[[vpos[i] for i in P]].T if W else np.zeros((0, 0))
    edges: list[tuple[str, str, float, int, int]] = []
    for wi, rid in enumerate(W):
        a = by_id[rid]
        k = 0
        for pj in np.argsort(-S[wi]):
            sim = float(S[wi, pj])
            if sim < cfg.low or k >= cfg.top_k:
                break
            oid = P[pj]
            if oid == rid:
                continue
            h = gap(a, oid)
            if h > window(oid):
                continue
            k += 1
            if sim >= cfg.high and h <= cfg.code_window_h and ent[rid] & ent[oid]:
                c["merged_code"] += join(node(rid), node(oid))
            else:
                edges.append((node(rid), node(oid), sim, rid, oid))

    # Headline word overlap catches same-event reports whose summaries differ enough to
    # drown out near-identical titles in the embedding.
    toks = {i: tokens(by_id[i]["title"]) for i in by_id}
    index: dict[str, set[int]] = defaultdict(set)
    for i, ts in toks.items():
        for t in ts:
            index[t].add(i)
    have = {(e[3], e[4]) for e in edges}
    for r in work:
        rid = r["id"]
        if not toks[rid]:
            continue
        others = set().union(*(index[t] for t in toks[rid])) - {rid}
        for oid in others:
            inter = len(toks[rid] & toks[oid])
            jac = inter / len(toks[rid] | toks[oid])
            if jac < cfg.title_jaccard or inter < 3 or (rid, oid) in have or gap(r, oid) > window(oid):
                continue
            sim = float(M[vpos[rid]] @ M[vpos[oid]]) if rid in vpos and oid in vpos else cfg.low
            edges.append((node(rid), node(oid), max(sim, cfg.low), rid, oid))
            c["title_edges"] += 1

    units: dict[str, list] = defaultdict(list)
    for r in work:
        units[uf.find(node(r["id"]))].append(r)
    groups: list[tuple[list[int], int | None]] = []
    group_call: list[int | None] = []   # which judge call produced each group (None: decided in code)
    open_units = {}
    for root, rows in units.items():
        if root.startswith("e"):
            groups.append(([r["id"] for r in rows], int(root[1:])))
            group_call.append(None)
            c["joined_in_code"] += 1
        else:
            open_units[root] = rows

    # Candidate edges between open units, and between open units and events.
    best: dict[tuple[str, str], tuple[float, int, int]] = {}
    for na, nb, sim, ra, rb in edges:
        ua, ub = uf.find(na), uf.find(nb)
        if ua == ub or (ua.startswith("e") and ub.startswith("e")):
            continue
        if ua.startswith("e"):   # a unit that already joins an event takes no further candidates
            if ub not in open_units:
                continue
        elif ua not in open_units:
            continue
        if not ub.startswith("e") and ub not in open_units:
            continue
        key = tuple(sorted((ua, ub)))
        if sim > best.get(key, (0.0, 0, 0))[0]:
            best[key] = (sim, ra, rb)

    def components(nodes: set[str], min_sim: float) -> list[list[str]]:
        u2 = _UF()
        for n in nodes:
            u2.find(n)
        for (a, b), (sim, _, _) in best.items():
            if a in nodes and b in nodes and sim >= min_sim:
                u2.union(a, b)
        out = defaultdict(list)
        for n in nodes:
            out[u2.find(n)].append(n)
        return list(out.values())

    def split(nodes: list[str], min_sim: float) -> list[list[str]]:
        if len(nodes) <= cfg.max_group or min_sim > 0.99:
            return [nodes]
        out = []
        for part in components(set(nodes), min_sim + 0.03):
            out += split(part, min_sim + 0.03)
        return out

    all_nodes = set(open_units) | {n for key in best for n in key if n.startswith("e")}
    pieces = []
    for part in components(all_nodes, cfg.low):
        pieces += split(part, cfg.low)
    batch = []
    for p in sorted(pieces, key=lambda p: sorted(p)):
        news = sorted((n for n in p if not n.startswith("e")), key=lambda n: int(n[1:]))
        olds = sorted((n for n in p if n.startswith("e")), key=lambda n: int(n[1:]))
        if not news:
            continue
        if len(news) == 1 and not olds:
            groups.append(([r["id"] for r in open_units[news[0]]], None))
            group_call.append(None)
            continue
        batch.append({"entries": _entries(open_units, pool, ev_meta, news + olds), "_new": news, "_old": olds})
    c["judge_groups"] = len(batch)
    c["judge_items"] = sum(len(b["_new"]) for b in batch)
    results = llm.complete_many(con, run_id, "merge", batch, _check_groups, workers=cfg.judge_workers,
                                on_done=lambda d, n: log.info("merge group %d/%d done", d, n), meter=meter,
                                **llm_options(cfg, "merge")) if batch else []
    done_pairs = {(r[0], r[1]) for r in con.execute(
        "SELECT item_a, item_b FROM merge_judgments WHERE run_id = ?", (run_id,))}
    for bi, (b, res) in enumerate(zip(batch, results)):
        if res is None:   # keep apart: a missed merge only shows a story twice
            c["judge_failed_groups"] += 1
            groups += [([r["id"] for r in open_units[m]], None) for m in b["_new"]]
            group_call += [None] * len(b["_new"])
            continue
        where = {}
        for gi, g in enumerate(res["groups"]):
            ex = str(g["existing"]) if g.get("existing") else None
            for m in g["new"]:
                where[str(m)] = (gi, ex)
            groups.append(([r["id"] for m in g["new"] for r in open_units[str(m)]], int(ex[1:]) if ex else None))
            group_call.append(bi)
            if len(g["new"]) > 1 or ex:
                c["judge_merges"] += 1
        members = set(b["_new"]) | set(b["_old"])
        with store.tx():
            for (ua, ub), (sim, ra, rb) in best.items():
                if ua not in members or ub not in members or (ra, rb) in done_pairs:
                    continue
                if ua.startswith("e"):
                    same = where[ub][1] == ua
                elif ub.startswith("e"):
                    same = where[ua][1] == ub
                else:
                    same = where[ua][0] == where[ub][0]
                store.add_merge_judgment(run_id, ra, rb, sim, same, None)
                done_pairs.add((ra, rb))
    grouped = {i for ids, _ in groups for i in ids}
    for rows in open_units.values():   # safety net: every work item ends in some group
        if rows[0]["id"] not in grouped:
            groups.append(([r["id"] for r in rows], None))
            group_call.append(None)
    if cfg.consolidate:
        groups = consolidate(con, run_id, cfg, c, groups, group_call, by_id, pool, M, vpos)
    groups = split_late(groups, by_id, pool, first_at, cfg, c)
    c["groups"] = len(groups)
    return groups


def split_late(groups, by_id: dict, pool: dict, first_at: dict, cfg: Config, c: Counts):
    """Take reports more than late_h after their event's first report out into a later event of
    their own. A repeat of a headline or link already in the event stays. Precision first: a
    later development hidden in an old event is never read, while one shown twice is only noise."""
    out, todo = [], list(groups)
    span = timedelta(hours=cfg.late_h)
    when = lambda i: _t(by_id[i]["published_at"] or by_id[i]["fetched_at"])  # noqa: E731
    while todo:
        ids, ex = todo.pop(0)
        base = min([when(i) for i in ids] + ([first_at[ex]] if ex is not None else []))
        keep = [i for i in ids if when(i) - base <= span]
        keys = {k for r in ([by_id[i] for i in keep] + (list(pool[ex]) if ex is not None else [])) for k in exact_key(r)
                if len(k) > 15}
        late = [i for i in ids if i not in keep and not set(exact_key(by_id[i])) & keys]
        keep = [i for i in ids if i not in late]
        if keep:
            out.append((keep, ex))
        if late:
            c["late_reports_split"] += len(late)
            todo.append((late, None))
    return out


def consolidate(con, run_id, cfg: Config, c: Counts, groups, group_call, by_id, pool, M, vpos):
    """Second merge pass over provisional events. The first pass can split one event
    across judge calls (large chained groups are cut into pieces); here close
    provisional events from different calls are compared pairwise by the judge."""
    store = Store(con)
    clusters, passthrough = [], []
    for (ids, ex), call in zip(groups, group_call):
        members = list(ids) + ([r["id"] for r in pool[ex]] if ex is not None else [])
        vecs = [M[vpos[i]] for i in members if i in vpos]
        if not vecs:
            passthrough.append((ids, ex))
            continue
        cen = np.mean(vecs, axis=0)
        cen /= np.linalg.norm(cen) + 1e-12
        times = [_t(by_id[i]["published_at"] or by_id[i]["fetched_at"]) for i in members if i in by_id]
        cov_only = ex is None and all(by_id[i]["coverage"] for i in ids)
        heads = [by_id[i]["title"] for i in members[:6] if i in by_id]
        clusters.append({"ids": list(ids), "ex": ex, "call": call, "cen": cen, "vecs": np.vstack(vecs),
                         "toks": [tokens(h) for h in heads],
                         "members": members, "t": min(t for t in times if t), "cov": cov_only})
    n = len(clusters)
    if n < 2:
        return groups
    C = np.vstack([k["cen"] for k in clusters])
    cs = C @ C.T
    cand = {}
    for i in range(n):
        scored = []
        for j in range(n):
            if i == j:
                continue
            a, b = clusters[i], clusters[j]
            if (a["ex"] is not None and b["ex"] is not None) or (a["cov"] and b["cov"]):
                continue
            if abs((a["t"] - b["t"]).total_seconds()) / 3600 > cfg.cons_window_h:
                continue
            best = float((a["vecs"] @ b["vecs"].T).max())
            jac = max((len(x & y) / len(x | y) for x in a["toks"] for y in b["toks"] if x and y), default=0.0)
            if a["call"] is not None and a["call"] == b["call"]:
                # the judge already partitioned both in one call; ask again pairwise only on a strong signal
                if cs[i, j] >= cfg.cons_same_call or jac >= cfg.cons_same_call_jaccard:
                    scored.append((max(cs[i, j], best), j))
                continue
            if cs[i, j] >= cfg.cons_centroid or best >= cfg.cons_pair or jac >= cfg.cons_jaccard:
                scored.append((max(cs[i, j], best), j))
        for sim, j in sorted(scored, reverse=True)[:cfg.cons_top]:
            cand[tuple(sorted((i, j)))] = sim
    c["consolidate_pairs"] = len(cand)
    if not cand:
        return groups

    def show(k):
        rows = [by_id[i] for i in k["members"] if i in by_id][:5]
        return {"date": k["t"].strftime("%Y-%m-%d %H:%M"),
                "reports": [f"{r['source_name']}: {r['title']}" for r in rows]}

    pairs = sorted(cand, key=lambda p: (clusters[p[0]]["t"], p))
    batch = []
    for s0 in range(0, len(pairs), cfg.cons_batch):
        part = pairs[s0:s0 + cfg.cons_batch]
        text = "\n".join(json.dumps({"pair": k + 1, "A": show(clusters[a]), "B": show(clusters[b])}, ensure_ascii=False)
                         for k, (a, b) in enumerate(part))
        batch.append({"pairs": text, "_pairs": part})

    def check(obj, v):
        if not isinstance(obj, dict) or not isinstance(obj.get("pairs"), list):
            return ['expected {"pairs": [...]}']
        got = set()
        for x in obj["pairs"]:
            if isinstance(x, dict) and isinstance(x.get("same_event"), bool):
                try:
                    got.add(int(x.get("pair")))
                except (TypeError, ValueError):
                    pass
        want = set(range(1, len(v["_pairs"]) + 1))
        return [] if want <= got else [f"every pair 1..{len(want)} needs same_event true/false"]

    results = llm.complete_many(con, run_id, "consolidate", batch, check, workers=cfg.judge_workers,
                                on_done=lambda d, n_: log.info("consolidate call %d/%d done", d, n_),
                                meter=c.metered(), **llm_options(cfg, "consolidate"))
    uf = _UF()
    has_ex = {i: clusters[i]["ex"] for i in range(n)}

    def root_ex(r):
        return {has_ex[i] for i in range(n) if uf.find(i) == r and has_ex[i] is not None}

    with store.tx():
        for b, res in zip(batch, results):
            if res is None:
                c["consolidate_failed_calls"] += 1
                continue
            same = {}
            for x in res["pairs"]:
                try:
                    same[int(x["pair"])] = bool(x["same_event"])
                except (TypeError, ValueError, KeyError):
                    pass
            for k, (a, bb) in enumerate(b["_pairs"]):
                yes = bool(same.get(k + 1))
                ra, rb = uf.find(a), uf.find(bb)
                if yes and ra != rb and not (root_ex(ra) and root_ex(rb)):
                    uf.union(ra, rb)
                    c["consolidate_merges"] += 1
                ia = clusters[a]["members"][0]
                ib = clusters[bb]["members"][0]
                store.add_merge_judgment(run_id, ia, ib, float(cand[(a, bb)]), yes, "consolidate")
    out = defaultdict(list)
    exs = {}
    for i, k in enumerate(clusters):
        r = uf.find(i)
        out[r] += k["ids"]
        if k["ex"] is not None:
            exs[r] = k["ex"]
    return [(ids, exs.get(r)) for r, ids in out.items()] + passthrough



# ================================================================== apply ===
def _role(r, origin_id) -> str:
    if r["id"] == origin_id:
        return "origin"
    if r["tier"] in RELAY_TIERS or r["cites"]:
        return "relay"
    return "report"


HEDGED = re.compile(r"\breportedly\b|^sources?:|\bsources (say|said|tell|told)\b|\bin talks\b|"
                    r"\bpeople familiar\b|\brumou?r(s|ed)?\b|\bleak(s|ed)\b", re.I)


def _status(rows) -> str:
    """verified: a first-party source, or journalism that tells it as established. unverified:
    only rumours and hedged reports. An aggregator or community post repeats someone else's
    report, so it decides only when there is nothing else. Unverified events are kept and used;
    the mark follows them everywhere (verify.basis)."""
    if any(r["tier"] in FIRST_PARTY or r["claim_type"] == "official" for r in rows):
        return "verified"
    own = [r for r in rows if r["tier"] not in RELAY_TIERS] or list(rows)
    # The headline only: a "reportedly" further down is often about something else.
    if all(r["claim_type"] == "rumour" or HEDGED.search(r["title"] or "") for r in own):
        return "unverified"
    return "verified"


def apply(con, run_id: int, groups: list[tuple[list[int], int | None]], cfg: Config, c: Counts) -> None:
    store = Store(con)
    work = {r["id"]: r for r in work_set(con, run_id)}
    for ids, existing in groups:
        rows = [work[i] for i in ids if i in work]
        if not rows:
            continue
        if existing is None and all(r["coverage"] for r in rows):
            c["coverage_left_unattached"] += len(rows)   # commentary never starts an event
            continue
        core = [r for r in rows if not r["coverage"]] or rows
        rows.sort(key=lambda r: (r["published_at"] or r["fetched_at"], r["id"]))
        firsts = [r for r in core if r["tier"] in FIRST_PARTY or r["claim_type"] == "official"]
        if existing is not None:
            ev = con.execute("SELECT * FROM events WHERE id = ?", (existing,)).fetchone()
            has_origin = con.execute("SELECT 1 FROM event_sources WHERE event_id = ? AND role = 'origin'",
                                     (existing,)).fetchone()
            origin = firsts[0]["id"] if firsts and not has_origin else None
            with store.tx():
                store.add_event_sources(run_id, existing, [(r["id"], _role(r, origin)) for r in rows])
                if ev["status"] == "unverified" and firsts:
                    store.set_event_status(run_id, existing, "verified",
                                           f"confirmed by {firsts[0]['source_name']}: {firsts[0]['title'][:120]}")
                    c["status_confirmed"] += 1
            c["events_extended"] += 1
            c["items_attached"] += len(rows)
            continue
        origin = firsts[0]["id"] if firsts else None
        votes = Counter()
        for r in core:
            if r["topic_id"] is not None:
                votes[r["topic_id"]] += 2 if r["id"] == origin else 1
        topic_id = votes.most_common(1)[0][0]
        lead = firsts[0] if firsts else sorted(core, key=lambda r: (TIER_RANK.get(r["tier"], 9),
                                                                    r["published_at"] or ""))[0]
        title = lead["triage_title"] or lead["title"]
        occurred = min(_t(r["published_at"] or r["fetched_at"]) for r in core)
        store.add_event(run_id, topic_id, title[:200], _iso(occurred), _status(core),
                        [(r["id"], _role(r, origin)) for r in rows])
        c["events_created"] += 1
        c["items_attached"] += len(rows)


def run_stages(con, run_id: int, cfg: Config, *, on_stage=None) -> dict:
    """Stages 2-5. Returns counts per stage."""
    store = Store(con)
    report = {}
    c = Counts()
    store.stage_start(run_id, "prepare")
    prep = prepare(con, run_id, cfg, c)
    store.stage_end(run_id, "prepare", c.out())
    report["prepare"] = c.out()

    c = Counts()
    store.stage_start(run_id, "triage")
    triage(con, run_id, prep, cfg, c)
    store.stage_end(run_id, "triage", c.out())
    report["triage"] = c.out()

    c = Counts()
    store.stage_start(run_id, "merge")
    groups = merge(con, run_id, cfg, c)
    store.stage_end(run_id, "merge", c.out())
    report["merge"] = c.out()

    c = Counts()
    store.stage_start(run_id, "apply")
    apply(con, run_id, groups, cfg, c)
    store.stage_end(run_id, "apply", c.out())
    report["apply"] = c.out()
    return report
