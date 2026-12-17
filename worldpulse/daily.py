"""wp daily: one unattended run of the pipeline.

    1 ingest   code    fetch every active source since its own cursor
    2 prepare  code    pending items, exact dedup, entity match, embed
    3 triage   bulk    structured decisions per item
    4 merge    judge   only ambiguous groups
    5 apply    code    events and sources through store.py
    6 assign   judge   events to threads
    7 discover judge   new threads among the events no thread holds
    8 state    judge   thread state revised from newly filed events
    9 report   code    counts per stage, tokens, duration, failures

A lock file keeps runs from overlapping. A run that dies stays open (ended_at
NULL) and the next `wp daily` resumes it under the same run id; finished
model calls come back from the cache. Operational alerts are macOS
notifications and never carry world-model content.
"""
from __future__ import annotations

import fcntl
import json
import logging
import subprocess
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from . import db, discover, llm, pipeline, structure, threadstate
from .ingest import ingest_incremental
from .store import Store

LOGS = db.DATA / "logs"
LOCK = db.DATA / "daily.lock"
GAP_HOURS = 36
# Token budget of one wp daily invocation (plan 5.5): input plus output tokens of real model calls.
# Measured 2026-12-06: 540k (run 48, catching up) and 708k (run 49, 478 items); a quiet day is ~115k.
# The limit is about twice the heaviest run; WP_RUN_TOKEN_BUDGET overrides it (0 for none).
RUN_TOKEN_BUDGET = 1_500_000
log = logging.getLogger("worldpulse")


def notify(message: str, title: str = "WorldPulse") -> None:
    """macOS notification. Operational alerts carry no world-model content; the one content alert (M3-12) is
    assembled by code in alerts.py from titles already in the database."""
    esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')  # noqa: E731
    try:
        subprocess.run(["/usr/bin/osascript", "-e", f'display notification "{esc(message)}" with title "{esc(title)}"'],
                       timeout=10, capture_output=True)
    except Exception:  # an alert must never break the run
        pass
    log.warning("ALERT: %s", message)


def last_success(con) -> str | None:
    return con.execute("SELECT MAX(ended_at) FROM runs WHERE kind = 'daily' AND ended_at IS NOT NULL"
                       " AND note LIKE '%\"ok\": true%'").fetchone()[0]


def hours_since(ts: str | None) -> float | None:
    if not ts:
        return None
    t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - t).total_seconds() / 3600


def _setup_logging(path: Path) -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger("worldpulse")
    root.setLevel(logging.INFO)
    root.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%dT%H:%M:%S")
    for h in (logging.FileHandler(path), logging.StreamHandler(sys.stdout)):
        h.setFormatter(fmt)
        root.addHandler(h)


def run_daily(*, cfg: pipeline.Config | None = None, skip_ingest: bool = False, sources: list[str] | None = None,
              dry_run: bool = False) -> int:
    cfg = cfg or pipeline.Config()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    _setup_logging(LOGS / f"daily-{stamp}.log")
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.error("another wp daily is running; exiting")
        return 2
    con = db.world()
    if dry_run:
        return _dry_run(con, cfg)
    store = Store(con)

    last = last_success(con)
    gap = hours_since(last)
    if gap is not None and gap > GAP_HOURS:
        notify(f"Last successful daily run was {gap:.0f} hours ago. Catching up now.")

    open_run = con.execute("SELECT id FROM runs WHERE kind = 'daily' AND ended_at IS NULL ORDER BY id DESC"
                           " LIMIT 1").fetchone()
    if open_run:
        run_id = open_run["id"]
        log.info("resuming unfinished run %d", run_id)
    else:
        run_id = store.start_run("daily", f"{llm.model_for('bulk')}+{llm.model_for('judge')}+{llm.model_for('synth')}",
                                 pipeline.PROMPT_VERSIONS, note=json.dumps({"log": f"daily-{stamp}.log"}))
        log.info("started run %d", run_id)
    if gap is not None and gap > GAP_HOURS:
        store.add_collection_gap(run_id, last, db.now(), gap)   # plan 8.3; once per run
    version = llm.cli_version()
    store.set_run_cli_version(run_id, version)
    budget = db.env("WP_RUN_TOKEN_BUDGET")
    budget = RUN_TOKEN_BUDGET if budget is None else int(budget)
    llm.set_budget(budget or None)
    log.info("claude CLI %s; token budget %s", version, budget or "none")
    t0 = time.monotonic()
    report: dict = {"run_id": run_id, "log": f"daily-{stamp}.log"}
    failed_sources: list[str] = []
    try:
        if not skip_ingest:
            store.stage_start(run_id, "ingest")
            rows = ingest_incremental(con, sources)
            errs = [r for r in rows if r["error"]]
            failed_sources = [r["key"] for r in errs if r["fail_streak"] >= 2]
            counts = {"sources": len(rows), "ok": len(rows) - len(errs), "failed": [r["key"] for r in errs],
                      "new_items": sum(r["new"] for r in rows)}
            store.stage_end(run_id, "ingest", counts)
            report["ingest"] = counts
            for r in errs:
                log.warning("source %s failed (%d in a row): %s", r["key"], r["fail_streak"], r["error"])
            log.info("ingest: %d new items from %d/%d sources", counts["new_items"], counts["ok"], counts["sources"])
        report.update(pipeline.run_stages(con, run_id, cfg))
        report["assign"] = structure.run_assign(con, run_id, structure.Config())   # M2-4
        report["discover"] = discover.run_discover(con, run_id, discover.Config())  # M2-5, with the judge
        report["state"] = threadstate.run_state(con, run_id, threadstate.Config())  # M2-6
        for stage in ("prepare", "triage", "merge", "apply", "assign", "discover", "state"):
            log.info("%s: %s", stage, json.dumps(report.get(stage)))
    except llm.BackendStopped as e:
        # Nothing half-judged is written: the stage stops before its writes, answers so far are cached,
        # and the run stays open so the next wp daily resumes it.
        log.warning("run %d stopped: %s; it resumes on the next wp daily", run_id, e)
        stops = store.note_run_stop(run_id, f"{type(e).__name__}: {e}")
        if isinstance(e, llm.NotSignedIn):
            notify(f"Daily run {run_id} stopped: the claude CLI is not signed in. Run `claude auth login`, then wp daily.")
        elif isinstance(e, llm.BudgetReached):
            notify(f"Daily run {run_id} is partial: its token budget ({budget:,}) is spent. The rest carries over.")
        else:
            notify(f"Daily run {run_id} is partial: usage limit reached. Run wp daily again after it resets.")
        if stops >= 2:   # plan 8.5 M3-1: two stopped runs in a row
            notify(f"Daily run {run_id} has now stopped {stops} times in a row ({type(e).__name__}).")
        return 3
    except Exception as e:
        log.error("run %d failed: %s\n%s", run_id, e, traceback.format_exc())
        notify(f"Daily run {run_id} failed: {type(e).__name__}. It resumes on the next run.")
        return 1
    secs = round(time.monotonic() - t0, 1)
    report["usage"] = llm.usage(con, run_id)
    report["seconds"] = secs
    nothing_fetched = "ingest" in report and report["ingest"]["sources"] and not report["ingest"]["ok"]
    report["ok"] = not nothing_fetched   # a run that could reach no source is not a successful collection
    if nothing_fetched:
        notify("Daily run could not reach any source (network down?). It will catch up on the next run.")
    store.stage_start(run_id, "report")
    store.stage_end(run_id, "report", {"seconds": secs, **report["usage"]})
    store.end_run(run_id, note=json.dumps(report))
    log.info("run %d done in %ss; model usage %s", run_id, secs, json.dumps(report["usage"]))
    if failed_sources:
        more = f" and {len(failed_sources) - 5} more" if len(failed_sources) > 5 else ""
        notify(f"Sources failing for the second run in a row: {', '.join(failed_sources[:5])}{more}")
    return 0


