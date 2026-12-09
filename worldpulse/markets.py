"""M3-7 market questions (plan 8.5).

Daily, code reads open Polymarket questions in a few tags, keeps the Yes/No ones that close within 7 to
45 days and name the subject of an active thread, and takes at most one per Polymarket event until 20
are open. For each, the judge commits a probability with `forecast` without seeing the market: the list
the questions come from carries prices, and the parser drops them unread. Only after the commitment is
written does code read the price (`market_prices`); when the two differ by more than 0.25, a second call
(`market_review`) sees the price and gives a revised probability, kept beside the first. Open questions
are resolved from the market's own API, in code. Public market data only; nothing about the user is sent.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from . import cards, credibility, llm, structure
from .db import now
from .entities import Matcher
from .fetch import GENERIC_UA
from .pipeline import Counts, llm_options
from .store import InvariantError, Store

log = logging.getLogger("worldpulse.markets")

API = "https://gamma-api.polymarket.com"
SOURCE = "polymarket"
FORECAST = credibility.FORECAST
REVIEW = "market_review"


@dataclass(frozen=True)
class Config:
    tags: tuple = ("ai", "tech", "business", "economy", "science", "politics", "geopolitics")
    min_days: int = 7             # a question closes within 7 to 45 days of being taken
    max_days: int = 45
    max_open: int = 20
    per_entity: int = 3           # open questions naming any one entity: no single company fills the slate
    review_gap: float = 0.25      # |blind - price| above this: one review call that sees the price
    void_after_days: int = 60     # a question its market has not resolved this long after closing is void
    criteria_chars: int = 900     # of the market's resolution rules
    max_cards: int = 2            # thread cards shown with a question
    card_recent: int = 3
    page: int = 100               # the API's largest page
    max_offset: int = 2000        # the API refuses offsets beyond this
    timeout: float = 40
    retries: int = 3
    workers: int = 3
    llm: dict = field(default_factory=dict)


# ------------------------------------------------------------------ API --
class Api:
    """Read-only access to the Gamma API, with retries: it often times out."""

    def __init__(self, cfg: Config = Config()):
        self.cfg = cfg
        self.http = httpx.Client(base_url=API, headers={"User-Agent": GENERIC_UA}, timeout=cfg.timeout)

    def get(self, path: str, params: dict | None = None):
        err = None
        for i in range(self.cfg.retries + 1):
            try:
                r = self.http.get(path, params=params)
                if r.status_code == 200:
                    return r.json()
                if r.status_code < 500 and r.status_code != 429:
                    raise RuntimeError(f"{path}: HTTP {r.status_code} {r.text[:120]}")
                err = RuntimeError(f"{path}: HTTP {r.status_code}")
            except httpx.TransportError as e:
                err = e
            time.sleep(2 * (i + 1))
        raise RuntimeError(f"{path}: gave up after {self.cfg.retries + 1} tries ({err})")

    def events(self, tag: str, lo: datetime, hi: datetime):
        off = 0
        while off <= self.cfg.max_offset:
            page = self.get("/events", {"closed": "false", "tag_slug": tag, "limit": self.cfg.page, "offset": off,
                                        "end_date_min": lo.isoformat(), "end_date_max": hi.isoformat()})
            yield from page
            if len(page) < self.cfg.page:
                return
            off += self.cfg.page

    def market(self, external_id: str) -> dict:
        return self.get(f"/markets/{external_id}")


def _yes_no(m: dict) -> list[str] | None:
    try:
        out = json.loads(m.get("outcomes") or "null")
    except (TypeError, ValueError):
        return None
    return out if out == ["Yes", "No"] else None


def _when(s: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat((s or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_market(m: dict, event: dict) -> dict | None:
    """The fields code keeps of a market: never its price (outcomePrices, bestBid, lastTradePrice ...)."""
    end = _when(m.get("endDate"))
    if not _yes_no(m) or end is None or not m.get("question"):
        return None
    return {"external_id": str(m["id"]), "question": m["question"].strip(),
            "rules": (m.get("description") or "").strip(), "close_at": end.isoformat(timespec="seconds"),
            "url": f"https://polymarket.com/event/{event.get('slug') or m.get('slug')}",
            "event": str(event.get("id")), "event_title": event.get("title") or "",
            "volume": float(m.get("volumeNum") or 0), "open": bool(m.get("active")) and not m.get("closed")}


def price_of(raw: dict) -> float | None:
    """The price of "Yes" in a single-market response."""
    try:
        prices = [float(x) for x in json.loads(raw.get("outcomePrices") or "null")]
    except (TypeError, ValueError):
        return None
    return prices[0] if _yes_no(raw) and len(prices) == 2 else None


def resolution_of(raw: dict) -> str | None:
    """'true', 'false' or 'void' once the market has resolved; None while it has not."""
    if not raw.get("closed") or raw.get("umaResolutionStatus") != "resolved":
        return None
    p = price_of(raw)
    if p is None:
        return "void"
    return "true" if p >= 0.99 else "false" if p <= 0.01 else "void"


def fetch_candidates(api: Api, cfg: Config = Config(), *, today: datetime | None = None) -> list[dict]:
    today = today or datetime.now(timezone.utc)
    lo, hi = today + timedelta(days=cfg.min_days), today + timedelta(days=cfg.max_days)
    seen: dict[str, dict] = {}
    for tag in cfg.tags:
        for ev in api.events(tag, lo, hi):
            for m in ev.get("markets") or []:
                q = parse_market(m, ev)
                if q and q["open"] and lo.isoformat() <= q["close_at"] <= hi.isoformat():
                    seen.setdefault(q["external_id"], q)
    return list(seen.values())


# ------------------------------------------------------------ selection --
def open_markets(con: sqlite3.Connection) -> list[sqlite3.Row]:
    st = Store(con)
    rows = con.execute("SELECT p.*, q.external_id, q.question, q.close_at, q.matched FROM predictions p"
                       " JOIN market_questions q ON q.id = p.market_question_id WHERE p.kind = 'market'"
                       " ORDER BY p.id").fetchall()
    return [r for r in rows if st.target_status("prediction", r["id"]) == "open"]


def subjects(con: sqlite3.Connection) -> dict[int, list[int]]:
    """{entity: [active threads it is the subject of]}."""
    out: dict[int, list[int]] = {}
    for r in con.execute("SELECT te.entity_id, te.thread_id FROM thread_entities te JOIN threads t ON t.id = te.thread_id"
                         " WHERE t.status = 'active' AND te.role = 'subject' AND te.removed_at IS NULL"
                         " ORDER BY te.thread_id"):
        out.setdefault(r[0], []).append(r[1])
    return out


def select(con: sqlite3.Connection, candidates: list[dict], cfg: Config = Config()) -> list[dict]:
    """Questions naming the subject of an active thread, one per Polymarket event (the most traded), then by
    volume with at most per_entity open per entity, as many as keep at most max_open open. Price plays no part."""
    room = cfg.max_open - len(open_markets(con))
    if room <= 0:
        return []
    taken = {r[0] for r in con.execute("SELECT external_id FROM market_questions WHERE source = ?", (SOURCE,))}
    busy, load = set(), {}
    for r in open_markets(con):
        m = json.loads(r["matched"])
        busy.add(m.get("event"))
        for e in m.get("entities", []):
            load[e] = load.get(e, 0) + 1
    subj = subjects(con)
    names = {r[0]: r[1] for r in con.execute("SELECT id, name FROM entities")}
    matcher = Matcher(con)
    best: dict[str, dict] = {}
    for q in candidates:
        if q["external_id"] in taken or q["event"] in busy:
            continue
        ents = sorted(e for e in matcher.match(q["question"]) if e in subj)
        if not ents:
            continue
        threads = sorted({t for e in ents for t in subj[e]})
        q = {**q, "entities": ents, "entity_names": [names[e] for e in ents], "threads": threads}
        cur = best.get(q["event"])
        if cur is None or q["volume"] > cur["volume"]:
            best[q["event"]] = q
    out = []
    for q in sorted(best.values(), key=lambda q: (-q["volume"], q["external_id"])):
        if len(out) >= room:
            break
        if any(load.get(e, 0) >= cfg.per_entity for e in q["entities"]):
            continue
        out.append(q)
        for e in q["entities"]:
            load[e] = load.get(e, 0) + 1
    return out


# ----------------------------------------------------------------- input --
def relevant_threads(con, question: str, threads: list[int], k: int) -> list[int]:
    """The k threads whose title and current state read closest to the question (local embeddings)."""
    if len(threads) <= k:
        return list(threads)
    from .embed import _model
    import numpy as np
    texts = []
    for t in threads:
        title = con.execute("SELECT title FROM threads WHERE id = ?", (t,)).fetchone()[0]
        v = con.execute("SELECT state_points FROM thread_versions WHERE thread_id = ? AND superseded_at IS NULL",
                        (t,)).fetchone()
        texts.append(title + ". " + " ".join(json.loads(v[0]) if v else []))
    vecs = np.array(list(_model().embed([question] + texts)), dtype=np.float32)
    vecs /= np.linalg.norm(vecs, axis=1, keepdims=True) + 1e-12
    sims = vecs[1:] @ vecs[0]
    return [threads[i] for i in sorted(range(len(threads)), key=lambda i: (-sims[i], threads[i]))[:k]]


def _cards(con, q: dict, cfg: Config) -> tuple[str, list[int]]:
    ts = relevant_threads(con, q["question"], q["threads"], cfg.max_cards)
    return "\n\n".join(cards.thread_card(con, t, recent=cfg.card_recent) for t in ts), ts


def statement(q: dict, cfg: Config) -> dict:
    rules = q["rules"]
    if len(rules) > cfg.criteria_chars:
        rules = rules[:cfg.criteria_chars].rsplit(" ", 1)[0] + " ..."
    return {"id": f"mkt:{q['external_id']}", "statement": q["question"],
            "criteria": rules or "resolves Yes as the market's rules state", "due": q["close_at"][:10]}


def review_input(q: dict, s: dict, blind: float, rationale: str, price: float, cards_text: str) -> dict:
    return {"today": now()[:10], "statement": s["statement"], "criteria": s["criteria"], "due": s["due"],
            "blind": f"{blind:.2f}", "blind_rationale": rationale, "price": f"{price:.3f}", "cards": cards_text}


def check_review(obj, v: dict) -> list[str]:
    if not isinstance(obj, dict):
        return ['reply with {"probability": ..., "rationale": "..."}']
    p = []
    pr = obj.get("probability")
    if isinstance(pr, bool) or not isinstance(pr, (int, float)) or not 0.01 <= pr <= 0.99:
        p.append("probability must be a number from 0.01 to 0.99")
    if not isinstance(obj.get("rationale"), str) or not obj["rationale"].strip():
        p.append("rationale must be a non-empty string")
    return p


# ----------------------------------------------------------------- stage --
def resolve_open(con, api: Api, run_id: int | None, c: Counts, cfg: Config = Config(), *, dry_run: bool,
                 echo=print) -> None:
    st = Store(con)
    stale = (datetime.now(timezone.utc) - timedelta(days=cfg.void_after_days)).isoformat(timespec="seconds")
    for r in open_markets(con):
        try:
            raw = api.market(r["external_id"])
        except RuntimeError as err:
            c["api_failed"] += 1
            log.warning("markets: %s not read (%s)", r["external_id"], err)
            continue
        res = resolution_of(raw)
        if res is None and r["close_at"] < stale:
            res, reason = "void", f"not resolved by its market {cfg.void_after_days} days after closing"
        elif res is None:
            continue
        else:
            reason = f"Polymarket resolved the question {'Yes' if res == 'true' else 'No' if res == 'false' else 'void'}"
        c[f"resolved_{res}"] += 1
        if dry_run:
            echo(f"prediction {r['id']} ({r['question']}): {res}")
            continue
        st.set_outcome(run_id, "prediction", r["id"], res, reason, by_code=True)


def run(con: sqlite3.Connection, run_id: int | None, cfg: Config = Config(), counts=None, *, dry_run: bool = False,
        api: Api | None = None, candidates: list[dict] | None = None, echo=print) -> list[dict]:
    """Counts: candidates, taken, forecast, priced, reviewed, pending, write_failed, api_failed, resolved_*,
    plus llm_* from the meter. A dry run calls the model and reads prices, and writes nothing."""
    if not dry_run and run_id is None:
        raise ValueError("the markets stage needs a run unless dry_run")
    c = counts if isinstance(counts, Counts) else Counts()
    meter = c.metered()
    store = Store(con)
    api = api or Api(cfg)
    resolve_open(con, api, run_id, c, cfg, dry_run=dry_run, echo=echo)
    if candidates is None:
        try:
            candidates = fetch_candidates(api, cfg) if len(open_markets(con)) < cfg.max_open else []
        except RuntimeError as err:
            c["api_failed"] += 1
            log.warning("markets: candidates not fetched (%s)", err)
            candidates = []
    c["candidates"] += len(candidates)
    chosen = select(con, candidates, cfg)
    c["taken"] += len(chosen)
    recs = []
    if not chosen:
        if isinstance(counts, dict):
            counts.update(c.out())
        return recs
    from . import record
    mem = record.Memory(con, run_id, dry_run=dry_run)
    asks = []
    for q in chosen:
        s = statement(q, cfg)
        text, ts = _cards(con, q, cfg)
        memory = mem.block(ts[0] if ts else None)
        recs.append({"q": q, "s": s, "cards": text, "blind": None, "rationale": None, "price": None,
                     "review": None, "prediction": None, "note": None})
        asks.append(credibility.forecast_input([s], text, memory=memory, patterns=mem.patterns(memory)))
        recs[-1]["_shadow_in"] = record.shadow_input(mem, memory, [s], text, "market")
    mark = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
    llm_con, scratch = (structure._scratch_copy(con) if dry_run else (con, None))
    rid = None if dry_run else run_id
    try:
        shadows = [r for r in recs if r["_shadow_in"]]
        probs = llm.complete_many(llm_con, rid, FORECAST, asks + [r["_shadow_in"] for r in shadows],
                                  credibility.check_forecast, workers=cfg.workers, meter=meter,
                                  **llm_options(cfg, FORECAST))
        for r, p in zip(shadows, probs[len(asks):]):
            r["_shadow"] = record.shadow_probs(p)
        series = None if dry_run else store.ensure_series(
            run_id, llm.model_for(llm.load_prompt(FORECAST).tier), credibility.scored_versions())
        for rec, p in zip(recs, probs):
            q, s = rec["q"], rec["s"]
            if p is None:
                c["pending"] += 1
                rec["note"] = "no valid forecast; not taken"
                continue
            f = p["forecasts"][0]
            rec["blind"], rec["rationale"] = float(f["probability"]), f["rationale"]
            if not dry_run:
                try:
                    with store.tx():
                        mq = store.add_market_question(
                            SOURCE, q["external_id"], q["question"], q["close_at"],
                            {"entities": q["entities"], "threads": q["threads"], "event": q["event"],
                             "event_title": q["event_title"]}, url=q["url"])
                        rec["prediction"] = store.add_prediction(run_id, "market", q["question"], s["due"],
                                                                 s["criteria"], market_question_id=mq)
                        fid = store.add_forecast(run_id, "prediction", rec["prediction"], rec["blind"],
                                                 series_id=series, arm="memory", rationale=rec["rationale"])
                        record.record_use(store, run_id, p, {s["id"]: fid})
                        sp = rec.get("_shadow", {}).get(s["id"])
                        if sp:      # blind too: written before the price is read
                            store.add_forecast(run_id, "prediction", rec["prediction"], sp[0], series_id=series,
                                               arm="no_memory", rationale=sp[1])
                except InvariantError as err:
                    c["write_failed"] += 1
                    rec["note"] = f"not written: {err}"
                    log.warning("markets: %s not written (%s)", q["external_id"], err)
                    continue
            c["forecast"] += 1
            # Only now is the price read: the commitment above is on record first.
            try:
                rec["price"] = price_of(api.market(q["external_id"]))
            except RuntimeError as err:
                c["api_failed"] += 1
                log.warning("markets: price of %s not read (%s)", q["external_id"], err)
            if rec["price"] is None:
                continue
            c["priced"] += 1
            if not dry_run:
                store.add_market_price(run_id, mq, rec["price"])
        reviews = [r for r in recs if r["price"] is not None and abs(r["blind"] - r["price"]) > cfg.review_gap]
        answers = llm.complete_many(
            llm_con, rid, REVIEW,
            [review_input(r["q"], r["s"], r["blind"], r["rationale"], r["price"], r["cards"]) for r in reviews],
            check_review, workers=cfg.workers, meter=meter, **llm_options(cfg, REVIEW)) if reviews else []
        for rec, a in zip(reviews, answers):
            if a is None:
                c["pending"] += 1
                continue
            rec["review"] = {"probability": float(a["probability"]), "rationale": a["rationale"]}
            c["reviewed"] += 1
            if not dry_run:
                store.add_forecast(run_id, "prediction", rec["prediction"], rec["review"]["probability"],
                                   series_id=series, arm="memory", rationale=a["rationale"],
                                   market_price=rec["price"], blind=False)
    finally:
        if scratch:
            structure._keep_calls(llm_con, con, mark)
            llm_con.close()
            os.unlink(scratch)
    for rec in recs:
        echo(_describe(rec))
    if isinstance(counts, dict):
        counts.update(c.out())
    return recs


def _describe(rec: dict) -> str:
    q = rec["q"]
    line = f"{q['close_at'][:10]} {q['question']}  [{', '.join(q['entity_names'])}; T{','.join(map(str, q['threads']))}]"
    if rec["blind"] is None:
        return line + f"\n    {rec['note']}"
    line += f"\n    blind {rec['blind']:.2f}: {rec['rationale']}"
    if rec["price"] is not None:
        line += f"\n    market {rec['price']:.3f}"
    if rec["review"]:
        line += f"\n    review {rec['review']['probability']:.2f}: {rec['review']['rationale']}"
    if rec["note"]:
        line += f"\n    {rec['note']}"
    return line


def run_markets(con: sqlite3.Connection, run_id: int, cfg: Config = Config()) -> dict:
    store = Store(con)
    c = Counts()
    store.stage_start(run_id, "markets")
    run(con, run_id, cfg, c)
    store.stage_end(run_id, "markets", c.out())
    return c.out()
