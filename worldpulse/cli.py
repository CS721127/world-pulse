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
    widths = {c: max(len(c), *(len(str(r.get(c) if r.get(c) is not None else "")) for r in rows)) for c in cols}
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
    from .curation import export_gold
    export_gold(db.world(), Path(args.out))
    return 0


def cmd_corrections(args) -> int:
    con = db.user()
    rows = con.execute("SELECT * FROM corrections WHERE (? OR resolved_at IS NULL) ORDER BY id",
                       (int(args.all),)).fetchall()
    for r in rows:
        print(json.dumps(dict(r), ensure_ascii=False))
    print(f"{len(rows)} correction(s)")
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
    s.set_defaults(fn=cmd_export_gold)

    s = sub.add_parser("corrections", help="list open corrections from the UI")
    s.add_argument("--all", action="store_true", help="include resolved ones")
    s.set_defaults(fn=cmd_corrections)

    s = sub.add_parser("serve", help="serve the API and the built web app")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8420)
    s.add_argument("--reload", action="store_true")
    s.set_defaults(fn=cmd_serve)

    args = p.parse_args(argv)
    return args.fn(args) or 0


if __name__ == "__main__":
    sys.exit(main())
