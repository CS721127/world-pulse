"""The one seam for model calls.

    complete(con, run_id, tier, prompt_name, variables, check) -> dict | None
    complete_many(...)                                         -> list[dict | None]

tier is bulk | judge | synth, mapped to a model id below (override with
WP_MODEL_BULK / WP_MODEL_JUDGE / WP_MODEL_SYNTH). Prompts are files in prompts/
with a version in their front matter, and optionally an `effort` (passed to the
CLI as --effort). Results are cached in llm_calls by (prompt name, prompt version,
model, variant, hash of the rendered input), so a replay or a resumed run costs
nothing. The variant is '' for a prompt run as written with no effort, and names
the effort (and any caller tag) otherwise, so two settings of one prompt never
share cached answers. Nothing outside this module knows which backend runs.

For benchmarks (plan 5.3), complete_many takes a per-call model and effort that
override the prompt's, a `tag` that becomes part of the variant, and no_cache to
make a repeat a real second call (it is still logged). cache_only answers from the
cache and makes no model call at all (misses come back None and are counted).

Cache hits write no llm_calls row. A caller that wants to know what a call cost,
including the answers it got from the cache, passes a Meter: it counts real calls,
failures and cache hits, and carries both the tokens spent now and the tokens the
cached answers cost when they were first made. Pipeline stages store Meter.counts()
in their run_stages counts.

M1 backend: Claude Code in print mode on the user's subscription, with no tools,
no MCP servers, no settings files and a replaced system prompt. Measured on
2026-11-13 (claude 2.1.323): ~940 input tokens of overhead per call against
~33,800 with the default setup.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .db import ROOT, env
from .store import Store

PROMPTS = ROOT / "prompts"
TIERS = {"bulk": "claude-haiku-5-5", "judge": "claude-sonnet-5-5", "synth": "claude-opus-5-5"}
SYSTEM = ("You are one stage of a data pipeline. You receive text and return only a single JSON value in the"
          " shape the instructions ask for: no prose, no markdown fences, no commentary.")
TIMEOUT_S = 600
# Levels accepted by `claude --effort` (checked with claude --help, 2.1.325, 2026-11-16).
EFFORTS = ("low", "medium", "high", "xhigh", "max")


def model_for(tier: str) -> str:
    if tier not in TIERS:
        raise ValueError(f"unknown tier {tier!r}")
    return env(f"WP_MODEL_{tier.upper()}") or TIERS[tier]


def _check_effort(effort: str | None, where: str) -> str | None:
    if effort is not None and effort not in EFFORTS:
        raise ValueError(f"{where}: unknown effort {effort!r} (one of {', '.join(EFFORTS)})")
    return effort


def variant_for(effort: str | None, tag: str | None = None) -> str:
    """The cache-key variant: '' with no effort and no tag, so existing cache rows stay hits."""
    parts = ([f"effort={effort}"] if effort else []) + ([tag] if tag else [])
    return ";".join(parts)


class BackendStopped(RuntimeError):
    """The model backend cannot answer any call: no call is worth retrying until a person acts.
    Answers already received are in the cache, so the same work later repeats none of them."""


class UsageLimit(BackendStopped):
    """The subscription's usage limit was reached; it resets by itself."""


class NotSignedIn(BackendStopped):
    """The CLI's login has expired or is missing; the user must sign in again."""


class BudgetReached(BackendStopped):
    """This invocation's token budget is spent (plan 5.5): no new call starts; the rest carries over."""


# Prompts whose judgments are scored (plan 8.3). A call to one of them must be answered by the
# model requested: an alias or a fallback would silently start a different series.
SCORED_PROMPTS = frozenset({"claims", "compare", "deep", "directions", "expect", "forecast", "market_review",
                            "resolve"})   # expect: M3-5 seeding; directions, market_review: M3-7

# The token budget of this process (plan 5.5): input plus output tokens of real calls made since
# set_budget. None means no limit. wp daily sets it; tools and benchmarks run without one.
_budget = {"limit": None, "used": 0}
_budget_lock = threading.Lock()


def set_budget(tokens: int | None) -> None:
    with _budget_lock:
        _budget["limit"], _budget["used"] = tokens, 0


def budget_left() -> int | None:
    return None if _budget["limit"] is None else _budget["limit"] - _budget["used"]


