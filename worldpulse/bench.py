"""wp bench: one model stage under several configurations, on the frozen labelled set (plan 5.3).

    load_configs(path, stage=None) -> {"stage", "configs", "options"}   a configs file (ops/bench/*.json)
    run(stage, configs, *, repeat=1, **options) -> dict                 also saved as data/bench/<stage>-<stamp>.json
    render(result) -> str                                               the text report

A configuration is a model (id or tier name), an effort, a batch size and a label. `context`
(what the cards contain, E4) and `cascade` (an escalation rule, E5) are reserved: a stage
adapter that does not implement them refuses a configuration that sets them.

Where things live, and the cache:
- `world.db` is opened read-only (sqlite URI mode=ro); `user.db` is never opened.
- Everything is written under `data/bench/`: per benchmark a directory `<stage>-<stamp>/` with
  a base replay (`base.db`) and one copy per configuration and repeat (deleted after scoring
  unless keep_dbs), the result JSON next to it, and `calls.db`, the benchmark ledger.
- The base replay is `evaluate.build_replay`: the M0 window's items, topics, seed entities and
  vectors, with its model cache seeded from world.db, data/eval/replay.db (both read-only) and
  the ledger. So an answer already paid for anywhere is a cache hit here too.
- Every model call a benchmark makes is copied into the ledger, under a ledger run named after
  the stage and configuration, never into world.db. `wp cost --db data/bench/calls.db` reports
  what benchmarks spent; world.db's cost record keeps only the pipeline's own calls. Later
  benchmarks read the ledger as cache, so a configuration is paid for once.

Cost of a configuration = the calls it made now plus what its cached answers cost when they
were first made (llm.Meter's `cached_` fields). Without the second part a configuration that
happens to be cached would look free. What this benchmark actually spent is reported apart.

The decision rule (plan 5.3) is applied by `decide`:
1. noise floor: the baseline is run `repeat` times. The first run is as configured (cached
   answers are real earlier calls of the same input); the other repeat-1 runs have the cache
   off. The floor is the range of the gating metric over those runs, at least
   noise_floor_min. With repeat=1 the adapter's assumed floor is used and labelled so;
2. a configuration whose gating metric is within the floor of the best ties with it;
3. among configurations that pass the guards, meet the bar and tie with the best, the cheapest
   is chosen (if none meets the bar, the cheapest of the ties, marked as below the bar);
4. a configuration dearer than the baseline is chosen only if its gain over the baseline is
   larger than the floor and the baseline is below the bar or the gain is at least two points.

estimate=True makes no model call at all: every configuration runs cache-only and the report
gives how many calls each would need and an approximate token cost.

A later stage (assign, state, compare, credibility) plugs in by subclassing StageAdapter:
name its prompts, its gating metric, bar and guards, and write setup (the upstream stages,
run once in the base replay), run (the stage itself) and score (metrics per part, using the
evaluate.py scorer for that stage), then add it to ADAPTERS.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import db, evaluate, evaluate_assign, llm, pipeline, structure
from .store import Store

log = logging.getLogger("worldpulse.bench")

BENCH_DIR = db.DATA / "bench"
PARTS = ("all", "tune", "holdout")
MIN_GAIN = 0.02            # rule 4: "at least two points on the gating metric"
DEFAULT_FLOOR_MIN = 0.01   # a measured floor of 0 from two runs is luck, not precision


class BenchError(Exception):
    pass


# ------------------------------------------------------------ configurations --
@dataclass
class BenchConfig:
    label: str
    model: str | None = None        # model id, or a tier name (bulk | judge | synth); None = each prompt's tier
    effort: str | None = None       # None = the prompt's own effort (none today: the CLI default)
    batch: int | None = None        # the stage's batch size (triage: items per call; merge: entries per group)
    tag: str | None = None          # extra cache-variant label; only for settings the input does not show
    prompts: dict = field(default_factory=dict)    # per prompt {model, effort, tag}, over the fields above
    pipeline: dict = field(default_factory=dict)   # other pipeline.Config fields, e.g. {"cons_batch": 10}
    context: dict | None = None     # reserved (E4): what the cards contain
    cascade: dict | None = None     # reserved (E5): which cases escalate to which model
    baseline: bool = False
    note: str = ""

    @classmethod
    def from_dict(cls, d: dict) -> "BenchConfig":
        names = {f.name for f in dataclasses.fields(cls)}
        unknown = set(d) - names
        if unknown:
            raise BenchError(f"configuration {d.get('label')!r}: unknown key(s) {sorted(unknown)}")
        if not d.get("label"):
            raise BenchError("every configuration needs a label")
        return cls(**d)

    def to_dict(self) -> dict:
        return {k: v for k, v in dataclasses.asdict(self).items() if v not in (None, {}, "", False)}


def resolve_model(m: str | None) -> str | None:
    return llm.model_for(m) if m in llm.TIERS else m


def load_configs(path: Path | str, stage: str | None = None) -> dict:
    """Read a configs file. Format:
        {"stage": "triage", "description": "...",
         "options": {"gating": ..., "bar": ..., "guards": {...}, "noise_floor_min": ..., "decide_on": "all",
                     "gold": "curation/gold_v1.json", "limit_items": null},
         "configs": [{"label": "current", "baseline": true}, {"label": "sonnet", "model": "judge"}, ...]}
    Returns {"stage", "configs" (BenchConfig list), "options" (keyword arguments for run), "description"}."""
    doc = json.loads(Path(path).read_text())
    st = doc.get("stage") or stage
    if stage and doc.get("stage") and doc["stage"] != stage:
        raise BenchError(f"{path} is for stage {doc['stage']!r}, not {stage!r}")
    if st not in ADAPTERS:
        raise BenchError(f"unknown stage {st!r} (one of {', '.join(ADAPTERS)})")
    allowed = {"gating", "bar", "guards", "noise_floor_min", "decide_on", "gold", "limit_items"}
    opts = doc.get("options") or {}
    if set(opts) - allowed:
        raise BenchError(f"{path}: unknown option(s) {sorted(set(opts) - allowed)}")
    if "gold" in opts and opts["gold"]:
        g = Path(opts["gold"])
        opts["gold"] = g if g.is_absolute() else db.ROOT / g
    return {"stage": st, "description": doc.get("description", ""), "options": opts,
            "configs": [BenchConfig.from_dict(c) for c in doc.get("configs") or []]}


# ------------------------------------------------------------------- adapters --
@dataclass
class Context:
    world: sqlite3.Connection        # read-only
    gold: dict
    back: dict[int, int]             # scratch raw item id -> world raw item id


def _stage(con, run_id: int, name: str, fn: Callable[[pipeline.Counts], object]) -> tuple[object, dict]:
    """Run one pipeline stage the way run_stages does, recording run_stages counts."""
    store = Store(con)
    c = pipeline.Counts()
    store.stage_start(run_id, name)
    out = fn(c)
    store.stage_end(run_id, name, c.out())
    return out, c.out()


def _flatten(x: dict) -> dict:
    return {"items": x["items"], "gold_events": x["gold_events"], "pred_events": x["pred_events"],
            "triage_precision": x["triage"][0], "triage_recall": x["triage"][1],
            "triage_cov_precision": x["triage_with_coverage"][0], "triage_cov_recall": x["triage_with_coverage"][1],
            "merge_precision": x["merge_all"][0], "merge_recall": x["merge_all"][1],
            "merge_both_precision": x["merge_both"][0], "merge_both_recall": x["merge_both"][1],
            "bcubed_precision": x["bcubed"][0], "bcubed_recall": x["bcubed"][1],
            "attached": x["gold_items_attached"]}


class StageAdapter:
    """How to run one stage under a configuration and how to score it."""
    name: str = ""
    prompts: tuple[str, ...] = ()        # prompts this stage calls; model, effort, no_cache apply to these
    batch_field: str | None = None       # pipeline.Config field a configuration's `batch` sets
    gating: str = ""                     # metric the decision is made on
    bar: float = 0.0                     # the milestone's bar on the gating metric
    guards: dict[str, float] = {}        # metric -> minimum; a configuration below one is not eligible
    metrics: tuple[str, ...] = ()        # metric keys reported per part
    assumed_floor: float = 0.03          # used when no noise floor was measured
    supports: frozenset = frozenset()    # of {"context", "cascade"}

    def validate(self, cfg: BenchConfig) -> None:
        for key in ("context", "cascade"):
            if getattr(cfg, key) and key not in self.supports:
                raise BenchError(f"{cfg.label}: stage {self.name} does not support {key!r} yet")
        if cfg.batch is not None and (self.batch_field is None or not isinstance(cfg.batch, int) or cfg.batch < 1):
            raise BenchError(f"{cfg.label}: batch must be a positive integer"
                             + ("" if self.batch_field else f" (stage {self.name} has no batch size)"))
        unknown = set(cfg.prompts) - set(self.prompts)
        if unknown:
            raise BenchError(f"{cfg.label}: stage {self.name} does not call prompt(s) {sorted(unknown)}")
        for name, o in [("", {"effort": cfg.effort})] + list(cfg.prompts.items()):
            if set(o) - {"model", "effort", "tag"}:
                raise BenchError(f"{cfg.label}: prompts[{name!r}] may set only model, effort, tag")
            llm._check_effort(o.get("effort"), f"{cfg.label}")
        fields = {f.name for f in dataclasses.fields(pipeline.Config)} - {"llm", "eval_mode", "cap", "now", "floor"}
        if set(cfg.pipeline) - fields:
            raise BenchError(f"{cfg.label}: unknown or fixed pipeline setting(s) {sorted(set(cfg.pipeline) - fields)}")

    def llm_settings(self, cfg: BenchConfig) -> dict[str, dict]:
        """Per prompt: the overrides (Config.llm) a configuration sets."""
        out = {}
        for p in self.prompts:
            o = {"model": resolve_model(cfg.model), "effort": cfg.effort, "tag": cfg.tag}
            o.update({k: (resolve_model(v) if k == "model" else v) for k, v in (cfg.prompts.get(p) or {}).items()})
            out[p] = {k: v for k, v in o.items() if v}
        return out

    def resolved(self, cfg: BenchConfig) -> dict[str, dict]:
        """Per prompt: the model, effort and cache variant the calls will carry."""
        out = {}
        for p, o in self.llm_settings(cfg).items():
            pr = llm.load_prompt(p)
            effort = o.get("effort") or pr.effort
            out[p] = {"version": pr.version, "model": o.get("model") or llm.model_for(pr.tier), "effort": effort,
                      "variant": llm.variant_for(effort, o.get("tag"))}
        return out

    def pipeline_config(self, cfg: BenchConfig, *, no_cache: bool = False, cache_only: bool = False) -> pipeline.Config:
        pc = pipeline.Config(eval_mode=True, cap=None)
        for k, v in cfg.pipeline.items():
            setattr(pc, k, v)
        if cfg.batch is not None:
            setattr(pc, self.batch_field, cfg.batch)
        pc.llm = {p: {**o, **({"no_cache": True} if no_cache else {}), **({"cache_only": True} if cache_only else {})}
                  for p, o in self.llm_settings(cfg).items()}
        pc.llm = {p: o for p, o in pc.llm.items() if o}
        return pc

    def base(self, world: sqlite3.Connection, gold: dict, path: Path,
             extra_cache: list[sqlite3.Connection]) -> tuple[sqlite3.Connection, dict[int, int]]:
        """The base replay every configuration copies: (connection, scratch raw item id -> world id).
        Default: evaluate.build_replay, the M0 window's items with nothing derived from them."""
        return evaluate.build_replay(world, gold, path, extra_cache=extra_cache)

    # The three methods a stage writes.
    def setup(self, ctx: Context, con, run_id: int, *, cache_only: bool) -> llm.Meter:
        """Upstream stages, run once in the base replay with today's configuration. Returns their model use."""
        return llm.Meter()

    def run(self, ctx: Context, con, run_id: int, pc: pipeline.Config) -> dict:
        """Run the stage. Returns {stage name: counts} (with the llm_* keys of llm.Meter)."""
        raise NotImplementedError

    def score(self, ctx: Context, con) -> dict:
        """{part: {metric: value}} for part in PARTS."""
        raise NotImplementedError


