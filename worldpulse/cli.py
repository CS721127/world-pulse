"""wp: the WorldPulse command line."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import db


def _since(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def _table(rows: list[dict], cols: list[str]) -> None:
    widths = {c: max(len(c), *(len(str(r.get(c) if r.get(c) is not None else "")) for r in rows)) if rows else len(c)
              for c in cols}
    print("  ".join(c.ljust(widths[c]) for c in cols))
    print("  ".join("-" * widths[c] for c in cols))
    for r in rows:
        print("  ".join(str(r.get(c) if r.get(c) is not None else "").ljust(widths[c]) for c in cols))


def cmd_fetch(args) -> int:
    """Run one fetcher alone and print a count and three sample titles. Writes nothing."""
    from . import fetch
    from .sources import BY_KEY, SOURCES
    keys = args.keys or [s["key"] for s in SOURCES]
    failed = 0
    for key in keys:
        src = BY_KEY.get(key)
        if src is None:
            print(f"{key}: unknown source", file=sys.stderr)
            failed += 1
            continue
        try:
            items = fetch.fetch(src, _since(args.since))
        except Exception as e:
            print(f"{key}: FAILED {type(e).__name__}: {e}")
            failed += 1
            continue
        dates = sorted(i["published_at"] for i in items if i["published_at"])
        span = f"{dates[0][:10]} .. {dates[-1][:10]}" if dates else "no dates"
        print(f"{key}: {len(items)} items ({span})")
        for it in items[:3]:
            print(f"    {(it['published_at'] or '')[:10]}  {it['title'][:100]}")
    return 1 if failed else 0


def cmd_ingest(args) -> int:
    from .ingest import ingest
    con = db.world()
    report = ingest(con, _since(args.since), args.source or None)
    for r in report:
        r["earliest"] = (r["earliest"] or "")[:10]
        r["latest"] = (r["latest"] or "")[:10]
        r["error"] = (r["error"] or "")[:70]
    _table(report, ["key", "seen", "new", "earliest", "latest", "seconds", "error"])
    ok = [r for r in report if not r["error"] and r["seen"]]
    print(f"\n{sum(r['new'] for r in report)} new items; {len(ok)} of {len(report)} sources returned items;"
          f" {sum(1 for r in report if r['error'])} failed.")
    return 0


def cmd_check(args) -> int:
    from .store import check
    violations = check(db.world())
    for v in violations:
        print(v)
    print(f"{len(violations)} violation(s)")
    return 1 if violations else 0


def cmd_stats(args) -> int:
    from .stats import print_stats
    print_stats(db.world())
    return 0


def cmd_cost(args) -> int:
    """Read-only: opens the database without applying schema or migrations."""
    import sqlite3

    from . import cost
    path = Path(args.db) if args.db else db.WORLD_DB
    if not path.exists():
        print(f"{path}: no such database", file=sys.stderr)
        return 1
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    rep = cost.report(con, days=None if args.all else args.days, since=args.since, budget_tokens=args.budget)
    print(json.dumps(rep, indent=1) if args.json else cost.render(rep))
    return 0


def cmd_export_items(args) -> int:
    from .curation import export_items
    export_items(db.world(), Path(args.out), _since(args.since), args.until)
    return 0


def cmd_import_curation(args) -> int:
    from .curation import import_curation, CurationError
    try:
        import_curation(db.world(), Path(args.file), dry_run=args.dry_run)
    except CurationError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


def cmd_export_gold(args) -> int:
    if args.v2:
        from .corrections import export_gold_v2
        doc = export_gold_v2(db.world(), db.user(), Path("curation/gold_v2.json"))
        print(json.dumps(doc["counts"], indent=1))
        return 0
    from .curation import export_gold
    export_gold(db.world(), Path(args.out), Path(args.corrections) if args.corrections else None)
    return 0


def cmd_corrections(args) -> int:
    con = db.user()
    rows = con.execute("SELECT * FROM corrections WHERE (? OR resolved_at IS NULL) ORDER BY id",
                       (int(args.all),)).fetchall()
    for r in rows:
        print(json.dumps(dict(r), ensure_ascii=False))
    print(f"{len(rows)} correction(s)")
    return 0


def cmd_llm_probe(args) -> int:
    """M1-1 check: per-call overhead of the model backend, and the cache."""
    import time as _time
    from . import llm, pipeline
    con = db.world()
    rows = con.execute(f"SELECT {pipeline.ITEM_COLS} FROM raw_items r JOIN sources s ON s.id = r.source_id"
                       " ORDER BY r.id DESC LIMIT ?", (args.items,)).fetchall()
    text, lookup, _ = pipeline.topic_listing(con)
    from . import entities
    ents = entities.names(con)
    ent_of = entities.item_entities(con, [r["id"] for r in rows])
    triage_vars = {"topics": text, "items": "\n".join(pipeline.item_line(r, ents, ent_of[r["id"]]) for r in rows),
                   "_ids": [r["id"] for r in rows]}
    out = []
    nonce = str(int(_time.time()))
    for tier in args.tiers:
        for label, prompt, variables, check in (
                ("empty", "ping", {"nonce": nonce}, lambda o, v: [] if isinstance(o, dict) and o.get("ok") else ["no ok"]),
                (f"triage x{len(rows)}", "triage", triage_vars, pipeline._check_triage(lookup))):
            for attempt in ("first", "repeat"):
                before = con.execute("SELECT COALESCE(MAX(id), 0) FROM llm_calls").fetchone()[0]
                t0 = _time.monotonic()
                res = llm.complete_many(con, None, prompt, [variables], check, tier=tier, workers=1)[0]
                secs = _time.monotonic() - t0
                calls = con.execute("SELECT * FROM llm_calls WHERE id > ? ORDER BY id", (before,)).fetchall()
                last = calls[-1] if calls else None
                out.append({"tier": tier, "model": llm.model_for(tier), "call": label, "attempt": attempt,
                            "ok": res is not None, "model_calls": len(calls),
                            "in_tokens": last["input_tokens"] if last else "cache hit",
                            "out_tokens": last["output_tokens"] if last else "",
                            "seconds": round(secs, 1),
                            "usd_list": round(last["cost_usd"], 4) if last and last["cost_usd"] else ""})
                print(out[-1], flush=True)
    _table(out, ["tier", "model", "call", "attempt", "ok", "model_calls", "in_tokens", "out_tokens", "seconds",
                 "usd_list"])
    return 0


def _cfg(args):
    from .pipeline import Config
    cfg = Config()
    for k in ("cap", "low", "high", "top_k", "triage_chunk"):
        v = getattr(args, k, None)
        if v is not None:
            setattr(cfg, k, v)
    return cfg


def cmd_daily(args) -> int:
    from .daily import run_daily
    return run_daily(cfg=_cfg(args), skip_ingest=args.skip_ingest, sources=args.source, dry_run=args.dry_run)


def cmd_eval(args) -> int:
    from .evaluate import print_result, run_eval
    r = run_eval(Path(args.gold) if args.gold else None, _cfg(args))
    print_result(r)
    return 0


def cmd_seed_entities(args) -> int:
    from . import entities
    con = db.world()
    try:
        n = entities.seed(con, required=True)
    except FileNotFoundError as e:
        print(str(e), file=sys.stderr)
        return 1
    rows = con.execute("SELECT id, title, summary FROM raw_items").fetchall()
    found = entities.match_items(con, rows)
    print(f"added {n} entities; {sum(1 for v in found.values() if v)} of {len(rows)} items match at least one")
    return 0


def cmd_load_subjects(args) -> int:
    from . import subjects
    r = subjects.load(db.world(), Path(args.file) if args.file else subjects.SUBJECTS, dry_run=args.dry_run)
    for prob in r["problems"]:
        print(f"problem: {prob}", file=sys.stderr)
    if not r["ok"]:
        return 1
    print(("would load: " if r["dry_run"] else f"run {r['run_id']}: ")
          + f"{len(r['entities_added'])} entities added, {len(r['aliases_changed'])} alias sets changed,"
          f" {len(r['threads_set'])} threads given subjects, {len(r.get('scopes_set', []))} scope notes set")
    return 0


def cmd_rematch_entities(args) -> int:
    from . import entities
    r = entities.rematch(db.world(), dry_run=args.dry_run)
    print(json.dumps(r, indent=1, default=str))
    return 0


def cmd_assign(args) -> int:
    """Assign events to threads. Without --write it is a dry run: model calls go to a scratch copy
    and nothing is written."""
    from . import llm, structure
    from .store import Store
    con = db.world()
    cfg = structure.Config()
    if not args.write:
        structure.assign(con, None, cfg, dry_run=True)
        return 0
    store = Store(con)
    run_id = store.start_run("daily", llm.model_for("judge"), structure.ASSIGN_VERSION, note="wp assign --write")
    report = structure.run_assign(con, run_id, cfg)
    store.end_run(run_id, note=json.dumps({"assign": report}))
    print(json.dumps(report, indent=1))
    return 0


def cmd_eval_assign(args) -> int:
    """Replay the assign stage on the date split in data/eval/assign/ (world.db is only read).
    --rescore FILE scores a saved result again, e.g. once the adjudication exists (no model call)."""
    from . import evaluate_assign as ea
    corrections = None if args.no_corrections else ea.CORRECTIONS
    if args.rescore:
        r = ea.rescore(json.loads(Path(args.rescore).read_text()), corrections=corrections)
    else:
        r = ea.run(corrections=corrections, label=args.label or "", echo=print)
    print(ea.render(r, disagreements_of="adjudicated" if r.get("corrections") else "draft"))
    return 0


def cmd_discover(args) -> int:
    """Find new threads among events no thread holds. A dry run unless --write."""
    from . import discover, llm
    from .store import Store
    con = db.world()
    if not args.write:
        discover.discover(con, None, discover.Config(), dry_run=True)
        return 0
    store = Store(con)
    p = llm.load_prompt(discover.PROMPT)
    run_id = store.start_run("daily", f"{llm.model_for(p.tier)}+{llm.model_for('synth')}",
                             f"{p.version}+{llm.load_prompt(discover.GATE).version}+{llm.load_prompt('verify').version}", note="wp discover --write")
    report = discover.run_discover(con, run_id, discover.Config())
    store.end_run(run_id, note=json.dumps({"discover": report}))
    print(json.dumps(report, indent=1))
    return 0


def cmd_state(args) -> int:
    """Revise thread state from the events filed since it was written. A dry run unless --write."""
    from . import llm, threadstate
    from .store import Store
    con = db.world()
    if not args.write:
        threadstate.update(con, None, threadstate.Config(), dry_run=True)
        return 0
    store = Store(con)
    p = llm.load_prompt(threadstate.PROMPT)
    run_id = store.start_run("daily", f"{llm.model_for(p.tier)}+{llm.model_for('synth')}",
                             f"{p.version}+{llm.load_prompt('verify').version}", note="wp state --write")
    report = threadstate.run_state(con, run_id, threadstate.Config())
    store.end_run(run_id, note=json.dumps({"state": report}))
    print(json.dumps(report, indent=1))
    return 0


def cmd_claims(args) -> int:
    """Claims and first probabilities for new unverified events (M3-3). A dry run unless --write."""
    from . import credibility, llm
    from .store import Store
    con = db.world()
    cfg = credibility.Config()
    ids = [int(x) for x in args.events.split(",")] if args.events else None
    if not args.write:
        recs = credibility.run(con, None, cfg, dry_run=True, max_age_days=None if args.all else args.days,
                               event_ids=ids)
        print(f"{len(recs)} event(s); nothing written")
        return 0
    store = Store(con)
    c, f = llm.load_prompt(credibility.CLAIMS), llm.load_prompt(credibility.FORECAST)
    run_id = store.start_run("daily", llm.model_for(c.tier), f"{c.version}+{f.version}", note="wp claims --write")
    report = credibility.run_claims(con, run_id, cfg)
    store.end_run(run_id, note=json.dumps({"claims": report}))
    print(json.dumps(report, indent=1))
    return 0


def cmd_resolve(args) -> int:
    """New evidence against open claims and expectations (M3-4). A dry run unless --write."""
    from . import llm, resolve
    from .store import Store
    con = db.world()
    ids = [int(x) for x in args.events.split(",")] if args.events else None
    cfg = resolve.Config(lookback_days=args.days)
    if not args.write:
        recs = resolve.run(con, None, cfg, dry_run=True, event_ids=ids)
        print(f"{len(recs)} event(s) judged; nothing written")
        return 0
    store = Store(con)
    p = llm.load_prompt(resolve.PROMPT)
    run_id = store.start_run("daily", llm.model_for(p.tier), p.version, note="wp resolve --write")
    report = resolve.run_resolve(con, run_id, cfg)
    store.end_run(run_id, note=json.dumps({"resolve": report}))
    print(json.dumps(report, indent=1))
    return 0


def cmd_expect(args) -> int:
    """First expectations, with probabilities, for active threads that have none (M3-5). Dry unless --write."""
    from . import llm, surprise
    from .store import Store
    con = db.world()
    if not args.write:
        recs = surprise.seed(con, None, surprise.Config(), dry_run=True)
        print(f"{len(recs)} thread(s); nothing written")
        return 0
    store = Store(con)
    e, f = llm.load_prompt(surprise.EXPECT), llm.load_prompt("forecast")
    run_id = store.start_run("daily", llm.model_for(e.tier), f"{e.version}+{f.version}", note="wp expect --write")
    report = surprise.run_seed(con, run_id)
    store.end_run(run_id, note=json.dumps({"expect": report}))
    print(json.dumps(report, indent=1))
    return 0


def cmd_compare(args) -> int:
    """Surprise marks for new events on threads with open expectations (M3-5). Dry unless --write;
    --replay DATE marks the events after DATE against expectations seeded from the state of then."""
    from . import llm, surprise
    from .store import Store
    con = db.world()
    if args.replay:
        out = surprise.replay(con, args.replay, args.until)
        print(json.dumps(out["counts"], indent=1))
        return 0
    if not args.write:
        recs = surprise.compare(con, None, surprise.Config(), dry_run=True)
        print(f"{len(recs)} mark(s); nothing written")
        return 0
    store = Store(con)
    p = llm.load_prompt(surprise.COMPARE)
    run_id = store.start_run("daily", llm.model_for(p.tier), p.version, note="wp compare --write")
    report = surprise.run_compare(con, run_id)
    store.end_run(run_id, note=json.dumps({"compare": report}))
    print(json.dumps(report, indent=1))
    return 0


def cmd_deep(args) -> int:
    """The deep path over its queue (M3-6). A dry run unless --write."""
    from . import deep, llm
    from .store import Store
    con = db.world()
    if not args.write:
        recs = deep.run(con, None, deep.Config(), dry_run=True)
        print(f"{len(recs)} thread(s); nothing written")
        return 0
    store = Store(con)
    p = llm.load_prompt(deep.PROMPT)
    run_id = store.start_run("daily", f"{llm.model_for(p.tier)}+{llm.model_for('synth')}",
                             f"{p.version}+{llm.load_prompt('verify').version}+{llm.load_prompt('forecast').version}",
                             note="wp deep --write")
    report = deep.run_deep(con, run_id)
    store.end_run(run_id, note=json.dumps({"deep": report}))
    print(json.dumps(report, indent=1))
    return 0


def cmd_markets(args) -> int:
    """Prediction-market questions on what the threads are about (M3-7). A dry run unless --write."""
    from . import llm, markets
    from .store import Store
    con = db.world()
    if not args.write:
        recs = markets.run(con, None, markets.Config(), dry_run=True)
        print(f"{len(recs)} question(s) taken; nothing written")
        return 0
    store = Store(con)
    f, r = llm.load_prompt(markets.FORECAST), llm.load_prompt(markets.REVIEW)
    run_id = store.start_run("daily", llm.model_for(f.tier), f"{f.version}+{r.version}", note="wp markets --write")
    report = markets.run_markets(con, run_id)
    store.end_run(run_id, note=json.dumps({"markets": report}))
    print(json.dumps(report, indent=1))
    return 0


def cmd_directions(args) -> int:
    """Directions forming across a topic's threads (M3-7, weekly). A dry run unless --write."""
    from . import directions, llm
    from .store import Store
    con = db.world()
    ids = [int(x) for x in args.topics.split(",")] if args.topics else None
    if not args.write:
        recs = directions.run(con, None, directions.Config(), dry_run=True, topic_ids=ids)
        print(f"{len(recs)} topic(s); nothing written")
        return 0
    store = Store(con)
    d, f = llm.load_prompt(directions.PROMPT), llm.load_prompt("forecast")
    run_id = store.start_run("weekly", f"{llm.model_for(d.tier)}+{llm.model_for(f.tier)}", f"{d.version}+{f.version}",
                             note="wp directions --write")
    report = directions.run_directions(con, run_id, topic_ids=ids)
    store.end_run(run_id, note=json.dumps({"directions": report}))
    print(json.dumps(report, indent=1))
    return 0


