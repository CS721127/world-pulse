"""M3-3 origins, claims, credibility (plan 8.5 M3-3; contracts 8.10).

    pool       code    live, non-backfill, unverified events with no claim, first seen within
                       max_age_days (an older report may already have been decided: invariant 15)
    origins    code    independent origins from source roles and triage's `cites`: a relay chain
                       is one origin
    claims     judge   one call per event (prompts/claims.md): the statement, its kind, its own
                       date, its criteria; code computes close_after
    forecast   judge   one call per claim (prompts/forecast.md, the scored prompt): a probability,
                       in the memory arm; the record digest and patterns join its input in M3-9

Statements and probabilities come from different prompts, so the no-memory arm (M3-10) can give
the same statement its own probability with the same prompt. Not part of `wp daily` until the
user's M2-10 audit has passed; `wp claims` runs it alone (a dry run unless --write).
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

from . import cards, llm, structure
from .db import now
from .pipeline import RELAY_TIERS, Counts, llm_options
from .store import CLAIM_KINDS, InvariantError, Store

log = logging.getLogger("worldpulse.credibility")

CLAIMS, FORECAST = "claims", "forecast"
CLOSE_DAYS = {"launch_or_leak": 60, "funding_or_acquisition": 90, "policy": 180, "other": 90}
NAMED_DATE_GRACE = 30
_GENERIC = {"the", "technology", "tech", "news", "business", "world", "markets", "online", "com", "inc", "co"}
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class Config:
    max_events: int = 30        # claims written per run, earliest first seen first; the rest wait
    max_age_days: float = 3     # a write takes only events first seen this recently
    headlines: int = 6
    summary_chars: int = 400
    card_recent: int = 5
    workers: int = 3
    llm: dict = field(default_factory=dict)


# --------------------------------------------------------------- origins --
def outlet_key(name: str) -> str:
    toks = [t for t in re.findall(r"[a-z0-9]+", name.lower()) if t not in _GENERIC]
    return " ".join(toks) or name.lower().strip()


_CREDIT = re.compile(r"\(([^()]{2,80})\)\s*$")   # Techmeme: "... (Jody Godoy/Reuters)"


def relayed_outlet(title: str | None, url: str | None, source_url: str | None) -> str | None:
    """The outlet a relay item repeats, when triage named none: the credit at the end of its title,
    else the host of its link when that is not the relay's own site."""
    m = _CREDIT.search(title or "")
    if m:
        return m.group(1).split("/")[-1].strip()
    host = urlsplit(url or "").netloc.removeprefix("www.")
    own = urlsplit(source_url or "").netloc.removeprefix("www.")
    if host and own and host.split(".")[-2:] != own.split(".")[-2:]:
        return host.rsplit(".", 1)[0]
    return None


def origins(con: sqlite3.Connection, event_id: int) -> tuple[int, list[str]]:
    """Independent origins of an event: each outlet that published its own reporting, and each
    outlet a relay repeats (triage's `cites`, else relayed_outlet), counted once. A relay that
    names no source adds nothing beside other sources; alone, it is one origin. Outlets match on
    their name's significant words ("Bloomberg" and "Bloomberg Technology" are one)."""
    rows = con.execute(
        "SELECT s.name, s.tier, s.url source_url, es.role, t.cites, r.title, r.url FROM event_sources es"
        " JOIN raw_items r ON r.id = es.raw_item_id JOIN sources s ON s.id = r.source_id"
        " LEFT JOIN item_triage t ON t.raw_item_id = r.id WHERE es.event_id = ?", (event_id,)).fetchall()
    keys = set()
    for r in rows:
        relay = r["tier"] in RELAY_TIERS or r["role"] == "relay"
        named = r["cites"] or (relayed_outlet(r["title"], r["url"], r["source_url"]) if relay else None)
        if named:
            keys.add(outlet_key(named))
        elif not relay:
            keys.add(outlet_key(r["name"]))
    found: list[str] = []
    for k in sorted(keys, key=lambda k: (len(k.split()), k)):
        words = set(k.split())
        if not any(words <= set(m.split()) or set(m.split()) <= words for m in found):
            found.append(k)
    if not found and rows:
        found = ["an unnamed source behind the relays"]
    return len(found), found


def close_after(kind: str, named_date: str | None, first_seen: str) -> str:
    """The product document's defaults: 60, 90 or 180 days by kind, or the named date plus 30."""
    if named_date:
        return (date.fromisoformat(named_date) + timedelta(days=NAMED_DATE_GRACE)).isoformat()
    return (date.fromisoformat(first_seen[:10]) + timedelta(days=CLOSE_DAYS[kind])).isoformat()