def served_matches(requested: str, served: str | None) -> bool:
    """Whether the model the CLI reports is the one requested (a dated snapshot of it counts)."""
    if not served:
        return False
    return all(m == requested or m.startswith(requested + "-") for m in served.split(","))


def cli_version() -> str | None:
    try:
        p = subprocess.run([_claude_bin(), "--version"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired, FileNotFoundError):
        return None
    return (p.stdout or p.stderr).strip()[:100] or None


LIMIT_RX = re.compile(r"hit your .{0,20}limit[^\n]{0,80}", re.I)
AUTH_RX = re.compile(r"failed to authenticate[^\n]{0,200}|not logged in[^\n]{0,120}|claude auth login[^\n]{0,80}", re.I)


# ----------------------------------------------------------------- prompts --
@dataclass
class Prompt:
    name: str
    version: str
    tier: str
    body: str
    effort: str | None = None

    def render(self, variables: dict) -> str:
        def sub(m):
            key = m.group(1)
            if key not in variables:
                raise KeyError(f"prompt {self.name} needs variable {key!r}")
            v = variables[key]
            return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, indent=None)
        return re.sub(r"\{\{(\w+)\}\}", sub, self.body)


def load_prompt(name: str) -> Prompt:
    text = (PROMPTS / f"{name}.md").read_text()
    m = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
    if not m:
        raise ValueError(f"prompts/{name}.md has no front matter")
    meta = dict(line.split(":", 1) for line in m.group(1).splitlines() if ":" in line)
    meta = {k.strip(): v.strip() for k, v in meta.items()}
    return Prompt(name=name, version=meta["version"], tier=meta.get("tier", "bulk"), body=m.group(2).strip() + "\n",
                  effort=_check_effort(meta.get("effort") or None, f"prompts/{name}.md"))


# ----------------------------------------------------------------- backend --
@dataclass
class Reply:
    text: str | None
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None
    duration_ms: int
    error: str | None


def _claude_bin() -> str:
    found = env("WP_CLAUDE_BIN") or shutil.which("claude")
    if found:
        return found
    fallback = Path.home() / ".local/bin/claude"
    if fallback.exists():
        return str(fallback)
    raise FileNotFoundError("claude CLI not found; set WP_CLAUDE_BIN")


def _neutral_cwd() -> Path:
    # Outside the project so no CLAUDE.md or project settings are discovered.
    d = Path.home() / "Library" / "Caches" / "worldpulse" / "llm"
    d.mkdir(parents=True, exist_ok=True)
    return d


def claude_code(model: str, prompt: str, effort: str | None = None) -> Reply:
    cmd = [_claude_bin(), "-p", "--model", model, "--output-format", "json", "--no-session-persistence",
           "--tools", "", "--strict-mcp-config", "--disable-slash-commands", "--setting-sources", "",
           "--system-prompt", SYSTEM]
    if effort:
        cmd += ["--effort", effort]
    t0 = time.monotonic()
    try:
        p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=TIMEOUT_S, cwd=_neutral_cwd())
    except subprocess.TimeoutExpired:
        return Reply(None, None, None, None, None, int((time.monotonic() - t0) * 1000), f"timeout after {TIMEOUT_S}s")
    ms = int((time.monotonic() - t0) * 1000)
    try:
        d = json.loads(p.stdout)
    except json.JSONDecodeError:
        err = (p.stderr or p.stdout or "").strip()[-400:]
        return Reply(None, None, None, None, None, ms, f"exit {p.returncode}: {err}")
    u = d.get("usage") or {}
    tokens_in = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    used = list((d.get("modelUsage") or {}).keys())
    err = None
    if d.get("is_error") or p.returncode != 0:
        err = f"exit {p.returncode}: {str(d.get('result') or d.get('subtype'))[:400]}"
    return Reply(d.get("result"), ",".join(used) or None, tokens_in or None, u.get("output_tokens"),
                 d.get("total_cost_usd"), ms, err)


# Called as BACKEND(model, prompt), plus effort=... only when an effort is set, so a
# two-argument fake backend in a test keeps working.
BACKEND: Callable[..., Reply] = claude_code


