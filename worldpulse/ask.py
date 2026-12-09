"""M3-11 asking (plan 8.5 M3-11): a question answered from the world model alone.

Code retrieves the closest thread cards, topic narratives and events by entity and similarity (local
embeddings). When nothing reaches the floor the answer is that the world model does not hold this, with
no model call. Otherwise one judge-tier call answers, keeping what sources reported (every sentence citing
events) apart from what the model makes of it (every sentence citing events or threads); code rejects an
uncited sentence or a citation to anything not shown. The question and answer go to user.db only, and the
model call's cache to a separate calls database, so nothing about a question enters world.db.
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field

import numpy as np

from . import cards, db, llm
from .db import now
from .entities import Matcher
from .pipeline import Counts, llm_options
from .store import CITATION, THREAD_CITATION, add_question, narrative_sentences

PROMPT = "ask"
NOT_HELD = "The world model does not hold this: nothing in it is close enough to the question to answer from."
CALLS_DB = db.DATA / "ask" / "calls.db"


@dataclass(frozen=True)
class Config:
    floor: float = 0.70           # cosine of question to a thread, narrative or event; below it, nothing is held
    entity_bonus: float = 0.05    # added when the question names an entity of the thread or event
    max_threads: int = 4
    max_narratives: int = 2
    max_events: int = 10
    card_recent: int = 5
    llm: dict = field(default_factory=dict)


# -------------------------------------------------------------- retrieve --
def _embed(texts: list[str]) -> np.ndarray:
    from .embed import _model
    v = np.array(list(_model().embed(texts)), dtype=np.float32)
    return v / (np.linalg.norm(v, axis=1, keepdims=True) + 1e-12)


def _query(question: str) -> np.ndarray:
    from .embed import _model
    v = np.array(list(_model().query_embed([question])), dtype=np.float32) if hasattr(_model(), "query_embed") \
        else _embed([question])
    return (v / (np.linalg.norm(v, axis=1, keepdims=True) + 1e-12))[0]


def retrieve(con: sqlite3.Connection, question: str, cfg: Config = Config()) -> dict:
    """{threads, narratives, events}: each a list of (id, score), best first, all at or above the floor."""
    q = _query(question)
    named = Matcher(con).match(question)
    # threads: title and current points
    th = con.execute("SELECT t.id, t.title, v.state_points FROM threads t JOIN thread_versions v ON v.thread_id = t.id"
                     " AND v.superseded_at IS NULL WHERE t.status = 'active'").fetchall()
    t_ents: dict[int, set] = {}
    for r in con.execute("SELECT thread_id, entity_id FROM thread_entities WHERE removed_at IS NULL"):
        t_ents.setdefault(r[0], set()).add(r[1])
    threads = []
    if th:
        vec = _embed([r["title"] + ". " + " ".join(re.sub(r"\[#\d+\]", "", p) for p in json.loads(r["state_points"]))
                      for r in th])
        for r, s in zip(th, vec @ q):
            threads.append((r["id"], float(s) + cfg.entity_bonus * bool(named & t_ents.get(r["id"], set()))))
    # topic narratives in force
    nr = con.execute("SELECT topic_id, narrative FROM topic_versions WHERE superseded_at IS NULL").fetchall()
    narratives = []
    if nr:
        for r, s in zip(nr, _embed([re.sub(r"\[T?#\d+\]", "", r["narrative"]) for r in nr]) @ q):
            narratives.append((r["topic_id"], float(s)))
    # events: their sources' stored vectors (the best item stands for the event)
    from .embed import load
    rows = con.execute("SELECT es.event_id, es.raw_item_id FROM event_sources es JOIN events e ON e.id = es.event_id"
                       " WHERE e.retired_at IS NULL").fetchall()
    ids, mat = load(con, [r[1] for r in rows])
    by_item = dict(zip(ids, mat @ q)) if len(ids) else {}
    best: dict[int, float] = {}
    for r in rows:
        s = by_item.get(r[1])
        if s is not None and s > best.get(r[0], -1):
            best[r[0]] = float(s)
    e_ents: dict[int, set] = {}
    if named:
        for r in con.execute(f"SELECT event_id, entity_id FROM event_entities WHERE entity_id IN"
                             f" ({','.join(str(int(e)) for e in named)})"):
            e_ents.setdefault(r[0], set()).add(r[1])
    events = [(e, s + cfg.entity_bonus * bool(e_ents.get(e))) for e, s in best.items()]
    keep = lambda xs, k: sorted([x for x in xs if x[1] >= cfg.floor], key=lambda x: (-x[1], x[0]))[:k]
    return {"threads": keep(threads, cfg.max_threads), "narratives": keep(narratives, cfg.max_narratives),
            "events": keep(events, cfg.max_events), "entities": sorted(named)}


# ----------------------------------------------------------------- input --
FACT_LINE = re.compile(r"^\s+\[#(\d+)\] \d{4}-\d\d-\d\d", re.M)


def ask_input(con, question: str, got: dict, cfg: Config) -> dict:
    """Every event the answer may cite has its own line in the input: the FACTS on the cards, the retrieved
    events (with what their sources published), and, by title, the events the earlier judgment cites."""
    tids = [t for t, _ in got["threads"]]
    card_list = [cards.thread_card(con, t, recent=cfg.card_recent) for t in tids]
    card_text = "\n\n".join(card_list)
    lined = {int(x) for c in card_list for x in FACT_LINE.findall(c)}
    judged = [int(x) for c in card_list for x in CITATION.findall(c)]
    names = {r[0]: r[1] for r in con.execute("SELECT id, name FROM topics")}
    narr = []
    for tp, _ in got["narratives"]:
        r = con.execute("SELECT narrative FROM topic_versions WHERE topic_id = ? AND superseded_at IS NULL",
                        (tp,)).fetchone()
        narr.append(f"{names.get(tp, tp)}: {r[0]}")
        judged += [int(x) for x in CITATION.findall(r[0])]
        tids += [int(x) for x in THREAD_CITATION.findall(r[0]) if int(x) not in tids]
    ev = [e for e, _ in got["events"] if e not in lined]
    lines = cards.event_lines(con, ev)
    heads = cards.headlines(con, ev, limit=2)
    ev_text = "\n".join(lines[e] + "".join(f"\n    source: {h}" for h in heads[e]) for e in ev)
    rest = [e for e in dict.fromkeys(judged) if e not in lined and e not in ev]
    rest_lines = cards.event_lines(con, rest)
    rest_text = "\n".join(rest_lines[e] for e in rest)
    return {"today": now()[:10], "question": question, "cards": card_text or "(no thread card)",
            "narratives": "\n".join(narr) or "(none)", "events": ev_text or "(none beyond the cards)",
            "cited": rest_text or "(none)",
            "_events": lined | set(ev) | set(rest), "_threads": set(tids)}


def check_answer(obj, v: dict) -> list[str]:
    if not isinstance(obj, dict) or not all(isinstance(obj.get(k, ""), str) for k in ("reported", "ai_view")):
        return ['reply with {"reported": "...", "ai_view": "...", "not_held": [...]}']
    p = []
    if not isinstance(obj.get("not_held", []), list) or not all(isinstance(x, str) for x in obj.get("not_held", [])):
        p.append('"not_held" is a list of sentences')
    for part, allow_thread in (("reported", False), ("ai_view", True)):
        text = obj.get(part) or ""
        if re.search(r"\[T\d+\]", text):
            p.append(f"{part}: write thread citations as [T#7], not [T7]")
        if not allow_thread and THREAD_CITATION.search(text):
            p.append("reported: cite events only; a thread is the model's reading, which belongs in ai_view")
        for i, s in enumerate(narrative_sentences(text), 1):
            if not (CITATION.search(s) or (allow_thread and THREAD_CITATION.search(s))):
                p.append(f"{part}: sentence {i} cites no {'event or thread' if allow_thread else 'event'}: {s[:80]!r}")
        bad_e = {int(x) for x in CITATION.findall(text)} - v["_events"]
        bad_t = {int(x) for x in THREAD_CITATION.findall(text)} - v["_threads"]
        if bad_e:
            p.append(f"{part}: events {sorted(bad_e)} were not shown")
        if bad_t:
            p.append(f"{part}: threads {sorted(bad_t)} were not shown")
    if not (obj.get("reported") or obj.get("ai_view") or obj.get("not_held")):
        p.append("say something: an answer, or what is not held")
    return p


# ------------------------------------------------------------------- ask --
def ask(con: sqlite3.Connection, ucon: sqlite3.Connection | None, question: str, cfg: Config = Config(), *,
        calls_con: sqlite3.Connection | None = None, counts=None) -> dict:
    """Answer one question. Returns {question, held, answer, retrieved, citations, id}; stored in user.db."""
    question = " ".join((question or "").split())
    if not question:
        raise ValueError("ask a question")
    c = counts if isinstance(counts, Counts) else Counts()
    got = retrieve(con, question, cfg)
    retrieved = {k: [[i, round(s, 3)] for i, s in got[k]] for k in ("threads", "narratives", "events")}
    called = bool(got["threads"] or got["narratives"] or got["events"])
    if not called:
        out = {"question": question, "held": False, "answer": {"reported": "", "ai_view": "", "not_held": [NOT_HELD]},
               "retrieved": retrieved, "citations": {"events": [], "threads": []}}
    else:
        v = ask_input(con, question, got, cfg)
        if calls_con is None:
            CALLS_DB.parent.mkdir(parents=True, exist_ok=True)
            calls_con = db.world(CALLS_DB)
        a = llm.complete_many(calls_con, None, PROMPT, [v], check_answer, workers=1, meter=c.metered(),
                              **llm_options(cfg, PROMPT))[0]
        if a is None:
            raise RuntimeError("the model gave no valid answer twice; nothing stored")
        text = (a.get("reported") or "") + " " + (a.get("ai_view") or "")
        out = {"question": question, "held": bool(a.get("reported") or a.get("ai_view")),
               "answer": {"reported": a.get("reported") or "", "ai_view": a.get("ai_view") or "",
                          "not_held": a.get("not_held") or []},
               "retrieved": retrieved,
               "citations": {"events": sorted({int(x) for x in CITATION.findall(text)}),
                             "threads": sorted({int(x) for x in THREAD_CITATION.findall(text)})}}
    if ucon is not None:
        p = llm.load_prompt(PROMPT)
        out["id"] = add_question(ucon, out["question"], out["retrieved"], out["answer"], out["citations"],
                                 held=out["held"], model=llm.model_for(p.tier) if called else "",
                                 prompt_version=p.version if called else "")
    return out


def render(out: dict, con: sqlite3.Connection | None = None) -> str:
    a = out["answer"]
    L = [f"Q: {out['question']}"]
    if a["reported"]:
        L += ["", "Reported:", "  " + a["reported"]]
    if a["ai_view"]:
        L += ["", "The world model's reading:", "  " + a["ai_view"]]
    if a["not_held"]:
        L += ["", "Not held:"] + [f"  - {x}" for x in a["not_held"]]
    if con is not None and out["citations"]["events"]:
        L += ["", "Cited events:"] + ["  " + x for x in cards.event_lines(con, out["citations"]["events"]).values()]
    return "\n".join(L)