class TriageAdapter(StageAdapter):
    name = "triage"
    prompts = ("triage",)
    batch_field = "triage_chunk"
    gating = "triage_recall"
    bar = 0.90                                  # M1 exit: triage recall >= 0.90
    guards = {"triage_precision": 0.75}         # starting value set by this tool, not by the plan
    metrics = ("triage_recall", "triage_precision", "triage_cov_recall", "triage_cov_precision", "items")
    assumed_floor = 0.03                        # measured on tune days in M1 (M0-M1 plan, section 5)

    def setup(self, ctx, con, run_id, *, cache_only):
        # prepare once here so every copy finds the vectors and entity matches already made
        _stage(con, run_id, "prepare", lambda c: pipeline.prepare(con, run_id, pipeline.Config(eval_mode=True, cap=None), c))
        return llm.Meter()

    def run(self, ctx, con, run_id, pc):
        prep, pcounts = _stage(con, run_id, "prepare", lambda c: pipeline.prepare(con, run_id, pc, c))
        _, tcounts = _stage(con, run_id, "triage", lambda c: pipeline.triage(con, run_id, prep, pc, c))
        return {"prepare": pcounts, "triage": tcounts}

    def score(self, ctx, con):
        parts = evaluate.split_scores(con, ctx.back, ctx.gold, ctx.world, include_all=True)
        s = evaluate.score(con, ctx.back, ctx.gold, ctx.world)
        out = {p: {k: _flatten(parts[p])[k] for k in self.metrics} for p in PARTS}
        out["all"].update(topic_accuracy=s["topic_accuracy"], not_triaged=s["not_triaged"])
        return out


