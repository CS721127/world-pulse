"""M3-9 the AI's record and its patterns, as the memory arm reads them (plan 8.5 M3-9, 8.7).

The record digest is built by code from the series' scored commitments (`score.py`): calibration by
bucket, where it has been overconfident, hit rate by kind and by topic, and the last five confident
misses closest to the case (same thread, then same topic, then any). Up to three active patterns whose
scope fits the case follow it, each with its counts; one with fewer than five supporting cases is
labelled weak. Both are earlier judgments, never evidence: they go into the separately labelled
"YOUR RECORD AND PATTERNS" section of `forecast` and `deep` inputs in the memory arm only (invariants
18, 19), never onto the thread card itself, which every call sees. Every distinct text given in a run
is stored in `record_digests`, so what the model read is on record.

With nothing resolved and no pattern, the block is empty and inputs are as before.
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict

from . import credibility, llm, score
from .store import InvariantError, Store

MISS = 0.5            # a confident miss: the probability was at least this far from what happened
WEAK = 5              # a pattern with fewer supporting cases is labelled weak
MAX_PATTERNS = 3
MAX_CHARS = 1300      # about 300 tokens
SHADOW_MIN_RESOLVED = 10   # 8.7: no shadow call until the digest holds this many cases or a pattern applies
SHADOW_RATE = {"claim": 1.0, "market": 1.0, "expectation": 0.5, "direction": 0.5}


def _series_key() -> tuple[str, dict]:
    return llm.model_for(llm.load_prompt(credibility.FORECAST).tier), credibility.scored_versions()


def current_series(con: sqlite3.Connection, run_id: int | None = None, *, dry_run: bool = True) -> int | None:
    """The series this run's judgments belong to: opened now when writing, looked up (or None) in a dry run."""
    model, versions = _series_key()
    if not dry_run:
        return Store(con).ensure_series(run_id, model, versions)
    r = con.execute("SELECT id FROM series WHERE ended_at IS NULL AND judge_model = ? AND prompt_versions = ?",
                    (model, json.dumps(versions, sort_keys=True))).fetchone()
    return r[0] if r else None


# ---------------------------------------------------------------- places --
def place(con, kind: str, target_id: int) -> tuple[int | None, int | None]:
    """(thread, topic) of a claim, expectation or prediction."""
    if kind == "expectation":
        r = con.execute("SELECT x.thread_id, t.topic_id FROM expectations x JOIN threads t ON t.id = x.thread_id"
                        " WHERE x.id = ?", (target_id,)).fetchone()
        return (r[0], r[1]) if r else (None, None)
    if kind == "claim":
        r = con.execute("SELECT c.event_id, e.topic_id FROM claims c JOIN events e ON e.id = c.event_id WHERE c.id = ?",
                        (target_id,)).fetchone()
        if not r:
            return None, None
        t = con.execute("SELECT thread_id FROM event_threads WHERE event_id = ? AND invalidated_at IS NULL"
                        " ORDER BY kind = 'formal' DESC, id LIMIT 1", (r[0],)).fetchone()
        return (t[0] if t else None), r[1]
    r = con.execute("SELECT p.topic_id, q.matched FROM predictions p LEFT JOIN market_questions q"
                    " ON q.id = p.market_question_id WHERE p.id = ?", (target_id,)).fetchone()
    if not r:
        return None, None
    if r[0] is not None:
        return None, r[0]
    threads = json.loads(r[1] or "{}").get("threads") or []
    if not threads:
        return None, None
    tp = con.execute("SELECT topic_id FROM threads WHERE id = ?", (threads[0],)).fetchone()
    return threads[0], (tp[0] if tp else None)


# ---------------------------------------------------------------- digest --
def _cases(con, series_id: int) -> list[dict]:
    out = []
    for r in con.execute("SELECT * FROM scored_forecasts WHERE series_id = ? AND arm = 'memory' AND is_commitment = 1"
                         " AND scored = 1 AND outcome IS NOT NULL ORDER BY resolved_at, id", (series_id,)):
        thread, topic = place(con, r["target_kind"], r["target_id"])
        table = {"claim": "claims", "expectation": "expectations", "prediction": "predictions"}[r["target_kind"]]
        st = con.execute(f"SELECT statement FROM {table} WHERE id = ?", (r["target_id"],)).fetchone()[0]
        out.append({"kind": score._kind(con, r["target_kind"], r["target_id"]), "p": r["probability"],
                    "o": r["outcome"], "thread": thread, "topic": topic, "statement": st,
                    "resolved_at": r["resolved_at"], "key": f"{r['target_kind']}:{r['target_id']}"})
    return out


