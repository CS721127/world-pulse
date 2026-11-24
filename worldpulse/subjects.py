"""Load thread subjects (M2-2): curation/thread_subjects_v1.json into world.db.

The file is model-proposed curation, not a human confirmation, so it is written under
one backfill run recording the proposing model and the file's version. load() checks
the whole file first and reports every problem at once; it writes nothing unless the
file is clean. It then adds the file's new entities, applies the seed's alias fixes
(entities.seed_alias_changes: the alias notes that are alias edits live in the seed,
so replays get them too), and sets each thread's subjects and participants. Loading
the same file again changes nothing and starts no run.

Each thread's routing_note, with its relation, is loaded as the thread's scope note
(Store.set_thread_scope, thread_scopes): a new version only when the text or the
relation differs from the current note. The assign prompt reads it on the card.
Not loaded: confidence and membership_doubts (for the user). No event is linked or moved.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from . import entities
from .db import ROOT
from .store import ENTITY_KINDS, FORMAL_RELATIONS, Store

SUBJECTS = ROOT / "curation" / "thread_subjects_v1.json"
MODEL = "claude-opus-5-5"
PROMPT_VERSION = "thread-subjects-v1"
# A new 'institution' that is the subject of a thread about a process or a research
# line is a process (the file's kind_note; decision by the manager, 2026-11-16).
PROCESS_RELATIONS = {"policy_process", "research_line"}


def _plan(con: sqlite3.Connection, doc: dict, seed_path: Path) -> tuple[dict, list[str]]:
    p: list[str] = []
    if not isinstance(doc, dict) or not isinstance(doc.get("threads"), list) \
            or not isinstance(doc.get("new_entities", []), list):
        return {}, ["the file needs a 'threads' list and a 'new_entities' list"]
    db_ent = {r["name"]: r for r in con.execute("SELECT * FROM entities")}
    by_id = {r["id"]: r for r in db_ent.values()}
    threads = {r["id"]: r for r in con.execute("SELECT * FROM threads")}

    # Which new entities are subjects of process threads.
    process_subjects = set()
    for t in doc["threads"]:
        if isinstance(t, dict) and t.get("relation") in PROCESS_RELATIONS:
            process_subjects |= {s.get("entity") for s in t.get("subjects") or [] if isinstance(s, dict)}

    new, alias_edits = {}, dict(entities.seed_alias_changes(con, seed_path))
    for i, e in enumerate(doc.get("new_entities", [])):
        name = (e.get("name") or "").strip() if isinstance(e, dict) else ""
        if not name:
            p.append(f"new_entities[{i}] has no name")
            continue
        if name in new:
            p.append(f"new entity {name!r} is listed twice")
            continue
        kind = e.get("kind")
        if kind == "institution" and name in process_subjects:
            kind = "process"
        if kind not in ENTITY_KINDS:
            p.append(f"new entity {name!r} has unknown kind {kind!r}")
        aliases = e.get("aliases") or []
        if not isinstance(aliases, list) or not all(isinstance(a, str) and a.strip() for a in aliases):
            p.append(f"new entity {name!r}: aliases must be a list of non-empty strings")
            continue
        new[name] = {"kind": kind, "aliases": [a.strip() for a in aliases]}
        row = db_ent.get(name)
        if row is not None:
            if row["kind"] != kind:
                p.append(f"new entity {name!r} exists already as a {row['kind']}, the file says {kind}")
            want = sorted(set(json.loads(row["aliases"])) | set(new[name]["aliases"]))
            if want != sorted(json.loads(row["aliases"])):
                alias_edits[row["id"]] = want

    # Alias clashes: one alias form may belong to one entity only.
    owner: dict[str, str] = {}
    for name, row in db_ent.items():
        als = alias_edits.get(row["id"], json.loads(row["aliases"]))
        for a in als:
            owner.setdefault(entities.alias_key(a), name)
    for name, e in new.items():
        if name in db_ent:
            continue
        for a in set(e["aliases"]) | {name}:
            k = entities.alias_key(a)
            if owner.get(k, name) != name:
                p.append(f"alias {a!r} of new entity {name!r} already belongs to {owner[k]!r}")
            owner.setdefault(k, name)

    def resolve(ref, where) -> str | None:
        if not isinstance(ref, dict) or not (ref.get("entity") or "").strip():
            p.append(f"{where}: an entity reference needs a name")
            return None
        name, eid = ref["entity"].strip(), ref.get("entity_id")
        if eid is not None:
            if eid not in by_id:
                p.append(f"{where}: entity {eid} ({name!r}) does not exist")
                return None
            if by_id[eid]["name"] != name:
                p.append(f"{where}: entity {eid} is {by_id[eid]['name']!r}, not {name!r}")
                return None
            return name
        if name not in new and name not in db_ent:
            p.append(f"{where}: {name!r} has no entity_id and is not among new_entities")
            return None
        return name

    plan_threads, seen = {}, set()
    for i, t in enumerate(doc["threads"]):
        tid = t.get("thread_id") if isinstance(t, dict) else None
        where = f"thread {tid}" if tid is not None else f"threads[{i}]"
        if not isinstance(tid, int) or tid not in threads:
            p.append(f"{where} does not exist")
            continue
        if tid in seen:
            p.append(f"{where} is listed twice")
            continue
        seen.add(tid)
        th = threads[tid]
        if th["merged_into"] is not None:
            p.append(f"{where} was merged into thread {th['merged_into']}")
        if t.get("title") != th["title"]:
            p.append(f"{where}: title {t.get('title')!r} differs from the stored {th['title']!r}")
        if t.get("relation") not in FORMAL_RELATIONS:
            p.append(f"{where}: unknown relation {t.get('relation')!r}")
        subj = [resolve(s, f"{where} subject") for s in t.get("subjects") or []]
        part = [resolve(s, f"{where} participant") for s in t.get("participants") or []]
        subj, part = [s for s in subj if s], [s for s in part if s]
        if th["status"] == "active" and not subj:
            p.append(f"{where} is active and has no subject")
        if set(subj) & set(part):
            p.append(f"{where}: {sorted(set(subj) & set(part))} cannot be both subject and participant")
        note = t.get("routing_note")
        if note is not None and not (isinstance(note, str) and note.strip()):
            p.append(f"{where}: routing_note must be non-empty text")
            note = None
        plan_threads[tid] = {"subjects": subj, "participants": part,
                             "reason": f"{doc.get('version', PROMPT_VERSION)} ({t.get('confidence')} confidence)",
                             "scope": " ".join(note.split()) if note else None, "relation": t.get("relation")}
    for tid, th in threads.items():
        if th["status"] == "active" and th["merged_into"] is None and tid not in plan_threads:
            p.append(f"active thread {tid} is not in the file")
    return {"new": new, "alias_edits": alias_edits, "threads": plan_threads}, p


def load(con: sqlite3.Connection, path: Path = SUBJECTS, *, dry_run: bool = False,
         seed_path: Path = entities.SEED) -> dict:
    """Validate, then load. Returns {"ok", "problems", "run_id", "entities_added",
    "aliases_changed", "threads_set", "scopes_set", "dry_run"}."""
    doc = json.loads(Path(path).read_text())
    plan, problems = _plan(con, doc, seed_path)
    out = {"ok": not problems, "problems": problems, "run_id": None, "entities_added": [],
           "aliases_changed": {}, "threads_set": [], "scopes_set": [], "dry_run": dry_run}
    if problems:
        return out
    store = Store(con)
    names = {r["id"]: r["name"] for r in con.execute("SELECT id, name FROM entities")}
    ids = {v: k for k, v in names.items()}
    out["entities_added"] = [n for n in plan["new"] if n not in ids]
    for eid, als in plan["alias_edits"].items():
        before = set(json.loads(con.execute("SELECT aliases FROM entities WHERE id = ?", (eid,)).fetchone()[0]))
        out["aliases_changed"][names[eid]] = {"added": sorted(set(als) - before), "removed": sorted(before - set(als))}

    def wanted(t):
        return ({ids[n] for n in t["subjects"]}, {ids[n] for n in t["participants"]})

    # Threads whose entities would change (a thread naming a not-yet-added entity changes).
    pending = []
    for tid, t in plan["threads"].items():
        if not all(n in ids for n in t["subjects"] + t["participants"]):
            pending.append(tid)
            continue
        s, pt = wanted(t)
        if store.thread_entities(tid) != {e: "subject" for e in s} | {e: "participant" for e in pt}:
            pending.append(tid)
    scopes = []          # threads whose scope note is new or differs from the current one
    for tid, t in plan["threads"].items():
        if t["scope"] is None:
            continue
        cur = store.thread_scope(tid)
        if cur is None or (cur["note"], cur["relation"]) != (t["scope"], t["relation"]):
            scopes.append(tid)
    if dry_run:
        out["threads_set"] = sorted(pending)
        out["scopes_set"] = sorted(scopes)
        return out
    if not out["entities_added"] and not plan["alias_edits"] and not pending and not scopes:
        return out
    with store.tx():
        # the run records the file's version (thread_subjects_v2 -> thread-subjects-v2)
        version = str(doc.get("version") or PROMPT_VERSION).replace("_", "-")
        run = store.start_run("backfill", MODEL, version,
                              note=f"thread subjects and scope notes from {Path(path).name} (model-proposed, not confirmed by the user)")
        for name in out["entities_added"]:
            e = plan["new"][name]
            ids[name] = store.add_entity(name, e["kind"], e["aliases"], origin="seed", run_id=run)
        for eid, als in plan["alias_edits"].items():
            store.set_entity_aliases(run, eid, als, reason=f"alias notes of {Path(path).name}")
        for tid, t in plan["threads"].items():
            s, pt = wanted(t)
            if store.set_thread_entities(run, tid, s, pt, reason=t["reason"]):
                out["threads_set"].append(tid)
        for tid in scopes:
            t = plan["threads"][tid]
            store.set_thread_scope(run, tid, t["scope"], relation=t["relation"])
            out["scopes_set"].append(tid)
        store.end_run(run)
    out["run_id"] = run
    return out