class MergeAdapter(StageAdapter):
    name = "merge"
    prompts = ("merge", "consolidate")
    batch_field = "max_group"
    gating = "merge_recall"
    bar = 0.85                                  # M1 exit: merge recall >= 0.85 ...
    guards = {"merge_precision": 0.95}          # ... with precision >= 0.95
    metrics = ("merge_recall", "merge_precision", "merge_both_recall", "merge_both_precision", "bcubed_recall",
               "bcubed_precision", "attached", "gold_events", "pred_events")
    assumed_floor = 0.03                        # not measured for merge yet; run with --repeat 2

    def setup(self, ctx, con, run_id, *, cache_only):
        # Triage is held fixed: today's configuration, from the cache, once, for every merge configuration.
        pc = pipeline.Config(eval_mode=True, cap=None, llm={"triage": {"cache_only": True}} if cache_only else {})
        prep, _ = _stage(con, run_id, "prepare", lambda c: pipeline.prepare(con, run_id, pc, c))
        _, counts = _stage(con, run_id, "triage", lambda c: pipeline.triage(con, run_id, prep, pc, c))
        return _meter_of({"triage": counts})

    def run(self, ctx, con, run_id, pc):
        groups, mcounts = _stage(con, run_id, "merge", lambda c: pipeline.merge(con, run_id, pc, c))
        _, acounts = _stage(con, run_id, "apply", lambda c: pipeline.apply(con, run_id, groups, pc, c))
        return {"merge": mcounts, "apply": acounts}

    def score(self, ctx, con):
        parts = evaluate.split_scores(con, ctx.back, ctx.gold, ctx.world, include_all=True)
        s = evaluate.score(con, ctx.back, ctx.gold, ctx.world)
        out = {p: {k: _flatten(parts[p])[k] for k in self.metrics} for p in PARTS}
        out["all"].update(topic_accuracy=s["topic_accuracy"], status_accuracy=s["status_accuracy"])
        return out