def cmd_score(args) -> int:
    """The scoreboard (M3-8): every measure of plan 8.8 by code, per series. Read-only."""
    from . import score
    b = score.board(db.world(), db.user(), series_id=args.series)
    print(json.dumps(b, indent=1) if args.json else score.render(b))
    return 0


def cmd_ask(args) -> int:
    """A question answered from the world model alone (M3-11); stored in user.db, never world.db."""
    from . import ask
    con = db.world()
    out = ask.ask(con, None if args.no_save else db.user(), args.question)
    print(json.dumps(out, indent=1) if args.json else ask.render(out, con))
    return 0


def cmd_alert(args) -> int:
    """M3-12: the content alert the latest successful daily run would send (printed); --send sends it."""
    from . import alerts
    from .daily import notify
    con = db.world()
    after = args.after if args.after is not None else alerts.previous_success(con, alerts.previous_success(con) or None)
    if args.send:
        r = alerts.send(con, after, notify)
    else:
        q = alerts.qualifying(con, after)
        r = {"sent": False, "against": len(q["against"]), "proposals": len(q["proposals"]),
             "text": alerts.message(con, q), "after_run": after}
    print(json.dumps(r, indent=1))
    return 0


def cmd_patterns(args) -> int:
    """Weekly patterns from settled cases (M3-9). A dry run unless --write; --memory T shows what the memory
    arm would read for thread T."""
    from . import llm, patterns, record
    from .store import Store
    con = db.world()
    if args.memory is not None:
        print(record.Memory(con).block(args.memory) or "(empty: nothing resolved in this series and no pattern fits)")
        return 0
    if not args.write:
        patterns.run(con, None, patterns.Config(), dry_run=True, since="" if args.all else None)
        for p in record.active_patterns(con):
            print(record.pattern_line(p))
        return 0
    store = Store(con)
    pp = llm.load_prompt(patterns.PROMPT)
    run_id = store.start_run("weekly", llm.model_for(pp.tier), pp.version, note="wp patterns --write")
    report = patterns.run_patterns(con, run_id)
    store.end_run(run_id, note=json.dumps({"patterns": report}))
    print(json.dumps(report, indent=1))
    return 0