# -------------------------------------------------------------- parsing ----
def parse_json(text: str | None):
    if text is None:
        raise ValueError("empty reply")
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    # Prose around the JSON, or several JSON values: a model that notices a mistake writes
    # "Corrected:" and a second object, so the last complete top-level value is the answer.
    dec, found, i = json.JSONDecoder(), [], 0
    while True:
        starts = [j for j in (t.find("{", i), t.find("[", i)) if j >= 0]
        if not starts:
            break
        j = min(starts)
        try:
            value, end = dec.raw_decode(t, j)
        except json.JSONDecodeError:
            i = j + 1
            continue
        found.append(value)
        i = end
    if not found:
        raise json.JSONDecodeError("no JSON value in the reply", t, 0)
    return found[-1]


def input_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class Meter:
    """What a set of complete_many calls used. `calls` and the plain token fields are
    real model calls made now (retries included, each one an llm_calls row); the
    `cached_` fields are what the answers taken from the cache cost when first made."""
    calls: int = 0
    failed: int = 0            # real calls logged with ok = 0
    cache_hits: int = 0
    unanswered: int = 0        # batch entries returned as None (failed twice, or refused)
    refused: int = 0           # cache misses not called because of cache_only
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    model_ms: int = 0
    cached_input_tokens: int = 0
    cached_output_tokens: int = 0
    cached_cost_usd: float = 0.0
    cached_model_ms: int = 0

    def add(self, other: "Meter") -> "Meter":
        for k in vars(self):
            setattr(self, k, getattr(self, k) + getattr(other, k))
        return self

    def counts(self) -> dict:
        """Flat `llm_*` keys for a stage's run_stages counts."""
        out = {f"llm_{k}": (round(v, 6) if isinstance(v, float) else v) for k, v in vars(self).items()}
        if not self.refused:
            del out["llm_refused"]
        return out


def _cached(con: sqlite3.Connection, p: Prompt, model: str, h: str, variant: str = "") -> sqlite3.Row | None:
    return con.execute(
        "SELECT output, input_tokens, output_tokens, cost_usd, duration_ms FROM llm_calls WHERE prompt_name = ?"
        " AND prompt_version = ? AND model = ? AND variant = ? AND input_hash = ? AND ok = 1 ORDER BY id DESC LIMIT 1",
        (p.name, p.version, model, variant, h)).fetchone()