class AssignAdapter(StageAdapter):
    """M2-4 assign on the date split of evaluate_assign: threads as of the cutoff, later events
    offered, cards with the scope note and no state points. The base replay is that module's
    scratch copy of world.db (not the M0 raw-item replay); scored against the adjudicated
    membership when curation/gold_thread_corrections_v1.json exists, else the drafted links."""
    name = "assign"
    prompts = ("assign",)
    gating = "focus_recall"
    bar = 0.60                                  # M2 exit: recall >= 0.60 in the focus domains ...
    guards = {"focus_precision": 0.90}          # ... with formal-link precision >= 0.90
    metrics = ("focus_recall", "focus_precision", "recall", "precision", "focus_links", "focus_gold")
    assumed_floor = 0.05                        # about 47 scored events: one event moves recall by 0.02

    def validate(self, cfg):
        super().validate(cfg)
        if cfg.pipeline:
            raise BenchError(f"{cfg.label}: stage assign takes no pipeline settings")

    def base(self, world, gold, path, extra_cache):
        ledger = evaluate_assign.OUT_DIR / evaluate_assign.LEDGER
        extra = list(extra_cache) + ([_ro(ledger)] if ledger.exists() else [])
        con, _ = evaluate_assign.build_scratch(world, path, extra_cache=extra)
        return con, {}

    def run(self, ctx, con, run_id, pc):
        later = [r[0] for r in con.execute("SELECT id, occurred_at FROM events WHERE retired_at IS NULL ORDER BY id")
                 if not evaluate_assign.within(r[1], evaluate_assign.CUTOFF)]
        cfg = structure.Config(llm=pc.llm)
        _, counts = evaluate_assign.run_stage(con, cfg, cutoff=evaluate_assign.CUTOFF, judgment="scope",
                                              event_ids=later, run_id=run_id)
        return {"assign": counts}

    def score(self, ctx, con):
        w = evaluate_assign.World.load(ctx.world, evaluate_assign.CUTOFF)
        verdicts = evaluate_assign.load_corrections(evaluate_assign.CORRECTIONS)
        truth = evaluate_assign.Truth(w.draft, w.born, verdicts or {}, "adjudicated" if verdicts else "draft")
        sc = evaluate_assign.score_links(w, evaluate_assign.links_of(evaluate_assign.plans_from_db(con, w.later)),
                                         truth)
        out = {p: {"focus_recall": sc["focus"][p]["recall"], "focus_precision": sc["focus"][p]["precision"],
                   "recall": sc["all"][p]["recall"], "precision": sc["all"][p]["precision"],
                   "focus_links": sc["focus"][p]["links"], "focus_gold": sc["focus"][p]["gold"]} for p in PARTS}
        out["all"]["adjudicated_truth"] = bool(verdicts)
        return out


ADAPTERS: dict[str, StageAdapter] = {"triage": TriageAdapter(), "merge": MergeAdapter(), "assign": AssignAdapter()}


# ------------------------------------------------------------- decision rule --
def _meter_of(stage_counts: dict) -> llm.Meter:
    m = llm.Meter()
    for counts in stage_counts.values():
        for k in vars(m):
            v = counts.get(f"llm_{k}")
            if v:
                setattr(m, k, getattr(m, k) + v)
    return m


def usage_of(m: llm.Meter) -> dict:
    return {"calls": m.calls, "failed": m.failed, "cache_hits": m.cache_hits, "unanswered": m.unanswered,
            "refused": m.refused,
            "spent": {"input_tokens": m.input_tokens, "output_tokens": m.output_tokens,
                      "model_seconds": round(m.model_ms / 1000, 1), "cost_usd": round(m.cost_usd, 4)},
            "equivalent": {"calls": m.calls + m.cache_hits, "input_tokens": m.input_tokens + m.cached_input_tokens,
                           "output_tokens": m.output_tokens + m.cached_output_tokens,
                           "model_seconds": round((m.model_ms + m.cached_model_ms) / 1000, 1),
                           "cost_usd": round(m.cost_usd + m.cached_cost_usd, 4)}}


def noise_floor(samples: list[float], *, minimum: float = DEFAULT_FLOOR_MIN, assumed: float = 0.03) -> dict:
    """The range of the gating metric over repeated runs of one configuration, at least `minimum`;
    `assumed` when fewer than two runs were made."""
    xs = [x for x in samples if x is not None]
    if len(xs) < 2:
        return {"samples": xs, "measured": None, "minimum": minimum, "used": assumed, "source": "assumed"}
    measured = round(max(xs) - min(xs), 4)
    return {"samples": xs, "measured": measured, "minimum": minimum, "used": max(measured, minimum),
            "source": "measured" if measured >= minimum else "minimum"}


def _cost(r: dict) -> tuple[float, int]:
    return (r["cost"] or 0.0, r["tokens"] or 0)


def pareto(rows: list[dict]) -> set[str]:
    """Labels no other row beats on both quality (higher) and cost (lower); a tie on one
    and a win on the other counts as beating. rows: {"label", "quality", "cost", "tokens"}."""
    scored = [r for r in rows if r["quality"] is not None]
    out = set()
    for r in scored:
        beaten = any(o is not r and o["quality"] >= r["quality"] and _cost(o) <= _cost(r)
                     and (o["quality"] > r["quality"] or _cost(o) < _cost(r)) for o in scored)
        if not beaten:
            out.add(r["label"])
    return out