def series_digest(con, series_id: int) -> tuple[list[str], dict, list[dict]]:
    """The part of the digest that is the same for every case: lines, figures, and the cases themselves."""
    cases = _cases(con, series_id)
    if not cases:
        return [], {"resolved": 0}, []
    brier = sum((c["p"] - c["o"]) ** 2 for c in cases) / len(cases)
    cal = score.calibration([{"p": c["p"], "o": c["o"]} for c in cases])
    lines = [f"Your record in this series: {len(cases)} forecasts resolved, Brier {brier:.3f} (0 is perfect;"
             " always saying 0.5 scores 0.25)."]
    lines.append("Calibration (you said -> came true): " + "; ".join(
        f"{c['bucket']}: {c['mean_p']:.2f} -> {c['share_true']:.2f} (n={c['n']})" for c in cal))
    over = [c for c in cal if c["n"] >= 3 and abs(c["mean_p"] - c["share_true"]) >= 0.15]
    if over:
        lines.append("Off by most: " + "; ".join(
            f"when you said {c['mean_p']:.2f} it came true {c['share_true']:.2f} of the time (n={c['n']})"
            for c in over[:2]))
    by_kind = defaultdict(list)
    for c in cases:
        by_kind[c["kind"]].append(c["o"])
    lines.append("Came true by kind: " + "; ".join(f"{k.replace('prediction:', '')} {sum(v)}/{len(v)}"
                                                  for k, v in sorted(by_kind.items())))
    by_topic = defaultdict(list)
    for c in cases:
        if c["topic"] is not None:
            by_topic[c["topic"]].append((c["p"] - c["o"]) ** 2)
    names = {r[0]: r[1] for r in con.execute("SELECT id, name FROM topics")}
    top = sorted(by_topic.items(), key=lambda kv: -len(kv[1]))[:4]
    if top:
        lines.append("Brier by topic: " + "; ".join(f"{names.get(t, t)} {sum(v) / len(v):.3f} (n={len(v)})"
                                                     for t, v in top))
    return lines, {"resolved": len(cases), "brier": round(brier, 4), "calibration": cal}, cases


def misses(cases: list[dict], thread: int | None, topic: int | None, n: int = 5) -> list[dict]:
    bad = [c for c in cases if abs(c["p"] - c["o"]) >= MISS]
    rank = lambda c: (c["thread"] is not None and c["thread"] == thread, c["topic"] is not None and c["topic"] == topic,
                      c["resolved_at"])
    return sorted(bad, key=rank, reverse=True)[:n]


# -------------------------------------------------------------- patterns --
def pattern_counts(con, pattern_id: int) -> dict:
    out = {"supports": 0, "contradicts": 0}
    for r in con.execute("SELECT verdict, COUNT(*) FROM pattern_evidence WHERE pattern_id = ? GROUP BY 1", (pattern_id,)):
        out[r[0]] = r[1]
    return out


def active_patterns(con) -> list[dict]:
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'pattern_versions'").fetchone():
        return []
    out = []
    for r in con.execute("SELECT * FROM pattern_versions WHERE superseded_at IS NULL AND status = 'active'"
                         " ORDER BY pattern_id"):
        out.append({"id": r["pattern_id"], "statement": r["statement"], "scope": json.loads(r["scope"]),
                    **pattern_counts(con, r["pattern_id"])})
    return out


def _context(con, thread: int | None, topic: int | None) -> dict:
    ctx = {"topic": set(), "domain": set(), "entity_kind": set()}
    if thread is not None:
        r = con.execute("SELECT topic_id FROM threads WHERE id = ?", (thread,)).fetchone()
        topic = topic if topic is not None else (r[0] if r else None)
        ctx["entity_kind"] = {x[0] for x in con.execute(
            "SELECT e.kind FROM thread_entities te JOIN entities e ON e.id = te.entity_id WHERE te.thread_id = ?"
            " AND te.removed_at IS NULL AND te.role = 'subject'", (thread,))}
    if topic is not None:
        r = con.execute("SELECT t.name, d.name FROM topics t JOIN domains d ON d.id = t.domain_id WHERE t.id = ?",
                        (topic,)).fetchone()
        if r:
            ctx["topic"], ctx["domain"] = {r[0]}, {r[1]}
    return ctx