def complete_many(con: sqlite3.Connection, run_id: int | None, prompt_name: str, batch: list[dict],
                  check: Callable[[object, dict], list[str]], *, tier: str | None = None,
                  workers: int = 4, on_done: Callable[[int, int], None] | None = None,
                  model: str | None = None, effort: str | None = None, tag: str | None = None,
                  no_cache: bool = False, cache_only: bool = False, meter: Meter | None = None) -> list:
    """Run one prompt over many variable sets. Returns parsed outputs in order;
    None where the call failed twice (the caller leaves those items pending).
    Model calls run in threads; every database write happens on this thread.

    model and effort override, for this call only, the tier's model and the prompt's
    effort; tag is an extra label for the variant (e.g. a benchmark configuration).
    no_cache skips the cache lookup, so every item is a real call; it is still logged
    and later cached lookups can hit it. cache_only makes no model call: a miss is
    returned as None. meter, if given, is added to (see Meter)."""
    store = Store(con)
    m = meter if meter is not None else Meter()
    p = load_prompt(prompt_name)
    tier = tier or p.tier
    model = model or model_for(tier)
    effort = _check_effort(effort, "complete_many") or p.effort
    variant = variant_for(effort, tag)
    rendered = [p.render(v) for v in batch]
    hashes = [input_hash(r) for r in rendered]
    out: list = [None] * len(batch)
    todo = []
    for i, h in enumerate(hashes):
        row = None if no_cache else _cached(con, p, model, h, variant)
        hit = json.loads(row["output"]) if row is not None else None
        if hit is not None and not check(hit, batch[i]):
            out[i] = hit
            m.cache_hits += 1
            m.cached_input_tokens += row["input_tokens"] or 0
            m.cached_output_tokens += row["output_tokens"] or 0
            m.cached_cost_usd += row["cost_usd"] or 0.0
            m.cached_model_ms += row["duration_ms"] or 0
        else:
            todo.append(i)
    if cache_only:
        m.refused += len(todo)
        m.unanswered += len(todo)
        return out
    backend_kw = {"effort": effort} if effort else {}

    limit: list[str] = []          # the limit message, once seen: no further call is made

    def attempt(i: int, extra: str = "") -> tuple[int, Reply | None, object, list[str]]:
        if limit:
            return i, None, None, ["not asked: usage limit"]
        with _budget_lock:      # calls run in threads: count before the next one starts
            left = budget_left()
            if left is not None and left <= 0:
                limit.append(f"token budget of {_budget['limit']} reached")
                return i, None, None, ["not asked: token budget"]
        reply = BACKEND(model, rendered[i] + extra, **backend_kw)
        with _budget_lock:
            _budget["used"] += (reply.input_tokens or 0) + (reply.output_tokens or 0)
        if reply.error:
            hit = LIMIT_RX.search(reply.error)
            if hit:
                limit.append(hit.group(0))
            elif AUTH_RX.search(reply.error):
                limit.append("not signed in: " + AUTH_RX.search(reply.error).group(0))
            return i, reply, None, [reply.error]
        if p.name in SCORED_PROMPTS and not served_matches(model, reply.model):
            return i, reply, None, [f"answered by {reply.model or 'an unreported model'}, not the pinned {model}"]
        try:
            obj = parse_json(reply.text)
        except (ValueError, json.JSONDecodeError) as e:
            return i, reply, None, [f"reply is not valid JSON: {e}"]
        return i, reply, obj, check(obj, batch[i])

    def record(i, reply: Reply | None, obj, problems):
        if reply is None:
            return
        store.log_llm_call(
            run_id=run_id, tier=tier, model=model, prompt_name=p.name, prompt_version=p.version, variant=variant,
            input_hash=hashes[i], output=json.dumps(obj, ensure_ascii=False) if obj is not None else reply.text,
            ok=not problems, input_tokens=reply.input_tokens, output_tokens=reply.output_tokens,
            cost_usd=reply.cost_usd, duration_ms=reply.duration_ms,
            error="; ".join(problems)[:1000] if problems else None, served_model=reply.model)
        m.calls += 1
        m.failed += bool(problems)
        m.input_tokens += reply.input_tokens or 0
        m.output_tokens += reply.output_tokens or 0
        m.cost_usd += reply.cost_usd or 0.0
        m.model_ms += reply.duration_ms or 0

    done = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        retry = []
        for i, reply, obj, problems in pool.map(attempt, todo):
            record(i, reply, obj, problems)
            if problems:
                retry.append((i, problems))
            else:
                out[i] = obj
                done += 1
                if on_done:
                    on_done(done, len(todo))
        note = lambda probs: ("\n\nYour previous reply was rejected: " + "; ".join(probs)[:1500]  # noqa: E731
                              + "\nReturn the corrected JSON only.")
        for i, reply, obj, problems in pool.map(lambda r: attempt(r[0], note(r[1])), retry):
            record(i, reply, obj, problems)
            if not problems:
                out[i] = obj
                done += 1
                if on_done:
                    on_done(done, len(todo))
    m.unanswered += sum(1 for x in out if x is None)
    if limit:
        kind = (NotSignedIn if limit[0].startswith("not signed in")
                else BudgetReached if limit[0].startswith("token budget") else UsageLimit)
        raise kind(limit[0])
    return out


def complete(con, run_id, prompt_name, variables, check, *, tier=None, model=None, effort=None, tag=None,
             no_cache=False, cache_only=False, meter=None):
    return complete_many(con, run_id, prompt_name, [variables], check, tier=tier, workers=1, model=model,
                         effort=effort, tag=tag, no_cache=no_cache, cache_only=cache_only, meter=meter)[0]


def usage(con: sqlite3.Connection, run_id: int | None = None) -> dict:
    where, args = ("WHERE run_id = ?", (run_id,)) if run_id is not None else ("", ())
    r = con.execute(
        f"SELECT COUNT(*) calls, SUM(ok) ok, SUM(COALESCE(input_tokens,0)) tin, SUM(COALESCE(output_tokens,0)) tout,"
        f" SUM(COALESCE(cost_usd,0)) cost, SUM(COALESCE(duration_ms,0)) ms FROM llm_calls {where}", args).fetchone()
    return {"calls": r["calls"], "ok": r["ok"] or 0, "input_tokens": r["tin"] or 0, "output_tokens": r["tout"] or 0,
            "cost_usd_list_price": round(r["cost"] or 0, 4), "model_seconds": round((r["ms"] or 0) / 1000, 1)}