def decide(rows: list[dict], *, bar: float, floor: float, baseline: str, min_gain: float = MIN_GAIN) -> dict:
    """Plan 5.3 steps 2-4. rows: {"label", "quality", "cost", "tokens", "guards_ok"}."""
    by = {r["label"]: r for r in rows}
    eligible = [r for r in rows if r["guards_ok"] and r["quality"] is not None]
    if not eligible:
        return {"choice": None, "rule": "no configuration passes the guards", "ties": [], "meets_bar": False,
                "best": None, "notes": []}
    best = max(eligible, key=lambda r: (r["quality"], [-x for x in _cost(r)]))
    tie = lambda r: round(best["quality"] - r["quality"], 6) < round(floor, 6)  # noqa: E731
    ties = [r for r in eligible if tie(r)]
    meeting = [r for r in ties if r["quality"] >= bar]
    notes = []
    if meeting:
        pick = min(meeting, key=_cost)
        rule = "cheapest configuration that meets the bar and ties with the best"
    else:
        pick = min(ties, key=_cost)
        rule = "no configuration meets the bar: cheapest of those that tie with the best"
    b = by.get(baseline)
    if b is not None and pick is not b and b in eligible and _cost(pick) > _cost(b):
        gain = round(pick["quality"] - b["quality"], 6)
        if not (gain > floor and (b["quality"] < bar or gain >= min_gain)):
            notes.append(f"rule 4: {pick['label']} is dearer than the baseline and gains {gain:+.3f}, which is not"
                         f" more than the floor {floor:.3f}" + ("" if b["quality"] < bar else
                                                                  f" with at least {min_gain:.2f}")
                         + "; the baseline stays")
            pick = b
            rule = "baseline kept by rule 4"
    return {"choice": pick["label"], "rule": rule, "best": best["label"], "best_quality": best["quality"],
            "ties": [r["label"] for r in ties], "meets_bar": pick["quality"] >= bar, "notes": notes}


# ------------------------------------------------------------------------ run --
def _ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


def _slug(s: str) -> str:
    return re.sub(r"[^\w.-]+", "_", s).strip("_") or "config"