def relevant_patterns(con, thread: int | None, topic: int | None, k: int = MAX_PATTERNS) -> list[dict]:
    """Active patterns whose scope fits: every key a pattern names must match (an empty scope fits all)."""
    ctx = _context(con, thread, topic)
    fit = [p for p in active_patterns(con)
           if all(str(v) in ctx.get(key, set()) for key, v in p["scope"].items() if key in ctx)
           and all(key in ctx for key in p["scope"])]
    return sorted(fit, key=lambda p: (-p["supports"], p["contradicts"], p["id"]))[:k]


def pattern_line(p: dict) -> str:
    weak = " (weak: fewer than five supporting cases)" if p["supports"] < WEAK else ""
    return f"[P{p['id']}] {p['statement']} (supported by {p['supports']}, contradicted by {p['contradicts']}){weak}"


# ---------------------------------------------------------------- memory --
class Memory:
    """The memory block for one run: build it per case, store each distinct text once."""

    def __init__(self, con: sqlite3.Connection, run_id: int | None = None, *, dry_run: bool = True):
        self.con, self.run_id, self.dry_run = con, run_id, dry_run
        self.series = current_series(con, run_id, dry_run=dry_run)
        self.lines, self.figures, self.cases = series_digest(con, self.series) if self.series else ([], {}, [])
        self.stored: dict[str, int] = {}
        self.shown: dict[str, list[int]] = {}

    def block(self, thread: int | None = None, topic: int | None = None) -> str:
        if thread is not None and topic is None:
            r = self.con.execute("SELECT topic_id FROM threads WHERE id = ?", (thread,)).fetchone()
            topic = r[0] if r else None
        lines = list(self.lines)
        ms = misses(self.cases, thread, topic)
        if ms:
            lines.append("Your latest confident misses closest to this case:")
            lines += [f"- said {m['p']:.2f}, {'came true' if m['o'] else 'did not happen'}: {m['statement'][:140]}"
                      for m in ms]
        pats = relevant_patterns(self.con, thread, topic)
        text = "\n".join(lines)
        if len(text) > MAX_CHARS:
            text = text[:MAX_CHARS].rsplit("\n", 1)[0]
        if pats:
            text = (text + "\n" if text else "") + "Patterns you have noted (counts are cases on record):\n" + "\n".join(
                pattern_line(p) for p in pats)
        if not text:
            return ""
        self.shown[text] = [p["id"] for p in pats]
        if not self.dry_run and self.series is not None and text not in self.stored:
            self.stored[text] = Store(self.con).add_record_digest(
                self.run_id, self.series, text, {**self.figures, "misses": [m["key"] for m in ms],
                                                 "patterns": [p["id"] for p in pats], "thread": thread, "topic": topic})
        return text

    def patterns(self, text: str) -> list[int]:
        return self.shown.get(text, [])


def record_use(store: Store, run_id: int, reply: dict, forecast_ids: dict[str, int]) -> int | None:
    """Store the pattern use a forecast reply reports, on the forecast of the statement it names."""
    u = reply.get("pattern_use")
    if not u:
        return None
    fid = forecast_ids.get(str(u.get("id")))
    if fid is None:
        return None
    try:
        return store.add_pattern_use(run_id, u["pattern"], fid, u["pattern_said"], u["history_said"], u["chose"])
    except InvariantError:
        return None


# ---------------------------------------------------------------- shadow --
def sampled(kind: str, key: str) -> bool:
    """Plan 8.7 sampling: every claim and market question, half of expectations and directions; stable
    for a given statement, so a retried call makes the same choice."""
    import zlib
    rate = SHADOW_RATE[kind]
    return rate >= 1 or (zlib.crc32(key.encode()) % 1000) < rate * 1000


def shadow_input(mem: "Memory", memory_text: str, statements: list[dict], cards_text: str, kind: str) -> dict | None:
    """The no_memory arm's input for the same statements and cards, or None when no shadow call is due:
    the memory block is empty, or holds fewer than ten settled cases and no pattern, or the call is not
    sampled. Its output is stored and scored and goes nowhere else (invariant 19)."""
    if not memory_text:
        return None
    if mem.figures.get("resolved", 0) < SHADOW_MIN_RESOLVED and not mem.patterns(memory_text):
        return None
    if not sampled(kind, "|".join(sorted(s["statement"] for s in statements))):
        return None
    return credibility.forecast_input(statements, cards_text)


def shadow_probs(reply: dict | None) -> dict[str, tuple[float, str]]:
    return {str(f["id"]): (float(f["probability"]), f["rationale"]) for f in (reply or {}).get("forecasts", [])}