def cmd_correct(args) -> int:
    """Apply one correction under a human run; it is recorded (or resolved) in user.db.corrections."""
    from . import corrections as cx
    from .store import InvariantError
    kw = {"link": lambda: {"event": args.event, "thread": args.thread, "relation": args.relation,
                           "kind": "candidate" if args.candidate else "formal"},
          "unlink": lambda: {"event": args.event, "thread": args.thread, "revise_state": args.revise_state},
          "merge-events": lambda: {"keep": args.keep, "absorb": args.absorb},
          "split-event": lambda: {"event": args.event, "items": [int(x) for x in args.items.split(",")],
                                  "title": args.title, "date": args.date},
          "move-event": lambda: {"event": args.event, "topic": args.topic},
          "status": lambda: {"event": args.event, "status": args.status},
          "reject-thread": lambda: {"thread": args.thread},
          "merge-threads": lambda: {"keep": args.keep, "absorb": args.absorb},
          "rename-thread": lambda: {"thread": args.thread, "title": args.title},
          "resolution": lambda: {"kind": args.kind, "target": args.target, "status": args.status,
                                 "event": args.event}}[args.action]()
    try:
        out = cx.apply(db.world(), db.user(), args.action.replace("-", "_"), correction_id=args.correction,
                       reason=args.reason or "", **kw)
    except (cx.CorrectionError, InvariantError) as e:
        print(f"not applied: {e}", file=sys.stderr)
        return 1
    print(json.dumps(out))
    return 0


