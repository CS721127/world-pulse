"""M0 curation: the code half of the funnel, the importer, and the gold-set export.

export_items   drop exact duplicates, group near-duplicates, write a compact review file
import_curation validate a curation JSON file in full, then write it through store.py
export_gold    the gold set that M1 is scored against
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import tempfile
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from . import db
from .sources import BY_KEY, DOMAINS
from .store import EVENT_STATUSES, FORMAL_RELATIONS, SOURCE_ROLES, Store, check

STOP = set("""a an the and or of to in on for with by at from as is are was were be been it its this that these
those new how why what who will can into over after about vs via than more most up out not no your you we our
their they he she his her says said report reports""".split())


# ---------------------------------------------------------------- helpers --
def norm_url(url: str) -> str:
    parts = urlsplit(url.strip())
    host = parts.netloc.lower().removeprefix("www.")
    path = parts.path.rstrip("/")
    query = "&".join(q for q in parts.query.split("&") if q and not q.lower().startswith(("utm_", "ref=", "src=")))
    return urlunsplit(("https", host, path, query, ""))


def norm_title(title: str) -> str:
    t = unicodedata.normalize("NFKD", title).lower()
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def tokens(title: str) -> set[str]:
    return {w for w in norm_title(title).split() if len(w) > 1 and w not in STOP}


def _date(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


class _UF:
    def __init__(self):
        self.p: dict[int, int] = {}

    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


def window_items(con: sqlite3.Connection, since: datetime, until: str | None) -> list[sqlite3.Row]:
    end = f"{until}T23:59:59Z" if until else "9999"
    return con.execute(
        "SELECT r.id, r.url, r.title, r.summary, r.published_at, r.extra, s.key source, s.tier, s.domain_hint"
        " FROM raw_items r JOIN sources s ON s.id = r.source_id"
        " WHERE (r.published_at >= ? OR r.published_at IS NULL) AND (r.published_at <= ? OR r.published_at IS NULL)"
        " ORDER BY r.published_at, r.id",
        (since.strftime("%Y-%m-%dT00:00:00Z"), end)).fetchall()


def exact_duplicates(rows) -> dict[int, int]:
    """Map duplicate id -> kept id (same normalised URL, or same normalised title)."""
    keep_by_url: dict[str, int] = {}
    keep_by_title: dict[str, int] = {}
    dup: dict[int, int] = {}
    tier_rank = {"official": 0, "filing": 0, "journal": 1, "media": 2, "aggregator": 3, "community": 4}
    for r in sorted(rows, key=lambda r: (tier_rank.get(r["tier"], 5), r["published_at"] or "", r["id"])):
        u, t = norm_url(r["url"]), norm_title(r["title"])
        kept = keep_by_url.get(u) or (keep_by_title.get(t) if len(t) > 15 else None)
        if kept:
            dup[r["id"]] = kept
        else:
            keep_by_url[u] = r["id"]
            keep_by_title.setdefault(t, r["id"])
    return dup


def near_duplicate_clusters(rows, threshold: float = 0.25, days: int = 4) -> dict[int, int]:
    """Union items whose title tokens overlap (Jaccard) above threshold within `days`."""
    toks = {r["id"]: tokens(r["title"]) for r in rows}
    when = {r["id"]: _date(r["published_at"]) for r in rows}
    index: dict[str, list[int]] = defaultdict(list)
    for rid, ts in toks.items():
        for t in ts:
            index[t].append(rid)
    uf = _UF()
    for rid, ts in toks.items():
        if len(ts) < 3:
            continue
        seen: dict[int, int] = defaultdict(int)
        for t in ts:
            if len(index[t]) > 150:  # too common to be evidence
                continue
            for other in index[t]:
                if other > rid:
                    seen[other] += 1
        for other, shared in seen.items():
            if shared < 2:
                continue
            j = shared / len(ts | toks[other])
            a, b = when[rid], when[other]
            if j >= threshold and (a is None or b is None or abs(a - b) <= timedelta(days=days)):
                uf.union(rid, other)
    return {rid: uf.find(rid) for rid in toks}


def _signal(r) -> str:
    extra = json.loads(r["extra"] or "{}")
    for k, label in (("points", "pts"), ("upvotes", "up")):
        if extra.get(k) is not None:
            return f" [{extra[k]}{label}]"
    return ""


# ------------------------------------------------------------ export-items --
def export_items(con: sqlite3.Connection, out: Path, since: datetime, until: str | None) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    rows = window_items(con, since, until)
    dup = exact_duplicates(rows)
    kept = [r for r in rows if r["id"] not in dup]
    cluster = near_duplicate_clusters(kept)
    by_id = {r["id"]: r for r in rows}

    groups: dict[int, list] = defaultdict(list)
    for r in kept:
        groups[cluster[r["id"]]].append(r)

    def domain_of(members):
        votes = defaultdict(int)
        for m in members:
            votes[m["domain_hint"] or "General"] += 1
        return max(votes, key=lambda d: (votes[d], -DOMAINS.index(d) if d in DOMAINS else -9))

    by_domain: dict[str, list] = defaultdict(list)
    for members in groups.values():
        members.sort(key=lambda r: (r["published_at"] or "", r["id"]))
        by_domain[domain_of(members)].append(members)

    dups_of: dict[int, list[int]] = defaultdict(list)
    for d, k in dup.items():
        dups_of[k].append(d)

    lines = [
        f"# WorldPulse review file — items {since.date()} .. {until or 'latest'}",
        "# One line per item: id | source | date | title [signal] (+N exact duplicates).",
        "# Lines indented under a '*' line are near-duplicates grouped by title overlap (a hint, not a decision).",
        "# Summaries: review_summaries.jsonl, looked up by id only when a title is ambiguous.",
        "",
    ]
    n_lines = 0
    for dom in DOMAINS:
        clusters = sorted(by_domain.get(dom, []), key=lambda m: (m[0]["published_at"] or "", m[0]["id"]))
        lines.append(f"## {dom}  ({sum(len(c) for c in clusters)} items, {len(clusters)} groups)")
        for members in clusters:
            for i, r in enumerate(members):
                prefix = "  " if i else ("* " if len(members) > 1 else "")
                extra = f" (+{len(dups_of[r['id']])} dup)" if dups_of.get(r["id"]) else ""
                lines.append(f"{prefix}{r['id']} | {r['source']} | {(r['published_at'] or '?')[:10]} | "
                             f"{r['title']}{_signal(r)}{extra}")
                n_lines += 1
        lines.append("")
    (out / "review_items.txt").write_text("\n".join(lines))

    with (out / "review_summaries.jsonl").open("w") as f:
        for r in kept:
            if r["summary"]:
                f.write(json.dumps({"id": r["id"], "summary": r["summary"]}, ensure_ascii=False) + "\n")
    (out / "review_duplicates.json").write_text(json.dumps({str(k): v for k, v in dups_of.items()}, indent=0))

    stats = {"items_in": len(rows), "exact_duplicates": len(dup), "lines_out": n_lines,
             "groups": len(groups), "multi_item_groups": sum(1 for g in groups.values() if len(g) > 1)}
    print(f"{stats['items_in']} items in window; {stats['exact_duplicates']} exact duplicates dropped;"
          f" {stats['lines_out']} lines written in {stats['groups']} groups"
          f" ({stats['multi_item_groups']} with near-duplicates).")
    print(f"wrote {out / 'review_items.txt'}, review_summaries.jsonl, review_duplicates.json")
    _ = by_id
    return stats


# --------------------------------------------------------- import-curation --
class CurationError(ValueError):
    pass


def _iso_day(text: str) -> str:
    if len(text) == 10:
        datetime.strptime(text, "%Y-%m-%d")
        return f"{text}T00:00:00Z"
    datetime.fromisoformat(text.replace("Z", "+00:00"))
    return text


def validate(con: sqlite3.Connection, doc: dict) -> list[str]:
    """Check the whole file before anything is written. Returns every problem found."""
    p: list[str] = []
    run = doc.get("run") or {}
    if not run.get("model") or not run.get("prompt_version"):
        p.append("run.model and run.prompt_version are required")
    if not (doc.get("window") or {}).get("from") or not (doc.get("window") or {}).get("to"):
        p.append("window.from and window.to are required")
    names = [d.get("name") for d in doc.get("domains", [])]
    for n in names:
        if n not in DOMAINS:
            p.append(f"unknown domain {n!r}")
    for n in DOMAINS:
        if n not in names:
            p.append(f"domain {n!r} is missing")

    used_in_db = {r[0] for r in con.execute("SELECT raw_item_id FROM event_sources")}
    exists = {r[0] for r in con.execute("SELECT id FROM raw_items")}
    seen_items: dict[int, str] = {}

    def check_event(e, where):
        if e.get("status") not in EVENT_STATUSES:
            p.append(f"{where}: status must be one of {sorted(EVENT_STATUSES)}")
        if e.get("date"):
            try:
                _iso_day(e["date"])
            except ValueError:
                p.append(f"{where}: bad date {e['date']!r}")
        items = e.get("items") or []
        if not items:
            p.append(f"{where}: an event needs at least one item")
        if e.get("link", "formal") not in ("formal", "candidate"):
            p.append(f"{where}: link must be formal or candidate")
        prev = e.get("status")
        for ch in e.get("later") or []:
            if ch.get("status") not in EVENT_STATUSES or ch.get("status") == prev:
                p.append(f"{where}: later status change must move to a different valid status")
            if not ch.get("reason"):
                p.append(f"{where}: later status change needs a reason")
            try:
                if _iso_day(ch.get("date", "")) < _iso_day(e.get("date") or "0000-01-01"):
                    p.append(f"{where}: later status change predates the event")
            except ValueError:
                p.append(f"{where}: later status change has a bad date")
            prev = ch.get("status")
        for it in items:
            iid, role = it.get("id"), it.get("role", "report")
            if role not in SOURCE_ROLES:
                p.append(f"{where}: item {iid} has unknown role {role!r}")
            if iid not in exists:
                p.append(f"{where}: raw item {iid} does not exist")
            elif iid in used_in_db:
                p.append(f"{where}: raw item {iid} already backs an event in the database")
            elif iid in seen_items:
                p.append(f"{where}: raw item {iid} is also used by {seen_items[iid]}")
            else:
                seen_items[iid] = where
        if not e.get("title") and not any(it.get("role") == "origin" for it in items) and len(items) > 1:
            p.append(f"{where}: no title and no origin item to take it from")

    for d in doc.get("domains", []):
        topic_names = set()
        for t in d.get("topics", []):
            tw = f"{d.get('name')} / {t.get('name')}"
            if not t.get("name"):
                p.append(f"{d.get('name')}: a topic has no name")
            if t.get("name") in topic_names:
                p.append(f"{tw}: duplicate topic name")
            topic_names.add(t.get("name"))
            if not (t.get("narrative") or "").strip():
                p.append(f"{tw}: narrative is required")
            for i, e in enumerate(t.get("events", []), 1):
                check_event(e, f"{tw} / unattached event {i}")
            for th in t.get("threads", []):
                hw = f"{tw} / thread {th.get('title')!r}"
                evs = th.get("events", [])
                if len(evs) < 2:
                    p.append(f"{hw}: a thread needs at least two events")
                if th.get("relation", "company") not in FORMAL_RELATIONS:
                    p.append(f"{hw}: relation must be one of {sorted(FORMAL_RELATIONS)}")
                for i, e in enumerate(evs, 1):
                    check_event(e, f"{hw} / event {i}")
                sp = th.get("state_points") or []
                if not 2 <= len(sp) <= 5:
                    p.append(f"{hw}: {len(sp)} state points (expected 2 to 5)")
                for j, point in enumerate(sp, 1):
                    refs = [int(x) for x in re.findall(r"\[(\d+)\]", point)]
                    if not refs:
                        p.append(f"{hw}: state point {j} cites no event")
                    for ref in refs:
                        if not 1 <= ref <= len(evs):
                            p.append(f"{hw}: state point {j} cites [{ref}] but the thread has {len(evs)} events")
                if re.search(r"\[#\d+\]", " ".join(sp)):
                    p.append(f"{hw}: use [n] (1-based event position), not [#id], in the curation file")
                en = th.get("expected_next") or []
                if not 1 <= len(en) <= 3:
                    p.append(f"{hw}: {len(en)} expected_next statements (expected 1 to 3)")
                if not th.get("drivers"):
                    p.append(f"{hw}: drivers are required")
    return p


def import_curation(con: sqlite3.Connection, path: Path, *, dry_run: bool = False) -> dict:
    doc = json.loads(path.read_text())
    problems = validate(con, doc)
    if problems:
        raise CurationError(f"{len(problems)} problem(s) in {path}, nothing written:\n  " + "\n  ".join(problems))
    if dry_run:
        tmp = Path(tempfile.mkdtemp()) / "world.db"
        con.execute("PRAGMA wal_checkpoint(FULL)")
        shutil.copy(db.WORLD_DB, tmp)
        con = db.world(tmp)
        print(f"dry run: importing into a copy at {tmp}")

    s = Store(con)
    items_by_id = {r["id"]: r for r in con.execute("SELECT id, title, published_at FROM raw_items")}
    dups = {}
    dup_file = path.parent / "review_duplicates.json"
    if dup_file.exists():
        dups = {int(k): v for k, v in json.loads(dup_file.read_text()).items()}
    listed = {it["id"] for d in doc["domains"] for t in d.get("topics", [])
              for e in t.get("events", []) + [e for th in t.get("threads", []) for e in th.get("events", [])]
              for it in e["items"]}
    used = {r[0] for r in con.execute("SELECT raw_item_id FROM event_sources")} | listed

    run = s.start_run("backfill", doc["run"]["model"], doc["run"]["prompt_version"],
                      note=f"M0 curation {doc['window']['from']}..{doc['window']['to']} from {path.name}")
    counts = defaultdict(int)

    def event_args(e):
        items = [(it["id"], it.get("role", "report")) for it in e["items"]]
        # Exact duplicates found by export-items (same URL or title) are the same report: attach as relays.
        for iid, _ in list(items):
            for d in dups.get(iid, []):
                if d not in used:
                    items.append((d, "relay"))
                    used.add(d)
                    counts["duplicates_attached"] += 1
        origin = next((i for i, r in items if r == "origin"), items[0][0])
        title = e.get("title") or items_by_id[origin]["title"]
        dates = sorted(items_by_id[i]["published_at"] for i, _ in items if items_by_id[i]["published_at"])
        occurred = _iso_day(e["date"]) if e.get("date") else (dates[0] if dates else doc["window"]["from"])
        return items, title, occurred

    def later_changes(eid, e):
        # A rumour confirmed (or denied) inside the window: replayed at its own date so
        # the change log shows it, e.g. "1 rumour confirmed".
        for ch in e.get("later") or []:
            s.set_event_status(run, eid, ch["status"], ch["reason"], at=_iso_day(ch["date"]))
            counts["status_changes"] += 1

    with s.tx():
        existing_domains = {r["name"]: r["id"] for r in con.execute("SELECT id, name FROM domains")}
        for dpos, d in enumerate(doc["domains"]):
            dom_id = existing_domains.get(d["name"]) or s.add_domain(d["name"], DOMAINS.index(d["name"]))
            for tpos, t in enumerate(d.get("topics", [])):
                row = con.execute("SELECT id FROM topics WHERE domain_id = ? AND name = ?",
                                  (dom_id, t["name"])).fetchone()
                topic_id = row["id"] if row else s.add_topic(run, dom_id, t["name"], tpos,
                                                             at=_iso_day(doc["window"]["from"]))
                s.set_topic_narrative(run, topic_id, t["narrative"], rationale=t.get("rationale"),
                                      at=_iso_day(doc["window"]["to"]))
                counts["topics"] += 1
                for th in t.get("threads", []):
                    prepared = [(e, *event_args(e)) for e in th["events"]]
                    first = min(occ for _, _, _, occ in prepared)
                    thread_id = s.add_thread(run, topic_id, th["title"], at=first)
                    counts["threads"] += 1
                    ids = []
                    for e, items, title, occurred in prepared:
                        kind = e.get("link", "formal")
                        ids.append(s.add_event(
                            run, topic_id, title, occurred, e["status"], items, summary=e.get("summary"),
                            is_backfill=True, thread_id=thread_id, link_kind=kind,
                            relation=th.get("relation", "company") if kind == "formal" else None,
                            link_rationale=e.get("link_rationale")))
                        later_changes(ids[-1], e)
                        counts["events"] += 1
                    rewrite = lambda txt: re.sub(r"\[(\d+)\]", lambda m: f"[#{ids[int(m.group(1)) - 1]}]", txt)  # noqa: E731
                    s.set_thread_state(run, thread_id, [rewrite(x) for x in th["state_points"]],
                                       [rewrite(x) for x in th["drivers"]],
                                       [rewrite(x) for x in th["expected_next"]],
                                       rationale=th.get("rationale"))
                for e in t.get("events", []):
                    items, title, occurred = event_args(e)
                    eid = s.add_event(run, topic_id, title, occurred, e["status"], items, summary=e.get("summary"),
                                      is_backfill=True)
                    later_changes(eid, e)
                    counts["events"] += 1
                    counts["unattached"] += 1
    s.end_run(run)
    violations = check(con)
    print(f"run {run}: {counts['topics']} topics, {counts['threads']} threads, {counts['events']} events"
          f" ({counts['unattached']} unattached), {counts['status_changes']} later status changes,"
          f" {counts['duplicates_attached']} exact duplicates attached as relays.")
    print(f"wp check: {len(violations)} violation(s)")
    for v in violations[:20]:
        print("  ", v)
    return dict(counts, run=run, violations=len(violations))


# ------------------------------------------------------------- export-gold --
def export_gold(con: sqlite3.Connection, out: Path, corrections: Path | None = None) -> dict:
    runs = con.execute("SELECT * FROM runs WHERE kind = 'backfill' ORDER BY id").fetchall()
    if not runs:
        raise SystemExit("no backfill run to export")
    note = runs[0]["note"] or ""
    m = re.search(r"(\d{4}-\d{2}-\d{2})\.\.(\d{4}-\d{2}-\d{2})", note)
    w_from, w_to = (m.group(1), m.group(2)) if m else ("2026-10-28", None)

    events = con.execute(
        "SELECT e.*, t.name topic, d.name domain FROM events e JOIN topics t ON t.id = e.topic_id"
        " JOIN domains d ON d.id = t.domain_id WHERE e.is_backfill = 1 ORDER BY e.occurred_at, e.id").fetchall()
    links = {r["event_id"]: r for r in con.execute(
        "SELECT l.event_id, l.thread_id, l.kind, th.title FROM event_threads l JOIN threads th ON th.id = l.thread_id"
        " WHERE l.invalidated_at IS NULL AND th.status != 'rejected' ORDER BY l.kind DESC")}
    # The gold set is frozen to what the backfill saw: items fetched before the first
    # backfill run started, and backfill events only (later daily runs may extend them).
    cutoff = runs[0]["started_at"]
    rows = [r for r in window_items(con, datetime.fromisoformat(w_from), None)
            if con.execute("SELECT fetched_at FROM raw_items WHERE id = ?", (r["id"],)).fetchone()[0] <= cutoff]
    in_window = {r["id"] for r in rows}
    sources = defaultdict(list)
    item_event = {}
    for r in con.execute("SELECT es.event_id, es.raw_item_id, es.role FROM event_sources es"
                         " JOIN events e ON e.id = es.event_id WHERE e.is_backfill = 1"):
        if r["raw_item_id"] not in in_window:
            continue
        sources[r["event_id"]].append({"id": r["raw_item_id"], "role": r["role"]})
        item_event[r["raw_item_id"]] = r["event_id"]

    gold = {
        "version": "gold_v1",
        "exported_at": db.now(),
        "window": {"from": w_from, "to": w_to},
        "note": "Drafted by a model (backfill run) and corrected by the user. Agreement with it is somewhat"
                " flattering to a model-based pipeline.",
        "corrections_applied": con.execute("SELECT COUNT(*) FROM runs WHERE kind = 'human'").fetchone()[0],
        "raw_items": [{"id": r["id"], "source": r["source"], "event_id": item_event.get(r["id"])} for r in rows],
        "events": [{
            "id": e["id"], "title": e["title"], "date": e["occurred_at"][:10], "domain": e["domain"],
            "topic": e["topic"], "status": e["status"],
            "thread_id": links[e["id"]]["thread_id"] if e["id"] in links else None,
            "thread": links[e["id"]]["title"] if e["id"] in links else None,
            "link": links[e["id"]]["kind"] if e["id"] in links else None,
            "items": sources[e["id"]],
        } for e in events],
        "threads": [dict(r) for r in con.execute(
            "SELECT th.id, th.title, th.status, t.name topic FROM threads th JOIN topics t ON t.id = th.topic_id"
            " ORDER BY th.id")],
    }
    if corrections is not None:
        from .adjudicate import apply_corrections
        human = gold["corrections_applied"]
        gold = apply_corrections(gold, json.loads(Path(corrections).read_text()), exact_duplicates(rows))
        gold["note"] = ("Drafted by a model (backfill run), then corrected by blind model adjudication of the"
                        " places where a pipeline replay disagreed with the draft. Not reviewed by the user"
                        f" ({human} human correction runs). Agreement with it flatters a model-based pipeline,"
                        " more so than the draft did.")
        gold["human_reviewed"] = False
    else:
        gold["version"] = "gold_v0_draft" if not gold["corrections_applied"] else gold["version"]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(gold, indent=1, ensure_ascii=False))
    in_event = sum(1 for r in gold["raw_items"] if r["event_id"])
    print(f"wrote {out}: {len(gold['raw_items'])} raw items ({in_event} in events), {len(gold['events'])} events,"
          f" {len(gold['threads'])} threads")
    return gold