# ------------------------------------------------------------------ pool --
DEFAULT = "default"   # max_age_days: the Config's; None: no limit (dry runs only)


def pool(con: sqlite3.Connection, cfg: Config = Config(), *, max_age_days=DEFAULT,
         event_ids=None) -> list[sqlite3.Row]:
    age = cfg.max_age_days if max_age_days == DEFAULT else max_age_days
    sql = ("SELECT e.* FROM events e WHERE e.status = 'unverified' AND e.is_backfill = 0 AND e.retired_at IS NULL"
           " AND NOT EXISTS (SELECT 1 FROM claims c WHERE c.event_id = e.id)")
    args: list = []
    if age is not None:
        sql += " AND e.first_seen_at >= ?"
        args.append((datetime.now(timezone.utc) - timedelta(days=age)).isoformat(timespec="seconds"))
    if event_ids is not None:
        sql += f" AND e.id IN ({','.join(str(int(e)) for e in event_ids) or 'NULL'})"
    return con.execute(sql + " ORDER BY e.first_seen_at, e.id", args).fetchall()


def _thread_of(con, event_id: int) -> int | None:
    r = con.execute("SELECT et.thread_id FROM event_threads et JOIN threads th ON th.id = et.thread_id"
                    " WHERE et.event_id = ? AND et.invalidated_at IS NULL AND th.merged_into IS NULL"
                    " ORDER BY et.kind = 'formal' DESC, et.id LIMIT 1", (event_id,)).fetchone()
    return r[0] if r else None


def event_facts(con, ev: sqlite3.Row, cfg: Config) -> str:
    roles = con.execute(
        "SELECT s.name, s.tier, es.role, t.cites FROM event_sources es JOIN raw_items r ON r.id = es.raw_item_id"
        " JOIN sources s ON s.id = r.source_id LEFT JOIN item_triage t ON t.raw_item_id = r.id"
        " WHERE es.event_id = ? ORDER BY r.id", (ev["id"],)).fetchall()
    lines = [f"Event [#{ev['id']}], {ev['occurred_at'][:10]}, unverified: {ev['title']}"]
    if ev["summary"]:
        lines.append(f"Summary: {ev['summary']}")
    lines += ["source: " + h for h in cards.headlines(con, [ev["id"]], limit=cfg.headlines,
                                                       summary_chars=cfg.summary_chars, site=True)[ev["id"]]]
    lines.append("Roles: " + "; ".join(
        f"{r['name']} ({r['tier']}, {r['role']}" + (f", citing {r['cites']}" if r["cites"] else "") + ")"
        for r in roles))
    return "\n".join(lines)


# ---------------------------------------------------------------- checks --
def check_claim(obj, v: dict) -> list[str]:
    if not isinstance(obj, dict):
        return ["reply with one JSON object"]
    p = []
    for k in ("statement", "criteria"):
        if not isinstance(obj.get(k), str) or not obj[k].strip():
            p.append(f"{k} must be a non-empty string")
    if isinstance(obj.get("statement"), str) and len(obj["statement"]) > 400:
        p.append("statement must be one sentence")
    if obj.get("kind") not in CLAIM_KINDS:
        p.append(f"kind must be one of {sorted(CLAIM_KINDS)}")
    nd = obj.get("named_date")
    if nd is not None:
        try:
            if not (isinstance(nd, str) and _DAY.match(nd) and date.fromisoformat(nd)):
                raise ValueError
        except ValueError:
            p.append("named_date must be YYYY-MM-DD or null")
    return p


def check_forecast(obj, v: dict) -> list[str]:
    if not isinstance(obj, dict) or not isinstance(obj.get("forecasts"), list):
        return ['reply with {"forecasts": [...], "pattern_use": ...}']
    p, seen = [], []
    for f in obj["forecasts"]:
        if not isinstance(f, dict):
            p.append("each forecast is an object")
            continue
        seen.append(f.get("id"))
        pr = f.get("probability")
        if isinstance(pr, bool) or not isinstance(pr, (int, float)) or not 0.01 <= pr <= 0.99:
            p.append(f"{f.get('id')}: probability must be a number from 0.01 to 0.99")
        if not isinstance(f.get("rationale"), str) or not f["rationale"].strip():
            p.append(f"{f.get('id')}: rationale must be a non-empty string")
    if sorted(map(str, seen)) != sorted(v["_ids"]):
        p.append(f"give exactly one forecast for each of the ids {v['_ids']}")
    u = obj.get("pattern_use")
    if u is not None and not v.get("_patterns"):
        p.append("pattern_use must be null: no pattern was given")
    elif u is not None:
        if not isinstance(u, dict) or u.get("pattern") not in v["_patterns"]:
            p.append(f"pattern_use names one of the patterns shown ({v['_patterns']}) or is null")
        elif str(u.get("id")) not in map(str, v["_ids"]):
            p.append("pattern_use names the statement it concerns by its id")
        elif u.get("chose") not in ("pattern", "history") or not all(
                isinstance(u.get(k), str) and u[k].strip() for k in ("pattern_said", "history_said")):
            p.append('pattern_use needs "pattern_said", "history_said" and "chose": "pattern" or "history"')
    return p