def cmd_weekly(args) -> int:
    """Build the weekly review packet: narrative proposals (synth tier) and suggestions for the user."""
    from . import weekly
    r = weekly.run_weekly(db.world())
    c = r["counts"]
    print(f"packet: {r['packet']}")
    print(f"topics triggered {c.get('topics_triggered', 0)}: {c.get('proposals', 0)} proposals,"
          f" {c.get('no_revision', 0)} no revision needed, {c.get('pending', 0)} without a valid reply;"
          f" {r['merges']} possible duplicates, {r['quiet']} quiet threads, {r['alias_clashes']} alias clashes")
    return 0


def cmd_review(args) -> int:
    """List open narrative proposals, or decide one (accept, edit, reject) under a human run."""
    from . import corrections as cx
    from . import weekly
    from .store import InvariantError
    con = db.world()
    if args.decision is None:
        rows = weekly.open_proposals(con)
        for p in rows:
            cur = con.execute("SELECT narrative FROM topic_versions WHERE topic_id = ? AND superseded_at IS NULL",
                              (p["topic_id"],)).fetchone()
            print(f"proposal {p['id']} · {p['topic']} · {p['rationale']}\n  now:      {cur[0] if cur else '-'}"
                  f"\n  proposed: {p['narrative']}\n")
        print(f"{len(rows)} open proposal(s)")
        return 0
    if args.id is None:
        print("give the proposal id", file=sys.stderr)
        return 1
    decision = {"accept": "accepted", "edit": "edited", "reject": "rejected"}[args.decision]
    try:
        out = weekly.decide(con, db.user(), args.id, decision, narrative=args.text, reason=args.reason or "")
    except (cx.CorrectionError, InvariantError) as e:
        print(f"not applied: {e}", file=sys.stderr)
        return 1
    print(json.dumps(out))
    return 0