def _drop(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def _harvest(con, watermark: int, ledger: sqlite3.Connection, stage: str, label: str, note: dict) -> int:
    """Copy the model calls made in a scratch copy into the benchmark ledger, under a ledger run."""
    rows = con.execute("SELECT * FROM llm_calls WHERE id > ? ORDER BY id", (watermark,)).fetchall()
    if not rows:
        return 0
    st = Store(ledger)
    lrun = st.start_run("daily", f"bench:{stage}:{label}", pipeline.PROMPT_VERSIONS, note=json.dumps(note))
    for r in rows:
        st.log_llm_call(run_id=lrun, tier=r["tier"], model=r["model"], prompt_name=r["prompt_name"],
                        prompt_version=r["prompt_version"], input_hash=r["input_hash"], output=r["output"],
                        ok=bool(r["ok"]), input_tokens=r["input_tokens"], output_tokens=r["output_tokens"],
                        cost_usd=r["cost_usd"], duration_ms=r["duration_ms"], error=r["error"],
                        variant=r["variant"] or "")
    st.end_run(lrun)
    return len(rows)


def _trim(gold: dict, n: int | None) -> dict:
    if not n:
        return gold
    keep = sorted(gold["raw_items"], key=lambda r: r["id"])[:n]
    return {**gold, "raw_items": keep, "_limited_to": n}


def run(stage: str, configs: list[BenchConfig | dict], *, repeat: int = 1, gold: Path | dict | None = None,
        bench_dir: Path | None = None, world_path: Path | None = None, cache_from: list[Path] | None = None,
        estimate: bool = False, keep_dbs: bool = False, allow_upstream_calls: bool = False,
        limit_items: int | None = None, gating: str | None = None, bar: float | None = None,
        guards: dict | None = None, noise_floor_min: float = DEFAULT_FLOOR_MIN, decide_on: str = "all",
        echo: Callable[[str], None] | None = None) -> dict:
    """Run `stage` under each configuration on the gold set and apply the decision rule.

    repeat: runs of the baseline for the noise floor (1 = no extra run; N adds N-1 runs with the cache
    off). estimate: cache-only, no model call; reports the calls each configuration would need.
    cache_from: read-only databases whose cache is shared (default data/eval/replay.db if present).
    allow_upstream_calls: let the stages upstream of the benchmarked one call the model on a cache miss
    (default: refuse, so a merge benchmark never pays for triage by accident)."""
    say = echo or (lambda s: log.info("%s", s))
    if stage not in ADAPTERS:
        raise BenchError(f"unknown stage {stage!r} (one of {', '.join(ADAPTERS)})")
    ad = ADAPTERS[stage]
    cfgs = [c if isinstance(c, BenchConfig) else BenchConfig.from_dict(c) for c in configs]
    if not cfgs:
        raise BenchError("no configurations")
    labels = [c.label for c in cfgs]
    if len(set(labels)) != len(labels):
        raise BenchError(f"configuration labels must be unique: {labels}")
    for c in cfgs:
        ad.validate(c)
    flagged = [c for c in cfgs if c.baseline]
    if len(flagged) > 1:
        raise BenchError("at most one configuration may be the baseline")
    base_cfg = flagged[0] if flagged else cfgs[0]
    gating = gating or ad.gating
    bar = ad.bar if bar is None else bar
    guards = dict(ad.guards if guards is None else guards)
    if decide_on not in PARTS:
        raise BenchError(f"decide_on must be one of {PARTS}")
    if repeat < 1:
        raise BenchError("repeat must be at least 1")

    world_path = Path(world_path or db.WORLD_DB)
    if not world_path.exists():
        raise BenchError(f"{world_path}: no such database")
    bench_dir = Path(bench_dir or BENCH_DIR)
    bench_dir.mkdir(parents=True, exist_ok=True)
    forbidden = {world_path.resolve(), Path(db.WORLD_DB).resolve(), Path(db.USER_DB).resolve()}
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = bench_dir / f"{stage}-{stamp}"
    k = 2
    while run_dir.exists() or (bench_dir / f"{run_dir.name}.json").exists():
        run_dir = bench_dir / f"{stage}-{stamp}-{k}"
        k += 1
    run_dir.mkdir()
    ledger_path = bench_dir / "calls.db"
    if {ledger_path.resolve(), (run_dir / "base.db").resolve()} & forbidden:
        raise BenchError("the benchmark directory may not hold world.db or user.db")

    if isinstance(gold, dict):
        gold_doc, gold_src = gold, "(given)"
    else:
        gp = Path(gold) if gold else db.ROOT / "curation" / "gold_v1.json"
        if not gp.exists():
            raise BenchError(f"{gp}: no gold set")
        gold_doc, gold_src = json.loads(gp.read_text()), str(gp)
    gold_doc = _trim(gold_doc, limit_items)

    t_start = datetime.now()
    world = _ro(world_path)
    ledger = db.world(ledger_path)
    if cache_from is None:
        cache_from = [p for p in [evaluate.EVAL_DIR / "replay.db"] if p.exists()]
    extra = [ledger] + [_ro(p) for p in cache_from if Path(p).resolve() != world_path.resolve()]

    say(f"bench {stage}: building the base replay in {run_dir}")
    base_path = run_dir / "base.db"
    scon, back = ad.base(world, gold_doc, base_path, extra)
    for x in extra[1:]:
        x.close()
    ctx = Context(world=world, gold=gold_doc, back=back)
    run_id = Store(scon).start_run("daily", f"bench:{stage}", pipeline.PROMPT_VERSIONS,
                                   note=json.dumps({"bench": stage, "run_dir": run_dir.name}))
    wm = scon.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
    up = ad.setup(ctx, scon, run_id, cache_only=estimate or not allow_upstream_calls)
    spent = llm.Meter().add(up)
    _harvest(scon, wm, ledger, stage, "upstream", {"bench": run_dir.name, "upstream": True})
    if up.refused and not estimate:
        raise BenchError(f"{up.refused} upstream model call(s) of the {stage} benchmark are not cached (the inputs"
                         " changed since the cache was filled). Fill the cache first, or pass allow_upstream_calls.")
    scon.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    jobs = [(c, 0) for c in cfgs] + ([] if estimate else [(base_cfg, k) for k in range(1, repeat)])
    done_cfgs, repeats = [], []
    for cfg, rep in jobs:
        name = _slug(cfg.label) + (f"-repeat{rep}" if rep else "")
        path = run_dir / f"{name}.db"
        dst = sqlite3.connect(path)
        scon.backup(dst)
        dst.close()
        con = db.world(path)
        pc = ad.pipeline_config(cfg, no_cache=rep > 0, cache_only=estimate)
        say(f"bench {stage}: {cfg.label}" + (f" (repeat {rep}, cache off)" if rep else "")
            + (" (estimate: cache only)" if estimate else ""))
        watermark = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
        t0 = datetime.now()
        counts = ad.run(ctx, con, run_id, pc)
        secs = round((datetime.now() - t0).total_seconds(), 1)
        metrics = ad.score(ctx, con)
        m = _meter_of(counts)
        spent.add(m)
        logged = _harvest(con, watermark, ledger, stage, cfg.label + (f"#repeat{rep}" if rep else ""),
                          {"bench": run_dir.name, "label": cfg.label, "repeat": rep, "config": cfg.to_dict()})
        if logged != m.calls:   # every real call is one llm_calls row; anything else is a bug in the meter
            raise BenchError(f"{cfg.label}: meter counted {m.calls} calls but {logged} were logged")
        con.close()
        if not keep_dbs:
            _drop(path)
        entry = {"label": cfg.label, "metrics": metrics, "usage": usage_of(m), "seconds": secs,
                 "counts": counts}
        if rep:
            repeats.append({"repeat": rep, **entry})
        else:
            done_cfgs.append({**entry, "config": cfg.to_dict(), "baseline": cfg is base_cfg,
                              "resolved": ad.resolved(cfg), "pipeline": {
                                  k: getattr(pc, k) for k in ("triage_chunk", "max_group", "cons_batch")}})
        say(f"  {gating} {metrics[decide_on].get(gating)}; calls {m.calls} new, {m.cache_hits} cached;"
            f" {secs}s")
    scon.close()
    world.close()
    if not keep_dbs:
        _drop(base_path)
        try:
            run_dir.rmdir()
        except OSError:
            pass

    result = {
        "bench": "wp bench", "stage": stage, "started_at": t_start.isoformat(timespec="seconds"),
        "seconds": round((datetime.now() - t_start).total_seconds(), 1),
        "gold": gold_src, "gold_human_reviewed": bool(gold_doc.get("human_reviewed")),
        "gold_items": len(gold_doc["raw_items"]), "limited_to_items": limit_items,
        "caveat": ("against a model-adjudicated gold set, not reviewed by the user"
                   if not gold_doc.get("human_reviewed") else ""),
        "pipeline_prompts": pipeline.PROMPT_VERSIONS,
        "prompts": {p: llm.load_prompt(p).version for p in ad.prompts},
        "gating": gating, "bar": bar, "guards": guards, "decide_on": decide_on, "estimate": estimate,
        "repeat": repeat, "baseline": base_cfg.label, "configs": done_cfgs, "repeats": repeats,
        "upstream": usage_of(up), "spent": usage_of(spent),
        "files": {"ledger": str(ledger_path), "run_dir": str(run_dir) if keep_dbs else None},
    }
    if estimate:
        result["estimate_detail"] = _estimate(done_cfgs, base_cfg.label, repeat)
    else:
        _mark(result, ad, noise_floor_min)
    out = bench_dir / f"{run_dir.name}.json"
    out.write_text(json.dumps(result, indent=1, ensure_ascii=False))
    result["files"]["result"] = str(out)
    # rollback journal when closed, so `wp cost --db data/bench/calls.db` (read-only) can open it
    try:
        ledger.execute("PRAGMA journal_mode=DELETE")
    except sqlite3.OperationalError:   # someone else has it open; it stays in WAL mode until the next run
        pass
    ledger.close()
    return result


def _mark(result: dict, ad: StageAdapter, floor_min: float) -> None:
    part, g = result["decide_on"], result["gating"]
    rows = []
    for c in result["configs"]:
        q = c["metrics"][part].get(g)
        failing = {k: c["metrics"][part].get(k) for k, lo in result["guards"].items()
                   if c["metrics"][part].get(k) is None or c["metrics"][part][k] < lo}
        eq = c["usage"]["equivalent"]
        rows.append({"label": c["label"], "quality": q, "cost": eq["cost_usd"],
                     "tokens": eq["input_tokens"] + eq["output_tokens"], "guards_ok": not failing,
                     "guards_failed": failing})
    base = next(c for c in result["configs"] if c["baseline"])
    samples = [base["metrics"][part].get(g)] + [r["metrics"][part].get(g) for r in result["repeats"]]
    noise = noise_floor(samples, minimum=floor_min, assumed=ad.assumed_floor)
    noise["note"] = (f"{len(samples)} run(s) of {base['label']}: the first as configured, the rest with the cache off"
                     if noise["source"] != "assumed" else
                     "not measured (repeat 1): the adapter's assumed floor; run with --repeat 2 to measure it")
    front = pareto(rows)
    dec = decide(rows, bar=result["bar"], floor=noise["used"], baseline=base["label"])
    for c, r in zip(result["configs"], rows):
        c["marks"] = {"pareto": r["label"] in front, "guards_ok": r["guards_ok"], "guards_failed": r["guards_failed"],
                      "meets_bar": r["quality"] is not None and r["quality"] >= result["bar"],
                      "ties_best": r["label"] in dec["ties"], "choice": r["label"] == dec["choice"]}
    result["noise"] = noise
    result["decision"] = dec


def _estimate(cfgs: list[dict], baseline: str, repeat: int) -> dict:
    """Approximate cost of the calls each configuration still needs: the share of its calls
    that missed the cache times the baseline's equivalent tokens (batching changes the number
    of calls more than the total tokens; another model changes output tokens, so this is rough)."""
    base = next(c for c in cfgs if c["label"] == baseline)
    be = base["usage"]["equivalent"]
    base_complete = base["usage"]["refused"] == 0
    out, tot_in, tot_out = [], 0, 0
    for c in cfgs:
        u = c["usage"]
        need = u["cache_hits"] + u["refused"]
        f = u["refused"] / need if need else 0.0
        est_in, est_out = round(f * be["input_tokens"]), round(f * be["output_tokens"])
        same_model = c["resolved"] == base["resolved"] or all(
            c["resolved"][p]["model"] == base["resolved"][p]["model"] for p in c["resolved"])
        out.append({"label": c["label"], "calls_needed": u["refused"], "calls_cached": u["cache_hits"],
                    "est_input_tokens": est_in, "est_output_tokens": est_out,
                    "est_cost_usd": round(f * be["cost_usd"], 4) if same_model and base_complete else None})
        tot_in += est_in
        tot_out += est_out
    rep = {"runs": repeat - 1, "est_input_tokens": (repeat - 1) * be["input_tokens"],
           "est_output_tokens": (repeat - 1) * be["output_tokens"], "est_cost_usd": round((repeat - 1) * be["cost_usd"], 4)}
    return {"configs": out, "repeats": rep, "baseline_fully_cached": base_complete,
            "total_est_input_tokens": tot_in + rep["est_input_tokens"],
            "total_est_output_tokens": tot_out + rep["est_output_tokens"],
            "note": "approximate: the baseline's tokens scaled by the share of calls not cached; "
                    "a later stage's inputs also change when an earlier answer is missing"}


# --------------------------------------------------------------------- render --
def _table(rows: list[dict], cols: list[str]) -> str:
    cell = lambda v: "" if v is None else (f"{v:.3f}" if isinstance(v, float) else str(v))  # noqa: E731
    w = {c: max(len(c), *(len(cell(r.get(c))) for r in rows)) if rows else len(c) for c in cols}
    lines = ["  ".join(c.ljust(w[c]) for c in cols), "  ".join("-" * w[c] for c in cols)]
    lines += ["  ".join(cell(r.get(c)).ljust(w[c]) for c in cols) for r in rows]
    return "\n".join(lines)


def render(result: dict) -> str:
    g, part = result["gating"], result["decide_on"]
    L = [f"== wp bench {result['stage']}  ({result['started_at']}, {result['seconds']}s)",
         f"gold: {result['gold']} ({result['gold_items']} items"
         + (f", limited to the first {result['limited_to_items']}" if result.get("limited_to_items") else "") + ")"
         + (f"; {result['caveat']}" if result["caveat"] else ""),
         f"prompts: {json.dumps(result['prompts'])}; gating {g} on {part} days, bar {result['bar']}"
         + (f"; guards {json.dumps(result['guards'])}" if result["guards"] else ""),
         "cost = the configuration's calls, cached answers counted at what they cost when made (list price)."]
    guard_keys = list(result["guards"])
    rows = []
    for c in result["configs"]:
        r = c["resolved"]
        mk = c.get("marks") or {}
        u, eq = c["usage"], c["usage"]["equivalent"]
        rows.append({
            "config": c["label"] + (" (baseline)" if c["baseline"] else ""),
            "model": "/".join(sorted({v["model"].replace("claude-", "") for v in r.values()})),
            "effort": "/".join(sorted({v["effort"] or "-" for v in r.values()})),
            "batch": c["pipeline"].get({"triage": "triage_chunk"}.get(result["stage"], "max_group")),
            **{f"{g} {p}": c["metrics"][p].get(g) for p in PARTS},
            **{f"{k}": c["metrics"][part].get(k) for k in guard_keys},
            "calls": eq["calls"], "new": u["calls"], "failed": u["failed"], "unanswered": u["unanswered"],
            "in": eq["input_tokens"], "out": eq["output_tokens"], "secs": eq["model_seconds"],
            "$": f"{eq['cost_usd']:.4f}", "$ spent": f"{u['spent']['cost_usd']:.4f}",
            "marks": "".join(ch for ch, on in (("*", mk.get("choice")), ("P", mk.get("pareto")),
                                                ("B", mk.get("meets_bar")), ("T", mk.get("ties_best")),
                                                ("!", mk and not mk.get("guards_ok"))) if on),
        })
    cols = ["config", "model", "effort", "batch", *[f"{g} {p}" for p in PARTS], *guard_keys, "calls", "new",
            "failed", "unanswered", "in", "out", "secs", "$", "$ spent", "marks"]
    L += ["", _table(rows, cols),
          "marks: * chosen, P Pareto (no other config better on both quality and cost), B meets the bar,"
          " T ties the best within the noise floor, ! fails a guard",
          "calls = answers used (new calls + cache hits; retries count); new = real calls made now"]
    if result["repeats"]:
        L += ["", "repeats of the baseline (cache off):"]
        for r in result["repeats"]:
            L.append(f"  repeat {r['repeat']}: {g} " + " / ".join(f"{p} {r['metrics'][p].get(g)}" for p in PARTS)
                     + f"; {r['usage']['calls']} calls, ${r['usage']['spent']['cost_usd']:.4f}")
    if result["estimate"]:
        e = result["estimate_detail"]
        L += ["", "ESTIMATE ONLY: no model call was made; quality numbers above are not meaningful.",
              _table(e["configs"], ["label", "calls_needed", "calls_cached", "est_input_tokens", "est_output_tokens",
                                    "est_cost_usd"]),
              f"noise repeats: {e['repeats']['runs']} run(s), about {e['repeats']['est_input_tokens']} in /"
              f" {e['repeats']['est_output_tokens']} out tokens",
              f"total: about {e['total_est_input_tokens']} input and {e['total_est_output_tokens']} output tokens"
              + ("" if e["baseline_fully_cached"] else " (the baseline itself is not fully cached; numbers are low)"),
              e["note"]]
    else:
        n, d = result["noise"], result["decision"]
        L += ["", f"noise floor on {g}: {n['used']:.3f} ({n['source']}"
              + (f"; measured {n['measured']:.3f} over {len(n['samples'])} runs" if n["measured"] is not None else "")
              + f"). {n['note']}",
              f"decision: {d['choice'] or 'none'} ({d['rule']})"
              + ("" if d["meets_bar"] or not d["choice"] else f"; below the bar of {result['bar']}")]
        L += [f"  {x}" for x in d["notes"]]
    s = result["spent"]
    L += ["", f"spent by this benchmark: {s['calls']} real calls ({s['failed']} failed), {s['spent']['input_tokens']} in /"
              f" {s['spent']['output_tokens']} out tokens, {s['spent']['model_seconds']} model seconds,"
              f" ${s['spent']['cost_usd']:.4f} list price; logged in {result['files']['ledger']}",
          f"result: {result['files'].get('result')}"]
    return "\n".join(L)
