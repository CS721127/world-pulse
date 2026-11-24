"""Verification of model-written points: a separate model compares each new point with what its
cited sources published, before the point is written.

It checks faithfulness, not truth. A leak told as a leak is faithful; a leak told as fact is
`overstated`. Only points the writer has just written are checked (a handful a day), never the
day's news. The verifier sees the point and its sources and nothing the writer saw or thought,
and must be a different model from the writer.

    items      the cited events' status and dated source lines, as facts
    verify     one call per `chunk` items -> supported | overstated | unsupported
    basis      code: whether a point rests on verified events, unverified ones, or both
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field

from . import cards, llm
from .pipeline import llm_options

PROMPT = "verify"
VERDICTS = ("supported", "overstated", "unsupported")
CITE = re.compile(r"\s*\[#(\d+)\]")
HEDGE = re.compile(r"\b(reported(ly)?|reports?|reporting|according to|sources?|unconfirmed|alleged(ly)?|allegations?|"
                   r"rumou?r(s|ed)?|claims?|claimed|leaks?|leaked|says?|said|is said to|in talks|told|tells|"
                   r"wr(ites?|ote)|warn(s|ed)|estimates?|accus(es|ed)|hint(s|ed)|suggest(s|ed))\b", re.I)


@dataclass(frozen=True)
class Config:
    chunk: int = 8                 # points per call
    headlines: int = 10            # dated source lines per cited event
    summary_chars: int = 600       # everything stored: the writer sees as much, and a cut line hides support
    content_chars: int = 5000      # of the stored article text, where a feed carries it
    workers: int = 3
    llm: dict = field(default_factory=dict)


def model(cfg: Config = Config()) -> str:
    o = cfg.llm.get(PROMPT) or {}
    return o.get("model") or llm.model_for(llm.load_prompt(PROMPT).tier)


def cited(text: str) -> list[int]:
    return list(dict.fromkeys(int(x) for x in CITE.findall(text)))


basis = cards.basis


def needs_hedge(con: sqlite3.Connection, text: str) -> bool:
    """A point resting only on unverified events that tells them as plain fact."""
    return basis(con, text) == "unverified" and not HEDGE.search(CITE.sub("", text))


WORD = re.compile(r"[A-Za-z][A-Za-z'’-]{2,}|\$?\d[\d,.]*%?")


def relevant(con: sqlite3.Connection, text: str, event_id: int, n: int) -> set[int]:
    """The event's raw items whose text shares most with the point, figures counting double; first-party
    sources always. An event can have twenty sources, and a cut by date can drop the one that says it."""
    rows = con.execute("SELECT ri.id, ri.title, ri.summary, ri.content, s.tier FROM event_sources es JOIN raw_items ri"
                       " ON ri.id = es.raw_item_id JOIN sources s ON s.id = ri.source_id WHERE es.event_id = ?",
                       (event_id,)).fetchall()
    want = {w.lower().rstrip(".,") for w in WORD.findall(CITE.sub("", text))}

    def score(r) -> float:
        have = {w.lower().rstrip(".,") for w in WORD.findall(" ".join(filter(None, (r["title"], r["summary"], r["content"]))))}
        return sum(2 if any(ch.isdigit() for ch in w) else 1 for w in want & have) + \
            (1000 if r["tier"] in ("official", "filing") else 0)
    return {r["id"] for r in sorted(rows, key=lambda r: (-score(r), r["id"]))[:n]}


def source_block(con: sqlite3.Connection, text: str, cfg: Config = Config()) -> str:
    ids = cited(text)
    only = {e: relevant(con, text, e, cfg.headlines) for e in ids}
    heads = cards.headlines(con, ids, limit=cfg.headlines, summary_chars=cfg.summary_chars, site=True,
                            content_chars=cfg.content_chars, only=only)
    st = {r[0]: r[1] for r in con.execute(
        f"SELECT id, status FROM events WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
    out = []
    for e in ids:
        out.append(f"  [#{e}] {'VERIFIED' if st.get(e) == 'verified' else 'UNVERIFIED'}")
        out += [f"    {h}" for h in heads[e]] or ["    (no source text)"]
    return "\n".join(out)


def check_reply(obj, v: dict) -> list[str]:
    if not isinstance(obj, dict) or not isinstance(obj.get("checks"), list):
        return ['the reply must be {"checks": [...]}']
    p, seen = [], []
    for i, c in enumerate(obj["checks"]):
        if not isinstance(c, dict) or c.get("item") not in range(1, v["_n"] + 1):
            p.append(f"checks[{i}]: item must be 1 to {v['_n']}")
            continue
        seen.append(c["item"])
        if c.get("verdict") not in VERDICTS:
            p.append(f"item {c['item']}: verdict must be one of {VERDICTS}")
        elif c["verdict"] != "supported" and not str(c.get("problem") or "").strip():
            p.append(f"item {c['item']}: a fault needs a problem")
    if sorted(seen) != list(range(1, v["_n"] + 1)):
        p.append("every item must appear exactly once")
    return p


def verify(con: sqlite3.Connection, run_id: int | None, items: list[tuple[str, str]], cfg: Config = Config(), *,
           writer: str | None = None, meter=None) -> list[dict | None]:
    """items: (point text, source block). One {"verdict", "problem"} per item, None where the
    verifier gave no valid reply (the caller must not write that point)."""
    if writer is not None and writer == model(cfg):
        raise ValueError(f"the verifier must not be the model that wrote the points ({writer})")
    if not items:
        return []
    batch = []
    for i in range(0, len(items), cfg.chunk):
        part = items[i:i + cfg.chunk]
        batch.append({"items": "\n\n".join(f"ITEM {k}\n  sentence: {CITE.sub('', t)}\n{src}"
                                           for k, (t, src) in enumerate(part, 1)), "_n": len(part)})
    res = llm.complete_many(con, run_id, PROMPT, batch, check_reply, workers=cfg.workers, meter=meter,
                            **llm_options(cfg, PROMPT))
    out: list[dict | None] = []
    for b, r in zip(batch, res):
        if r is None:
            out += [None] * b["_n"]
        else:
            by = {c["item"]: c for c in r["checks"]}
            out += [{"verdict": by[k]["verdict"], "problem": str(by[k].get("problem") or "").strip()}
                    for k in range(1, b["_n"] + 1)]
    return out


# ------------------------------------------------------------------ sweep --
def sweep(world: sqlite3.Connection, ledger: sqlite3.Connection, cfg: Config = Config(), *, meter=None) -> list[dict]:
    """Check every point of every live thread's current state. Reports only: `world` is read,
    model calls are logged in `ledger`, nothing is changed. One record per point."""
    import json
    rows = world.execute("SELECT v.thread_id, th.title, v.run_id, r.prompt_version, v.state_points FROM thread_versions v"
                         " JOIN threads th ON th.id = v.thread_id JOIN runs r ON r.id = v.run_id WHERE v.superseded_at"
                         " IS NULL AND th.status = 'active' AND th.merged_into IS NULL ORDER BY v.thread_id").fetchall()
    recs = []
    for r in rows:
        first = {}                             # the run that first wrote each point
        for v in world.execute("SELECT run_id, state_points FROM thread_versions WHERE thread_id = ? ORDER BY id",
                               (r["thread_id"],)):
            for p in json.loads(v["state_points"]):
                first.setdefault(p, v["run_id"])
        for i, p in enumerate(json.loads(r["state_points"]), 1):
            recs.append({"thread": r["thread_id"], "title": r["title"], "point": i, "text": p, "written_by_run": first[p],
                         "basis": basis(world, p), "sources": source_block(world, p, cfg)})
    res = verify(ledger, None, [(x["text"], x["sources"]) for x in recs], cfg, meter=meter)
    return [{**x, "verdict": (o or {}).get("verdict", "none"), "problem": (o or {}).get("problem", "no valid reply")}
            for x, o in zip(recs, res)]