# ------------------------------------------------------------- forecast --
def scored_versions() -> dict[str, str]:
    """Versions of the scored prompts that exist (plan 8.3): with the judge model, they name the series."""
    out = {}
    for name in sorted(llm.SCORED_PROMPTS):
        try:
            out[name] = llm.load_prompt(name).version
        except FileNotFoundError:
            continue
    return out


def forecast_input(statements: list[dict], cards_text: str, *, memory: str = "", patterns=()) -> dict:
    """One forecast call. statements: {id, statement, criteria, due, and any context lines}. memory: the
    record and patterns block of the memory arm (record.Memory), patterns: the ids it shows."""
    lines = []
    for s in statements:
        lines.append(f"[{s['id']}] {s['statement']}\n    criteria: {s['criteria']}\n    due: {s['due']}"
                     + "".join(f"\n    {k}: {s[k]}" for k in ("origins", "first_seen") if s.get(k) is not None))
    return {"today": now()[:10], "statements": "\n".join(lines), "cards": cards_text,
            "memory": ("\nYOUR RECORD AND PATTERNS (earlier judgments, not evidence)\n" + memory + "\n") if memory else "",
            "pattern_rule": ('When a pattern above and the thread\'s own history point different ways for a statement,'
                             ' set "pattern_use" to {"id": the statement\'s id, "pattern": the pattern\'s number,'
                             ' "pattern_said": "...", "history_said": "...", "chose": "pattern" or "history"};'
                             ' otherwise null.') if patterns else "",
            "_ids": [s["id"] for s in statements], "_memory": bool(memory), "_patterns": list(patterns)}