def cmd_audit(args) -> int:
    """The user's verdicts on samples of what the model built (M2-10). Labels only: nothing is corrected."""
    from . import audit
    con, ucon = db.world(), db.user()
    if args.what == "report":
        print(audit.render(audit.report(con, ucon)))
        return 0
    if args.what == "import":
        if not args.file:
            print("give the sheet file", file=sys.stderr)
            return 1
        r = audit.import_sheet(con, ucon, Path(args.file).read_text())
        print(f"{r['stored']} verdicts stored")
        for prob in r["problems"]:
            print(f"problem: {prob}", file=sys.stderr)
        return 1 if r["problems"] else 0
    items = {"links": lambda: audit.sample_links(con, ucon, args.sample or 50, args.seed),
             "threads": lambda: audit.sample_threads(con, ucon),
             "state": lambda: audit.sample_state(con, ucon, args.sample or 20, args.seed),
             "missed": lambda: audit.sample_missed(con, ucon, args.sample or 30, args.seed)}[args.what]()
    if args.sheet:
        Path(args.sheet).write_text(audit.sheet(con, items))
        print(f"{len(items)} item(s) written to {args.sheet}; fill in the verdicts, then: wp audit import {args.sheet}")
        return 0
    r = audit.ask(con, ucon, items)
    print(f"{r['answered']} verdict(s) stored" + (" (stopped)" if r["stopped"] else ""))
    return 0


def cmd_verify_state(args) -> int:
    """Check every current state point against its sources. Reports only; world.db is only read."""
    import sqlite3
    from collections import Counter

    from . import llm, verify
    world = sqlite3.connect(f"file:{db.WORLD_DB}?mode=ro", uri=True)
    world.row_factory = sqlite3.Row
    out = db.DATA / "eval" / "verify"
    out.mkdir(parents=True, exist_ok=True)
    m = llm.Meter()
    recs = verify.sweep(world, db.world(out / "calls.db"), meter=m)
    path = out / f"sweep-{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(recs, indent=1, ensure_ascii=False))
    for r in recs:
        if r["verdict"] != "supported":
            print(f"T{r['thread']} point {r['point']} (run {r['written_by_run']}) {r['verdict']}: {r['text']}\n    {r['problem']}")
    print(f"{len(recs)} points: {dict(Counter(r['verdict'] for r in recs))}; {m.calls} calls, {m.input_tokens} in /"
          f" {m.output_tokens} out tokens, {m.model_ms / 1000:.0f} model s, ${m.cost_usd:.2f} list price; {path}")
    return 0


def cmd_db(args) -> int:
    """Pull, push or show the shared snapshot of the databases (worldpulse/sync.py)."""
    from . import sync
    try:
        out = {"db-pull": lambda: sync.pull(force=args.force), "db-push": lambda: sync.push(args.note or "", by=args.by),
               "db-status": sync.status}[args.cmd]()
    except sync.SyncError as e:
        print(f"{args.cmd}: {e}", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=1))
    return 0


def cmd_eval_discover(args) -> int:
    """Discovery from nothing on a scratch copy (world.db is only read); scored against the existing threads."""
    from . import evaluate_discover as ed
    r = ed.run(args.db, passes=args.passes, label=args.label or "")
    print(ed.render(r))
    return 0