def _dry_run(con, cfg: pipeline.Config) -> int:
    """Run stages 2-5 against a temporary copy of world.db and print what would be written."""
    import shutil
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="wp-dry-")) / "world.db"
    con.execute("PRAGMA wal_checkpoint(FULL)")
    shutil.copy(db.WORLD_DB, tmp)
    scon = db.world(tmp)
    # carry the model cache so a dry run followed by a real run costs nothing extra
    store = Store(scon)
    run_id = store.start_run("daily", f"{llm.model_for('bulk')}+{llm.model_for('judge')}+{llm.model_for('synth')}", pipeline.PROMPT_VERSIONS,
                             note="dry run")
    before = scon.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
    report = pipeline.run_stages(scon, run_id, cfg)
    report["assign"] = structure.run_assign(scon, run_id, structure.Config())
    report["discover"] = discover.run_discover(scon, run_id, discover.Config())
    report["state"] = threadstate.run_state(scon, run_id, threadstate.Config())
    for stage, counts in report.items():
        print(f"{stage}: {json.dumps(counts)}")
    for e in scon.execute("SELECT e.id, e.occurred_at, e.status, t.name topic, e.title,"
                          " (SELECT COUNT(*) FROM event_sources s WHERE s.event_id = e.id) n FROM events e"
                          " JOIN topics t ON t.id = e.topic_id WHERE e.id > ? ORDER BY e.occurred_at", (before,)):
        print(f"  would create  {e['occurred_at'][:10]}  {e['status']:<10} {e['topic']:<26} {e['n']} src  {e['title']}")
    for r in scon.execute("SELECT c.event_id, e.title, c.detail FROM change_log c JOIN events e ON e.id = c.event_id"
                          " WHERE c.run_id = ? AND c.change_type = 'sources_added'", (run_id,)):
        print(f"  would extend  event {r['event_id']} ({r['title'][:60]}) with {len(json.loads(r['detail'])['items'])}")
    for r in scon.execute("SELECT a.event_id, e.title, a.decision, a.thread_id, th.title thread, a.reason"
                          " FROM assignment_judgments a JOIN events e ON e.id = a.event_id"
                          " LEFT JOIN threads th ON th.id = a.thread_id WHERE a.run_id = ? AND a.decision != 'none'",
                          (run_id,)):
        print(f"  would {r['decision']:<9} event {r['event_id']} ({r['title'][:50]}) -> T{r['thread_id']}"
              f" {r['thread'][:40]}: {r['reason']}")
    # copy new llm_calls back into the real cache only: calls are facts about the model, not the world
    rows = scon.execute("SELECT tier, model, prompt_name, prompt_version, input_hash, output, input_tokens,"
                        " output_tokens, cost_usd, duration_ms, ok, error, variant, served_model FROM llm_calls"
                        " WHERE run_id = ?",
                        (run_id,)).fetchall()
    real = Store(con)
    for r in rows:
        real.log_llm_call(run_id=None, **dict(r))
    print(f"dry run wrote nothing to world.db except {len(rows)} cached model calls (database copy: {tmp})")
    return 0