# ----------------------------------------------------------------- stage --
def run(con: sqlite3.Connection, run_id: int | None, cfg: Config = Config(), counts=None, *, dry_run: bool = False,
        max_age_days=DEFAULT, event_ids=None, echo=print) -> list[dict]:
    """Claims and their first probabilities. Returns one record per event. Counts: pool, capped,
    claimed, forecast, pending, write_failed, plus llm_* from the meter."""
    if not dry_run and run_id is None:
        raise ValueError("the claims stage needs a run unless dry_run")
    if not dry_run and max_age_days != DEFAULT and (max_age_days is None or max_age_days > cfg.max_age_days):
        raise ValueError(f"a write takes events first seen within {cfg.max_age_days} days (invariant 15)")
    c = counts if isinstance(counts, Counts) else Counts()
    meter = c.metered()
    store = Store(con)
    events = pool(con, cfg, max_age_days=max_age_days, event_ids=event_ids)
    c["pool"] += len(events)
    chosen = events[:cfg.max_events]
    c["capped"] += len(events) - len(chosen)
    if not chosen:
        if isinstance(counts, dict):
            counts.update(c.out())
        return []
    batch = []
    for ev in chosen:
        n, who = origins(con, ev["id"])
        t = _thread_of(con, ev["id"])
        card = cards.thread_card(con, t, recent=cfg.card_recent, exclude_events=[ev["id"]]) if t else ""
        batch.append({"event": event_facts(con, ev, cfg), "origins": f"{n} ({', '.join(who)})",
                      "card": card, "_event": ev, "_n": n, "_thread": t})
    mark = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
    llm_con, scratch = (structure._scratch_copy(con) if dry_run else (con, None))
    rid = None if dry_run else run_id
    out = []
    from . import record
    mem = record.Memory(con, run_id, dry_run=dry_run)
    try:
        answers = llm.complete_many(llm_con, rid, CLAIMS, batch, check_claim, workers=cfg.workers, meter=meter,
                                    **llm_options(cfg, CLAIMS))
        asks, recs, shadows = [], [], []
        for b, a in zip(batch, answers):
            ev = b["_event"]
            rec = {"event": ev["id"], "title": ev["title"], "origins": b["origins"], "thread": b["_thread"],
                   "claim": a, "claim_id": None, "probability": None, "rationale": None, "note": None}
            recs.append(rec)
            if a is None:
                c["pending"] += 1
                rec["note"] = "no valid claim; waits"
                continue
            rec["close_after"] = close_after(a["kind"], a.get("named_date"), ev["first_seen_at"])
            key = f"claim:{ev['id']}"
            memory = mem.block(b["_thread"], ev["topic_id"])
            sts = [{"id": key, "statement": a["statement"], "criteria": a["criteria"], "due": rec["close_after"],
                    "origins": b["origins"], "first_seen": ev["first_seen_at"][:10]}]
            text = "FACTS\n" + b["event"] + ("\n\n" + b["card"] if b["card"] else "")
            asks.append((rec, forecast_input(sts, text, memory=memory, patterns=mem.patterns(memory))))
            sh = record.shadow_input(mem, memory, sts, text, "claim")
            if sh:
                shadows.append((rec, sh))
        probs = llm.complete_many(llm_con, rid, FORECAST, [x for _, x in asks] + [x for _, x in shadows],
                                  check_forecast, workers=cfg.workers, meter=meter,
                                  **llm_options(cfg, FORECAST)) if asks else []
        for (rec, _), p in zip(shadows, probs[len(asks):]):
            rec["_shadow"] = record.shadow_probs(p)
    finally:
        if scratch:
            structure._keep_calls(llm_con, con, mark)
            llm_con.close()
            os.unlink(scratch)
    for (rec, _), p in zip(asks, probs):
        if p is not None:
            f = p["forecasts"][0]
            rec["probability"], rec["rationale"], rec["_reply"] = float(f["probability"]), f["rationale"], p
    series = None
    if not dry_run:
        series = store.ensure_series(run_id, llm.model_for(llm.load_prompt(FORECAST).tier), scored_versions())
    for b, rec in zip(batch, recs):
        a = rec["claim"]
        if a is None:
            out.append(rec)
            continue
        if rec["probability"] is None:
            c["pending"] += 1     # claim and probability are written together; the claim's answer is cached
            rec["note"] = "no valid forecast; waits"
            out.append(rec)
            continue
        if dry_run:
            c["claimed"] += 1
            c["forecast"] += 1
            echo(_describe(rec))
            out.append(rec)
            continue
        try:
            with store.tx():
                rec["claim_id"] = store.add_claim(run_id, rec["event"], a["statement"], a["kind"], a["criteria"],
                                                  rec["close_after"], b["_n"], named_date=a.get("named_date"))
                fid = store.add_forecast(run_id, "claim", rec["claim_id"], rec["probability"], series_id=series,
                                         arm="memory", rationale=rec["rationale"], origins_seen=b["_n"])
                record.record_use(store, run_id, rec["_reply"], {f"claim:{rec['event']}": fid})
                sp = rec.get("_shadow", {}).get(f"claim:{rec['event']}")
                if sp:
                    store.add_forecast(run_id, "claim", rec["claim_id"], sp[0], series_id=series, arm="no_memory",
                                       rationale=sp[1], origins_seen=b["_n"])
        except InvariantError as err:
            c["write_failed"] += 1
            rec["note"] = f"not written: {err}"
            log.warning("claims: event %d not written (%s)", rec["event"], err)
            out.append(rec)
            continue
        c["claimed"] += 1
        c["forecast"] += 1
        out.append(rec)
    if isinstance(counts, dict):
        counts.update(c.out())
    return out


def _describe(rec: dict) -> str:
    a = rec["claim"]
    p = "—" if rec["probability"] is None else f"{rec['probability']:.2f}"
    return (f"#{rec['event']} {rec['title']}\n    origins {rec['origins']}"
            + (f", thread T{rec['thread']}" if rec["thread"] else "")
            + f"\n    claim ({a['kind']}, named {a.get('named_date')}, closes {rec['close_after']}): {a['statement']}"
            + f"\n    criteria: {a['criteria']}\n    p = {p}: {rec['rationale']}")


def run_claims(con: sqlite3.Connection, run_id: int, cfg: Config = Config()) -> dict:
    """run() as a recorded stage of a run."""
    store = Store(con)
    c = Counts()
    store.stage_start(run_id, "claims")
    run(con, run_id, cfg, c)
    store.stage_end(run_id, "claims", c.out())
    return c.out()


def json_report(recs: list[dict]) -> str:
    return json.dumps(recs, indent=1, ensure_ascii=False, default=str)