def cmd_route_eval(args) -> int:
    """Read-only: routing recall on the current thread links, with no model call."""
    import sqlite3

    from . import structure
    con = sqlite3.connect(f"file:{db.WORLD_DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    cfg = structure.Config(**{k: v for k, v in (("floor", args.floor), ("top_k", args.top_k)) if v is not None})
    print(structure.render(structure.routing_eval(con, cfg, cutoff=args.cutoff)))
    return 0


def cmd_bench(args) -> int:
    from . import bench
    try:
        spec = bench.load_configs(args.configs or f"ops/bench/{args.stage}.json", args.stage)
        res = bench.run(spec["stage"], spec["configs"], repeat=args.repeat, estimate=args.estimate,
                        allow_upstream_calls=args.allow_upstream_calls, echo=print, **spec["options"])
    except bench.BenchError as e:
        print(f"bench: {e}", file=sys.stderr)
        return 1
    print(bench.render(res))
    return 0


def cmd_adjudicate(args) -> int:
    import contextlib
    import io
    import tempfile
    from . import adjudicate, evaluate
    from .curation import export_gold
    world = db.world()
    tmp = Path(tempfile.mkdtemp(prefix="wp-gold-")) / "draft.json"
    with contextlib.redirect_stdout(io.StringIO()):
        draft = export_gold(world, tmp)
    replay = db.world(evaluate.EVAL_DIR / "replay.db")
    doc = adjudicate.run(world, replay, draft, Path(args.out))
    print(f"{doc['cases']} cases judged by {doc['made_by']}")
    for op, v in doc["summary"].items():
        print(f"  {op:<16} {json.dumps(v)}")
    print(f"{len(doc['ops'])} corrections written to {args.out}")
    return 0


def cmd_serve(args) -> int:
    import uvicorn
    uvicorn.run("worldpulse.api:app", host=args.host, port=args.port, reload=args.reload)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="wp", description="WorldPulse: an AI-maintained structured world model.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("fetch", help="run fetchers alone and print samples (writes nothing)")
    s.add_argument("keys", nargs="*", help="source keys (default: all)")
    s.add_argument("--since", default="2026-10-28")
    s.set_defaults(fn=cmd_fetch)

    s = sub.add_parser("ingest", help="fetch sources and store raw items idempotently")
    s.add_argument("--since", required=True, help="YYYY-MM-DD")
    s.add_argument("--source", action="append", help="limit to these source keys (repeatable)")
    s.set_defaults(fn=cmd_ingest)

    s = sub.add_parser("check", help="verify every invariant over world.db")
    s.set_defaults(fn=cmd_check)

    s = sub.add_parser("stats", help="counts per domain, topic and thread; source coverage")
    s.set_defaults(fn=cmd_stats)

    s = sub.add_parser("cost", help="model use per day and stage: calls, tokens, seconds, list price (read-only)")
    s.add_argument("--days", type=int, default=14, help="window ending at the last day with calls (default 14)")
    s.add_argument("--since", help="ISO date; overrides --days")
    s.add_argument("--all", action="store_true", help="every day on record")
    s.add_argument("--budget", type=int, help="daily token budget to compare against")
    s.add_argument("--db", help="another database file, e.g. data/eval/replay.db")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_cost)

    s = sub.add_parser("export-items", help="write the compact review files for curation")
    s.add_argument("--since", default="2026-10-28")
    s.add_argument("--until", default=None, help="YYYY-MM-DD inclusive (default: everything)")
    s.add_argument("--out", default="curation")
    s.set_defaults(fn=cmd_export_items)

    s = sub.add_parser("import-curation", help="validate and import a curation file under a backfill run")
    s.add_argument("file")
    s.add_argument("--dry-run", action="store_true", help="import into a temporary copy of world.db and check it")
    s.set_defaults(fn=cmd_import_curation)

    s = sub.add_parser("export-gold", help="write the gold set used to score M1")
    s.add_argument("--out", default="curation/gold_v1.json")
    s.add_argument("--corrections", help="apply a corrections file (from wp adjudicate) on top of the draft")
    s.add_argument("--v2", action="store_true", help="the live period, from corrected and audited rows: curation/gold_v2.json")
    s.set_defaults(fn=cmd_export_gold)

    s = sub.add_parser("adjudicate", help="judge every replay-vs-draft disagreement blind; write gold corrections")
    s.add_argument("--out", default="curation/gold_corrections_v1.json")
    s.set_defaults(fn=cmd_adjudicate)

    s = sub.add_parser("corrections", help="list open corrections from the UI")
    s.add_argument("--all", action="store_true", help="include resolved ones")
    s.set_defaults(fn=cmd_corrections)

    s = sub.add_parser("llm-probe", help="measure model-call overhead per tier and check the cache")
    s.add_argument("--tiers", nargs="*", default=["bulk", "judge", "synth"])
    s.add_argument("--items", type=int, default=30)
    s.set_defaults(fn=cmd_llm_probe)

    def tuning(s):
        s.add_argument("--cap", type=int, help="max items triaged per run")
        s.add_argument("--low", type=float, help="similarity below which reports are different events")
        s.add_argument("--high", type=float, help="similarity at which reports merge in code")
        s.add_argument("--top-k", dest="top_k", type=int)
        s.add_argument("--triage-chunk", dest="triage_chunk", type=int)

    s = sub.add_parser("daily", help="run the pipeline once: ingest, prepare, triage, merge, apply, assign,"
                                     " discover, state, report")
    s.add_argument("--skip-ingest", action="store_true", help="process stored items only")
    s.add_argument("--source", action="append", help="ingest only these source keys (repeatable)")
    s.add_argument("--dry-run", action="store_true", help="run stages 2-5 on a copy and print what would be written")
    tuning(s)
    s.set_defaults(fn=cmd_daily)

    s = sub.add_parser("eval", help="replay the M0 window and score it against the gold set")
    s.add_argument("--gold", help="gold file (default curation/gold_v1.json, else a draft from world.db)")
    tuning(s)
    s.set_defaults(fn=cmd_eval)

    s = sub.add_parser("seed-entities", help="load curation/entities_seed_v1.json and match all items"
                                          " (write your own list; none is distributed)")
    s.set_defaults(fn=cmd_seed_entities)

    s = sub.add_parser("load-subjects", help="load thread subjects and new entities from curation/thread_subjects_v1.json")
    s.add_argument("file", nargs="?")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_load_subjects)

    s = sub.add_parser("rematch-entities", help="recompute item entities with the current matcher (keeps what triage named)")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_rematch_entities)

    s = sub.add_parser("assign", help="assign events to threads; a dry run unless --write (part of wp daily)")
    s.add_argument("--write", action="store_true", help="write judgments and links to world.db")
    s.set_defaults(fn=cmd_assign)

    s = sub.add_parser("eval-assign", help="replay the assign stage on the date split and score it (model calls)")
    s.add_argument("--rescore", help="a saved data/eval/assign/assign-*.json to score again, with no model call")
    s.add_argument("--no-corrections", action="store_true", help="score against the drafted links only")
    s.add_argument("--label")
    s.set_defaults(fn=cmd_eval_assign)

    s = sub.add_parser("discover", help="find new threads among events no thread holds; a dry run unless --write")
    s.add_argument("--write", action="store_true")
    s.set_defaults(fn=cmd_discover)

    s = sub.add_parser("state", help="revise thread state from newly filed events; a dry run unless --write")
    s.add_argument("--write", action="store_true")
    s.set_defaults(fn=cmd_state)

    s = sub.add_parser("claims", help="claims and first probabilities for new unverified events (M3-3);"
                                      " a dry run unless --write; not part of wp daily")
    s.add_argument("--write", action="store_true", help="store them (events first seen in the last 3 days only)")
    s.add_argument("--days", type=float, default=3, help="dry run: events first seen within this many days")
    s.add_argument("--all", action="store_true", help="dry run: every unverified live event with no claim")
    s.add_argument("--events", help="dry run: only these event ids, comma-separated")
    s.set_defaults(fn=cmd_claims)

    s = sub.add_parser("resolve", help="new evidence against open claims and expectations (M3-4); a dry run"
                                       " unless --write; not part of wp daily")
    s.add_argument("--write", action="store_true")
    s.add_argument("--days", type=float, default=3, help="events first seen within this many days are paired")
    s.add_argument("--events", help="only these event ids, comma-separated")
    s.set_defaults(fn=cmd_resolve)

    s = sub.add_parser("expect", help="first expectations with probabilities for active threads that have none"
                                      " (M3-5); a dry run unless --write; not part of wp daily")
    s.add_argument("--write", action="store_true")
    s.set_defaults(fn=cmd_expect)

    s = sub.add_parser("compare", help="surprise marks for new events on threads with open expectations (M3-5);"
                                       " a dry run unless --write; not part of wp daily")
    s.add_argument("--write", action="store_true")
    s.add_argument("--replay", metavar="DATE", help="seed from the state as of DATE and mark the events after it;"
                                                    " writes nothing")
    s.add_argument("--until", metavar="DATE", help="replay: last first-seen time to include")
    s.set_defaults(fn=cmd_compare)

    s = sub.add_parser("deep", help="the deep path: surprises, likely claims and multi-thread events rewrite state"
                                    " and account for expectations (M3-6); a dry run unless --write; not part of wp daily")
    s.add_argument("--write", action="store_true")
    s.set_defaults(fn=cmd_deep)
    s = sub.add_parser("markets", help="prediction-market questions on the threads' subjects: blind probability,"
                                       " then the price, a review when far apart, resolution by the market (M3-7);"
                                       " a dry run unless --write")
    s.add_argument("--write", action="store_true")
    s.set_defaults(fn=cmd_markets)
    s = sub.add_parser("directions", help="weekly: directions forming across a topic's threads, with probabilities"
                                          " (M3-7); a dry run unless --write")
    s.add_argument("--write", action="store_true")
    s.add_argument("--topics", help="comma-separated topic ids (dry runs and writes alike)")
    s.set_defaults(fn=cmd_directions)

    s = sub.add_parser("correct", help="apply a correction to the structure under a human run (M2-7)")
    cs = s.add_subparsers(dest="action", required=True)

    def corr(name, help_):
        c = cs.add_parser(name, help=help_)
        c.add_argument("--correction", type=int, help="the flagged correction (user.db) this resolves")
        c.add_argument("--reason", help="why; kept in the change log")
        c.set_defaults(fn=cmd_correct)
        return c
    c = corr("link", "link an event to a thread (formal unless --candidate)")
    c.add_argument("event", type=int); c.add_argument("thread", type=int)
    c.add_argument("--relation", choices=["company", "product", "research_line", "policy_process"])
    c.add_argument("--candidate", action="store_true")
    c = corr("unlink", "remove an event from a thread")
    c.add_argument("event", type=int); c.add_argument("thread", type=int)
    c.add_argument("--revise-state", action="store_true", help="first write a state version that no longer cites it")
    c = corr("merge-events", "fold event ABSORB into event KEEP")
    c.add_argument("keep", type=int); c.add_argument("absorb", type=int)
    c = corr("split-event", "move some of an event's source items into a new event")
    c.add_argument("event", type=int); c.add_argument("--items", required=True, help="raw item ids, comma-separated")
    c.add_argument("--title", required=True)
    c.add_argument("--date", help="when the new event happened (default: the original event's date)")
    c = corr("move-event", "change an event's home topic (unlink it from its thread first)")
    c.add_argument("event", type=int); c.add_argument("--topic", type=int, required=True)
    c = corr("status", "set an event's status")
    c.add_argument("event", type=int); c.add_argument("status", choices=["verified", "unverified", "denied", "stale"])
    c = corr("reject-thread", "the thread is wrong; its events are released")
    c.add_argument("thread", type=int)
    c = corr("merge-threads", "fold thread ABSORB into thread KEEP (same topic)")
    c.add_argument("keep", type=int); c.add_argument("absorb", type=int)
    c = corr("rename-thread", "correct a thread's title")
    c.add_argument("thread", type=int); c.add_argument("title")
    c = corr("resolution", "set what became of a claim or expectation (M3-4)")
    c.add_argument("kind", choices=["claim", "expectation", "prediction"]); c.add_argument("target", type=int)
    c.add_argument("status", choices=["open", "confirmed", "denied", "closed", "met", "missed", "withdrawn", "expired",
                                      "true", "false", "void"])
    c.add_argument("--event", type=int, help="the event that settles it (required for confirmed, denied, met, withdrawn)")

    s = sub.add_parser("weekly", help="build the weekly review packet (narrative proposals by the synth tier)")
    s.set_defaults(fn=cmd_weekly)

    s = sub.add_parser("review", help="list open narrative proposals, or accept / edit / reject one")
    s.add_argument("decision", nargs="?", choices=["accept", "edit", "reject"])
    s.add_argument("id", nargs="?", type=int)
    s.add_argument("text", nargs="?", help="the edited narrative (edit only)")
    s.add_argument("--reason")
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("audit", help="your verdicts on samples of the model's work (M2-10)")
    s.add_argument("what", choices=["links", "threads", "state", "missed", "import", "report"])
    s.add_argument("file", nargs="?", help="the filled sheet (import)")
    s.add_argument("--sample", type=int, help="how many (default 50 links, 20 state versions, 30 missed items)")
    s.add_argument("--seed", type=int)
    s.add_argument("--sheet", metavar="FILE", help="write a fill-in sheet instead of asking in the terminal")
    s.set_defaults(fn=cmd_audit)

    s = sub.add_parser("ask", help="answer a question from the world model alone, sources and reading kept apart;"
                                   " stored in user.db (M3-11)")
    s.add_argument("question")
    s.add_argument("--json", action="store_true")
    s.add_argument("--no-save", action="store_true", help="answer without storing the question in user.db")
    s.set_defaults(fn=cmd_ask)

    s = sub.add_parser("alert", help="the content alert (M3-12) for what runs after the previous successful daily"
                                     " run wrote: marks against expectation, waiting narrative proposals; prints it"
                                     " unless --send")
    s.add_argument("--after", type=int, metavar="RUN", help="count what runs after this one wrote")
    s.add_argument("--send", action="store_true", help="send the macOS notification")
    s.set_defaults(fn=cmd_alert)

    s = sub.add_parser("patterns", help="weekly: patterns from settled cases, their evidence and retirement (M3-9);"
                                        " a dry run unless --write")
    s.add_argument("--write", action="store_true")
    s.add_argument("--all", action="store_true", help="dry run over every settled case, not only those since the last run")
    s.add_argument("--memory", type=int, metavar="THREAD", help="print the memory arm's record and patterns for a thread")
    s.set_defaults(fn=cmd_patterns)

    s = sub.add_parser("score", help="the scoreboard: calibration, Brier against baselines, projection hits, surprise"
                                     " share, lead time, misses, connection accuracy (M3-8); read-only")
    s.add_argument("--series", type=int)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_score)

    s = sub.add_parser("verify-state", help="check every current state point against its sources (report only; model calls)")
    s.set_defaults(fn=cmd_verify_state)

    s = sub.add_parser("db-pull", help="take the latest shared snapshot of the databases (data branch)")
    s.add_argument("--force", action="store_true", help="replace local changes that were never pushed")
    s.set_defaults(fn=cmd_db)
    s = sub.add_parser("db-push", help="put the databases back as a new shared snapshot")
    s.add_argument("--note")
    s.add_argument("--by", help="who is pushing (default: this machine's name)")
    s.set_defaults(fn=cmd_db)
    s = sub.add_parser("db-status", help="local and shared snapshot: which is newer, whether local changed")
    s.set_defaults(fn=cmd_db)

    s = sub.add_parser("eval-discover", help="discovery from nothing on a scratch copy, scored against the threads (model calls)")
    s.add_argument("--db", help="world database to read (default data/world.db)")
    s.add_argument("--passes", type=int, default=3)
    s.add_argument("--label")
    s.set_defaults(fn=cmd_eval_discover)

    s = sub.add_parser("route-eval", help="routing recall: is an event's thread among its candidates? (read-only, no model)")
    s.add_argument("--floor", type=float)
    s.add_argument("--top-k", type=int, dest="top_k")
    s.add_argument("--cutoff", default="2026-11-05", help="date split: threads as of this day")
    s.set_defaults(fn=cmd_route_eval)

    s = sub.add_parser("bench", help="run one stage under several model settings on the gold set; quality against cost")
    s.add_argument("stage", help="triage | merge")
    s.add_argument("--configs", help="configs file (default ops/bench/<stage>.json)")
    s.add_argument("--repeat", type=int, default=1, help="baseline runs; 2 or more measures the noise floor")
    s.add_argument("--estimate", action="store_true", help="count what would be called, from the cache only; no model calls")
    s.add_argument("--allow-upstream-calls", action="store_true")
    s.set_defaults(fn=cmd_bench)

    s = sub.add_parser("serve", help="serve the API and the built web app")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8420)
    s.add_argument("--reload", action="store_true")
    s.set_defaults(fn=cmd_serve)

    args = p.parse_args(argv)
    from . import llm
    try:
        return args.fn(args)
    except llm.BackendStopped as e:
        what = "sign in with `claude auth login`" if isinstance(e, llm.NotSignedIn) else "wait for the limit to reset"
        print(f"stopped: {e}. Answers so far are cached; {what}, then run the same command again.", file=sys.stderr)
        return 3 or 0


if __name__ == "__main__":
    sys.exit(main())
