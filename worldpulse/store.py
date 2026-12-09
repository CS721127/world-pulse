"""The only module allowed to write to world.db.

Every function here enforces the invariants in docs/IMPLEMENTATION_PLAN_M0_M1.md
section 4. A violation raises InvariantError; nothing is silently repaired.
Structural writes also append the matching change_log row with ancestor ids
(domain_id, topic_id, thread_id) filled in, so aggregating upward is a GROUP BY.

SQLite triggers in schema_world.sql are a second line of defence for
invariants 1 and 2 (no UPDATE/DELETE of facts, versions or the change log);
migrations/world/003 adds the same guard for M2 judgments (invariants 11-13 in
docs/IMPLEMENTATION_PLAN_M2_PLUS.md section 6.2).

One function at the bottom, add_audit, writes user.db.audits. It follows the
pattern api.py uses for corrections and visits (a plain INSERT on a db.user()
connection) and lives here only so the M2 audit command has one writer to call.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager

from .db import now

EVENT_STATUSES = {"verified", "unverified", "denied", "stale"}
SOURCE_ROLES = {"origin", "report", "relay"}
LINK_KINDS = {"formal", "candidate"}
FORMAL_RELATIONS = {"company", "product", "research_line", "policy_process"}
THREAD_STATUSES = {"active", "dormant", "rejected"}
RUN_KINDS = {"backfill", "daily", "weekly", "human"}

WEIGHTS = {
    "event_added": 1,
    "event_linked": 1,
    "thread_revised": 2,
    "status_changed": 3,
    "thread_created": 5,
    "narrative_revised": 8,
    "sources_added": 0,   # more coverage of a known event: traceable, but not a change worth a label
    "thread_merged": 3,
    "event_merged": 0,    # repairs, not news
    "event_split": 0,
    "thread_entities_set": 0,   # a thread's subject and participants: routing metadata, not news
    "entity_revised": 0,        # an entity's aliases changed: registry metadata, not news
    "surprise": 10,             # M3: an event marked beyond, against or unanticipated
    "claim_resolved": 3,        # M3: an unverified claim confirmed or denied
}
# 'process': a subject that is not an organisation, person or product (a policy
# process, a political or public-health situation, a research line).
ENTITY_KINDS = {"company", "product", "person", "institution", "model", "process"}
CLAIM_TYPES = {"official", "reported", "rumour", "research", "opinion"}

CITATION = re.compile(r"\[#(\d+)\]")
JUDGMENT_CITATION = re.compile(r"\[[A-Za-z]+#?\d+\]")   # [P3], [P#3], [T#4]...: not an event (invariant 18)
THREAD_CITATION = re.compile(r"\[T#(\d+)\]")
ANY_CITATION = re.compile(r"\[T?#\d+\]")
THREAD_ENTITY_ROLES = {"subject", "participant"}
ASSIGN_DECISIONS = {"attach", "candidate", "none"}
CONFIDENCES = {"high", "low"}
PROPOSAL_DECISIONS = {"accepted", "edited", "rejected"}
NARRATIVE_RUN_KINDS = {"human", "backfill"}   # invariant 12: who may write a topic version
AUDIT_KINDS = {"link", "thread", "state_point", "candidate_link", "missed_story"}
AUDIT_VERDICTS = {"right", "wrong", "hollow", "unsure"}

# M3 (invariants 14-19)
SCORING_RUN_KINDS = {"daily", "weekly"}
ARMS = {"memory", "no_memory"}
CLAIM_KINDS = {"launch_or_leak", "funding_or_acquisition", "policy", "other"}
JUDGMENT_TARGETS = {"claim": "claims", "expectation": "expectations", "prediction": "predictions"}
OUTCOME_STATUSES = {"claim": {"open", "confirmed", "denied", "closed"},
                    "expectation": {"open", "met", "missed", "withdrawn", "expired"},
                    "prediction": {"open", "true", "false", "void"}}
EVENT_DECIDED = {"confirmed", "denied", "met", "withdrawn"}   # these name the event that decided them
SURPRISE_MARKS = {"expected", "beyond", "against", "unanticipated"}
MAX_OPEN_EXPECTATIONS = 3

# A sentence ends at . ! or ? followed by whitespace. A break after an abbreviation
# ("U.S.", "Inc.") or before a lowercase word is not a sentence end, and citations
# written after the full stop ("... fell. [#5] Next ...") belong to the sentence before.
_ABBREV = re.compile(r"(?:\b[A-Z]\.|\b(?:Mr|Mrs|Ms|Dr|St|Inc|Corp|Co|Ltd|Jr|Sr|vs|etc|e\.g|i\.e|No|Gov|Sen|Rep"
                     r"|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.)$")
_LEADING_CITES = re.compile(r"((?:\s*\[T?#\d+\])+)\s*")
_SENTENCE_START = re.compile(r"[\"“‘'(]?[A-Z0-9]")


def narrative_sentences(text: str) -> list[str]:
    """Split a narrative into sentences for the invariant-12 citation check."""
    out: list[str] = []
    for part in re.split(r"(?<=[.!?])\s+", (text or "").strip()):
        m = _LEADING_CITES.match(part)
        if m and out:
            out[-1] += " " + m.group(1).strip()
            part = part[m.end():]
        if not part:
            continue
        if out and (_ABBREV.search(out[-1]) or not _SENTENCE_START.match(part)):
            out[-1] += " " + part
        else:
            out.append(part)
    return out


def _candidate_threads(candidates) -> list[int]:
    """Thread ids offered to an assign decision: a list of ids or of {"thread_id": id, ...}."""
    if not isinstance(candidates, list):
        raise InvariantError("candidates must be a JSON list")
    ids = []
    for c in candidates:
        tid = c.get("thread_id", c.get("thread")) if isinstance(c, dict) else c
        if not isinstance(tid, int) or isinstance(tid, bool):
            raise InvariantError(f"candidate {c!r} names no thread id")
        ids.append(tid)
    return ids


class InvariantError(ValueError):
    """A write that would break one of the world-model invariants."""


def content_hash(title: str, summary: str | None, content: str | None) -> str:
    h = hashlib.sha256()
    for part in (title, summary or "", content or ""):
        h.update(part.encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()


class Store:
    def __init__(self, con: sqlite3.Connection):
        self.con = con

    # ------------------------------------------------------------ plumbing --
    @contextmanager
    def tx(self):
        """Group several writes into one transaction (nested calls join the outer one)."""
        if self.con.in_transaction:
            yield
            return
        self.con.execute("BEGIN")
        try:
            yield
        except BaseException:
            self.con.rollback()
            raise
        else:
            self.con.commit()

    def _one(self, sql: str, *args):
        return self.con.execute(sql, args).fetchone()

    def _run(self, run_id: int) -> sqlite3.Row:
        run = self._one("SELECT * FROM runs WHERE id = ?", run_id)
        if run is None:
            raise InvariantError(f"run {run_id} does not exist")
        if run["ended_at"] is not None:
            raise InvariantError(f"run {run_id} has ended; start a new run to write")
        return run

    def _topic(self, topic_id: int) -> sqlite3.Row:
        row = self._one("SELECT * FROM topics WHERE id = ?", topic_id)
        if row is None:
            raise InvariantError(f"topic {topic_id} does not exist")
        return row

    def _thread(self, thread_id: int) -> sqlite3.Row:
        row = self._one(
            "SELECT th.*, t.domain_id FROM threads th JOIN topics t ON t.id = th.topic_id WHERE th.id = ?",
            thread_id)
        if row is None:
            raise InvariantError(f"thread {thread_id} does not exist")
        return row

    def _event(self, event_id: int) -> sqlite3.Row:
        row = self._one(
            "SELECT e.*, t.domain_id FROM events e JOIN topics t ON t.id = e.topic_id WHERE e.id = ?",
            event_id)
        if row is None:
            raise InvariantError(f"event {event_id} does not exist")
        return row

    def _live_event(self, event_id: int) -> sqlite3.Row:
        row = self._event(event_id)
        if row["retired_at"] is not None:
            raise InvariantError(f"invariant 13: event {event_id} was retired"
                                 + (f" (merged into {row['merged_into']})" if row["merged_into"] else ""))
        return row

    def _live_thread(self, thread_id: int) -> sqlite3.Row:
        row = self._thread(thread_id)
        if row["merged_into"] is not None:
            raise InvariantError(f"invariant 13: thread {thread_id} was merged into thread {row['merged_into']}")
        return row

    def _human(self, run_id: int, what: str) -> sqlite3.Row:
        run = self._run(run_id)
        if run["kind"] != "human":
            raise InvariantError(f"invariant 13: {what} is a human correction; use a run of kind 'human'")
        return run

    def thread_entities(self, thread_id: int) -> dict[int, str]:
        """Current entities of a thread: {entity_id: role}."""
        return {r[0]: r[1] for r in self.con.execute(
            "SELECT entity_id, role FROM thread_entities WHERE thread_id = ? AND removed_at IS NULL", (thread_id,))}

    def thread_subjects(self, thread_id: int) -> set[int]:
        return {e for e, role in self.thread_entities(thread_id).items() if role == "subject"}

    def _subject_for(self, run: sqlite3.Row, thread_id: int, kind: str, subject_entity_id: int | None) -> int | None:
        """Invariant 11. A named subject must be a current subject entity of the thread.
        A formal link must name one, except under a backfill run (the M0 import predates
        subjects). A human run that names none gets the thread's only subject; with
        zero or several subjects it must name one. Model runs must always name it."""
        subjects = self.thread_subjects(thread_id)
        if subject_entity_id is not None:
            if subject_entity_id not in subjects:
                raise InvariantError(f"invariant 11: entity {subject_entity_id} is not a subject of thread {thread_id}")
            return subject_entity_id
        if kind != "formal" or run["kind"] == "backfill":
            return None
        if run["kind"] == "human" and len(subjects) == 1:
            return next(iter(subjects))
        raise InvariantError(
            f"invariant 11: a formal link must name a subject entity of thread {thread_id}"
            + (" (the thread has no subject yet; set_thread_entities first)" if not subjects else
               f" (one of {sorted(subjects)})"))

    def _cited_by_current_state(self, event_id: int) -> list[int]:
        """Threads whose current state cites the event."""
        return [r[0] for r in self.con.execute(
            "SELECT thread_id FROM thread_versions WHERE superseded_at IS NULL AND state_points LIKE ?",
            (f"%[#{event_id}]%",))]

    def log_change(self, run_id: int, change_type: str, *, at: str | None = None,
                   domain_id=None, topic_id=None, thread_id=None, event_id=None, detail=None) -> int:
        if change_type not in WEIGHTS:
            raise InvariantError(f"unknown change type {change_type!r}")
        cur = self.con.execute(
            "INSERT INTO change_log (at, change_type, weight, domain_id, topic_id, thread_id, event_id, detail, run_id)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (at or now(), change_type, WEIGHTS[change_type], domain_id, topic_id, thread_id, event_id,
             json.dumps(detail) if isinstance(detail, (dict, list)) else detail, run_id))
        return cur.lastrowid

    # --------------------------------------------------------------- facts --
    def upsert_source(self, src: dict) -> int:
        """Source registry rows are configuration, not judgments; they may be updated."""
        with self.tx():
            self.con.execute(
                "INSERT INTO sources (key, name, tier, domain_hint, fetch_method, url, is_reference, active)"
                " VALUES (?,?,?,?,?,?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET name=excluded.name, tier=excluded.tier,"
                " domain_hint=excluded.domain_hint, fetch_method=excluded.fetch_method, url=excluded.url,"
                " is_reference=excluded.is_reference, active=excluded.active",
                (src["key"], src["name"], src["tier"], src.get("domain"), src["method"], src["url"],
                 int(bool(src.get("reference"))), int(src.get("active", True))))
        return self._one("SELECT id FROM sources WHERE key = ?", src["key"])["id"]

    def add_raw_item(self, source_id: int, it: dict, fetched_at: str) -> int | None:
        """Insert a raw item as fetched. Returns the new id, or None if (source, url) exists."""
        h = content_hash(it["title"], it.get("summary"), it.get("content"))
        cur = self.con.execute(
            "INSERT OR IGNORE INTO raw_items (source_id, url, title, summary, content, author, published_at,"
            " fetched_at, content_hash, extra) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (source_id, it["url"], it["title"], it.get("summary"), it.get("content"), it.get("author"),
             it.get("published_at"), fetched_at, h, json.dumps(it.get("extra") or {})))
        return cur.lastrowid if cur.rowcount else None

    def log_fetch(self, source_id: int, *, since: str | None, items_seen: int, items_new: int,
                  error: str | None = None) -> None:
        self.con.execute(
            "INSERT INTO fetch_log (source_id, at, since, items_seen, items_new, error) VALUES (?,?,?,?,?,?)",
            (source_id, now(), since, items_seen, items_new, error))

    # ---------------------------------------------------------------- runs --
    def start_run(self, kind: str, model: str, prompt_version: str, note: str | None = None) -> int:
        if kind not in RUN_KINDS:
            raise InvariantError(f"unknown run kind {kind!r}")
        if not model or not prompt_version:
            raise InvariantError("a run must record its model and prompt version")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO runs (kind, model, prompt_version, started_at, note) VALUES (?,?,?,?,?)",
                (kind, model, prompt_version, now(), note))
        return cur.lastrowid

    def end_run(self, run_id: int, note: str | None = None) -> None:
        self._run(run_id)
        with self.tx():
            self.con.execute("UPDATE runs SET ended_at = ?, note = COALESCE(?, note) WHERE id = ?",
                             (now(), note, run_id))

    # ----------------------------------------------------- domains, topics --
    def add_domain(self, name: str, position: int) -> int:
        with self.tx():
            cur = self.con.execute("INSERT INTO domains (name, position) VALUES (?, ?)", (name, position))
        return cur.lastrowid

    def add_topic(self, run_id: int, domain_id: int, name: str, position: int, *, at: str | None = None) -> int:
        self._run(run_id)
        if self._one("SELECT 1 FROM domains WHERE id = ?", domain_id) is None:
            raise InvariantError(f"domain {domain_id} does not exist")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO topics (domain_id, name, position, created_at, run_id) VALUES (?,?,?,?,?)",
                (domain_id, name, position, at or now(), run_id))
        return cur.lastrowid

    def set_topic_narrative(self, run_id: int, topic_id: int, narrative: str, *, rationale: str | None = None,
                            confirmed: bool = False, at: str | None = None) -> int:
        """Write a new narrative version and supersede the current one. The first
        narrative of a topic is not a revision and logs no change. Invariant 12: only
        human and backfill runs write topic versions; a model run writes a proposal
        (add_narrative_proposal) that a human run decides."""
        run = self._run(run_id)
        topic = self._topic(topic_id)
        if run["kind"] not in NARRATIVE_RUN_KINDS:
            raise InvariantError(f"invariant 12: a {run['kind']} run cannot write a topic narrative;"
                                 " write a narrative proposal instead")
        if not narrative or not narrative.strip():
            raise InvariantError("a topic narrative cannot be empty")
        if confirmed and run["kind"] != "human":
            raise InvariantError("only a human run can mark a narrative as confirmed")
        ts = now()
        with self.tx():
            prev = self._one("SELECT id FROM topic_versions WHERE topic_id = ? AND superseded_at IS NULL", topic_id)
            if prev:
                self.con.execute("UPDATE topic_versions SET superseded_at = ? WHERE id = ?", (ts, prev["id"]))
            cur = self.con.execute(
                "INSERT INTO topic_versions (topic_id, narrative, rationale, confirmed_by_human, run_id, recorded_at)"
                " VALUES (?,?,?,?,?,?)",
                (topic_id, narrative.strip(), rationale, int(confirmed), run_id, ts))
            if prev:
                self.log_change(run_id, "narrative_revised", at=at, domain_id=topic["domain_id"],
                                topic_id=topic_id, detail={"version_id": cur.lastrowid})
        return cur.lastrowid

    # ------------------------------------------------------------- threads --
    def add_thread(self, run_id: int, topic_id: int, title: str, *, at: str | None = None) -> int:
        self._run(run_id)
        topic = self._topic(topic_id)
        if not title or not title.strip():
            raise InvariantError("a thread needs a subject-specific title")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO threads (topic_id, title, status, created_at, run_id) VALUES (?,?,?,?,?)",
                (topic_id, title.strip(), "active", now(), run_id))
            self.log_change(run_id, "thread_created", at=at, domain_id=topic["domain_id"], topic_id=topic_id,
                            thread_id=cur.lastrowid, detail={"title": title.strip()})
        return cur.lastrowid

    def thread_event_ids(self, thread_id: int) -> set[int]:
        rows = self.con.execute(
            "SELECT event_id FROM event_threads WHERE thread_id = ? AND invalidated_at IS NULL", (thread_id,))
        return {r[0] for r in rows}

    def check_state_points(self, thread_id: int, state_points: list[str]) -> list[str]:
        """Invariant 5: every state point cites at least one event of this thread."""
        linked = self.thread_event_ids(thread_id)
        problems = []
        for i, point in enumerate(state_points, 1):
            cited = [int(x) for x in CITATION.findall(point)]
            for other in JUDGMENT_CITATION.findall(point):
                problems.append(f"invariant 18: state point {i} cites {other}; a point cites only events")
            if not cited:
                problems.append(f"state point {i} cites no event: {point!r}")
            for eid in cited:
                if eid not in linked:
                    problems.append(f"state point {i} cites event {eid}, which is not in thread {thread_id}")
        return problems

    def set_thread_state(self, run_id: int, thread_id: int, state_points: list[str], drivers: list[str],
                         expected_next: list[str], *, rationale: str | None = None, at: str | None = None) -> int:
        """Write a new thread version and supersede the current one. The first
        version is part of thread creation and logs no separate change."""
        self._run(run_id)
        thread = self._live_thread(thread_id)
        if not state_points:
            raise InvariantError("a thread state needs at least one point")
        for name, val in (("state_points", state_points), ("drivers", drivers), ("expected_next", expected_next)):
            if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
                raise InvariantError(f"{name} must be a list of non-empty strings")
        problems = self.check_state_points(thread_id, state_points)
        if problems:
            raise InvariantError("invariant 5: " + "; ".join(problems))
        ts = now()
        with self.tx():
            prev = self._one("SELECT id FROM thread_versions WHERE thread_id = ? AND superseded_at IS NULL", thread_id)
            if prev:
                self.con.execute("UPDATE thread_versions SET superseded_at = ? WHERE id = ?", (ts, prev["id"]))
            cur = self.con.execute(
                "INSERT INTO thread_versions (thread_id, state_points, drivers, expected_next, rationale, run_id,"
                " recorded_at) VALUES (?,?,?,?,?,?,?)",
                (thread_id, json.dumps(state_points), json.dumps(drivers), json.dumps(expected_next), rationale,
                 run_id, ts))
            if prev:
                self.log_change(run_id, "thread_revised", at=at, domain_id=thread["domain_id"],
                                topic_id=thread["topic_id"], thread_id=thread_id,
                                detail={"version_id": cur.lastrowid})
        return cur.lastrowid

    def set_thread_status(self, run_id: int, thread_id: int, status: str, reason: str) -> None:
        """Lifecycle flag (active / dormant / rejected). Content stays in versions."""
        self._run(run_id)
        thread = self._live_thread(thread_id)
        if status not in THREAD_STATUSES:
            raise InvariantError(f"unknown thread status {status!r}")
        with self.tx():
            self.con.execute("UPDATE threads SET status = ? WHERE id = ?", (status, thread_id))
            self.log_change(run_id, "thread_revised", domain_id=thread["domain_id"], topic_id=thread["topic_id"],
                            thread_id=thread_id, detail={"status": status, "previous": thread["status"],
                                                         "reason": reason})

    def set_thread_entities(self, run_id: int, thread_id: int, subjects, participants=(), *,
                            reason: str | None = None) -> bool:
        """Make a thread's current entities exactly `subjects` and `participants`
        (entity ids). Old rows are stamped removed_at, never deleted; a changed role is
        a removal plus a new row. An active thread keeps at least one subject, and a
        subject still named by a live formal link (invariant 11) cannot be dropped:
        unlink or relink those events first. Returns False when nothing changed."""
        self._run(run_id)
        thread = self._live_thread(thread_id)
        subj, part = set(subjects or ()), set(participants or ())
        if subj & part:
            raise InvariantError(f"entities {sorted(subj & part)} cannot be both subject and participant")
        if thread["status"] == "active" and not subj:
            raise InvariantError(f"invariant 11: active thread {thread_id} needs at least one subject entity")
        for e in subj | part:
            if not isinstance(e, int) or self._one("SELECT 1 FROM entities WHERE id = ?", e) is None:
                raise InvariantError(f"entity {e!r} does not exist")
        want = {e: "subject" for e in subj} | {e: "participant" for e in part}
        rows = {r["entity_id"]: r for r in self.con.execute(
            "SELECT id, entity_id, role FROM thread_entities WHERE thread_id = ? AND removed_at IS NULL", (thread_id,))}
        drop = [r for e, r in rows.items() if want.get(e) != r["role"]]
        add = [(e, role) for e, role in want.items() if e not in rows or rows[e]["role"] != role]
        if not drop and not add:
            return False
        lost = [r["entity_id"] for r in drop if r["role"] == "subject"]
        if lost:
            q = ",".join("?" * len(lost))
            used = self.con.execute(
                f"SELECT DISTINCT subject_entity_id FROM event_threads WHERE thread_id = ? AND kind = 'formal'"
                f" AND invalidated_at IS NULL AND subject_entity_id IN ({q})", (thread_id, *lost)).fetchall()
            if used:
                raise InvariantError(f"invariant 11: live formal links of thread {thread_id} name subject(s)"
                                     f" {sorted(r[0] for r in used)}; relink those events first")
        before = {"subjects": sorted(e for e, r in rows.items() if r["role"] == "subject"),
                  "participants": sorted(e for e, r in rows.items() if r["role"] == "participant")}
        ts = now()
        with self.tx():
            self.con.executemany("UPDATE thread_entities SET removed_at = ? WHERE id = ?",
                                 [(ts, r["id"]) for r in drop])
            self.con.executemany(
                "INSERT INTO thread_entities (thread_id, entity_id, role, run_id, recorded_at) VALUES (?,?,?,?,?)",
                [(thread_id, e, role, run_id, ts) for e, role in add])
            self.log_change(run_id, "thread_entities_set", domain_id=thread["domain_id"],
                            topic_id=thread["topic_id"], thread_id=thread_id,
                            detail={"subjects": sorted(subj), "participants": sorted(part), "before": before,
                                    "reason": reason})
        return True

    def thread_scope(self, thread_id: int) -> sqlite3.Row | None:
        """The current scope note of a thread (id, note, relation, run_id, recorded_at), or None."""
        return self._one("SELECT id, note, relation, run_id, recorded_at FROM thread_scopes"
                         " WHERE thread_id = ? AND superseded_at IS NULL", thread_id)

    def set_thread_scope(self, run_id: int, thread_id: int, note: str, *, relation: str | None = None) -> int:
        """Write a new scope note ("what belongs here and what does not") for a thread and
        supersede the current one. An AI judgment about the thread, versioned like thread
        state (invariant 2); routing metadata, so it logs no change."""
        self._run(run_id)
        self._live_thread(thread_id)
        if not isinstance(note, str) or not note.strip():
            raise InvariantError("a scope note needs text")
        if relation is not None and relation not in FORMAL_RELATIONS:
            raise InvariantError(f"unknown relation {relation!r}")
        ts = now()
        with self.tx():
            prev = self.thread_scope(thread_id)
            if prev:
                self.con.execute("UPDATE thread_scopes SET superseded_at = ? WHERE id = ?", (ts, prev["id"]))
            cur = self.con.execute(
                "INSERT INTO thread_scopes (thread_id, note, relation, run_id, recorded_at) VALUES (?,?,?,?,?)",
                (thread_id, note.strip(), relation, run_id, ts))
        return cur.lastrowid

    def rename_thread(self, run_id: int, thread_id: int, title: str, reason: str) -> None:
        """Correct a thread's title (human runs only). The old title is kept in the change log."""
        self._human(run_id, "renaming a thread")
        thread = self._live_thread(thread_id)
        title = (title or "").strip()
        if not title:
            raise InvariantError("a thread needs a subject-specific title")
        if title == thread["title"]:
            raise InvariantError(f"thread {thread_id} already has that title")
        with self.tx():
            self.con.execute("UPDATE threads SET title = ? WHERE id = ?", (title, thread_id))
            self.log_change(run_id, "thread_revised", domain_id=thread["domain_id"], topic_id=thread["topic_id"],
                            thread_id=thread_id,
                            detail={"renamed": {"before": thread["title"], "after": title}, "reason": reason})

    def merge_threads(self, run_id: int, keep_id: int, absorb_id: int, reason: str) -> None:
        """Fold thread `absorb_id` into `keep_id` (human runs only, same topic).
        The absorbed thread keeps its rows and versions and gets merged_into; its
        current version stays as history. Its entities join the kept thread (a subject
        on either side stays a subject). Each live link of the absorbed thread is
        invalidated and, unless the event is already linked to the kept thread the same
        way, written again for the kept thread with the same kind, relation and subject."""
        self._human(run_id, "merging threads")
        if keep_id == absorb_id:
            raise InvariantError("a thread cannot be merged into itself")
        keep, absorb = self._live_thread(keep_id), self._live_thread(absorb_id)
        if keep["topic_id"] != absorb["topic_id"]:
            raise InvariantError("threads in different topics cannot be merged; move their events first")
        if not reason:
            raise InvariantError("a merge needs a reason")
        ts = now()
        moved, entities_added = [], []
        with self.tx():
            have = self.thread_entities(keep_id)
            for e, role in self.thread_entities(absorb_id).items():
                if have.get(e) == role or (have.get(e) == "subject" and role == "participant"):
                    continue
                if e in have:   # participant in keep, subject in absorb: becomes a subject
                    self.con.execute("UPDATE thread_entities SET removed_at = ? WHERE thread_id = ? AND entity_id = ?"
                                     " AND removed_at IS NULL", (ts, keep_id, e))
                self.con.execute(
                    "INSERT INTO thread_entities (thread_id, entity_id, role, run_id, recorded_at) VALUES (?,?,?,?,?)",
                    (keep_id, e, role, run_id, ts))
                entities_added.append({"entity_id": e, "role": role})
            links = self.con.execute("SELECT * FROM event_threads WHERE thread_id = ? AND invalidated_at IS NULL",
                                     (absorb_id,)).fetchall()
            for link in links:
                self._invalidate_link(link["id"], f"thread {absorb_id} merged into {keep_id}", ts)
                existing = self._one("SELECT * FROM event_threads WHERE event_id = ? AND thread_id = ?"
                                     " AND invalidated_at IS NULL", link["event_id"], keep_id)
                if existing and (existing["kind"] == "formal" or link["kind"] == "candidate"):
                    moved.append({"event_id": link["event_id"], "from_link": link["id"], "kept_link": existing["id"]})
                    continue
                if existing:   # a candidate link to keep is replaced by the absorbed formal one
                    self._invalidate_link(existing["id"], f"replaced by formal link from thread {absorb_id}", ts)
                new_id = self._link(run_id, link["event_id"], keep_id, link["kind"], link["relation"],
                                    link["rationale"], self._carried_subject(run_id, keep_id, link))
                moved.append({"event_id": link["event_id"], "from_link": link["id"], "new_link": new_id,
                              "kind": link["kind"]})
            self.con.execute("UPDATE threads SET merged_into = ? WHERE id = ?", (keep_id, absorb_id))
            self.log_change(run_id, "thread_merged", domain_id=keep["domain_id"], topic_id=keep["topic_id"],
                            thread_id=keep_id,
                            detail={"absorbed": absorb_id, "absorbed_title": absorb["title"], "links": moved,
                                    "entities_added": entities_added, "reason": reason})

    def _carried_subject(self, run_id: int, thread_id: int, link: sqlite3.Row) -> int | None:
        """The subject for a link carried over by a merge: the old one if it is a subject
        of the new thread, otherwise whatever the invariant-11 rule gives a human run."""
        if link["subject_entity_id"] in self.thread_subjects(thread_id):
            return link["subject_entity_id"]
        return self._subject_for(self._run(run_id), thread_id, link["kind"], None)

    def _invalidate_link(self, link_id: int, reason: str, ts: str) -> None:
        self.con.execute("UPDATE event_threads SET invalidated_at = ?, rationale = COALESCE(rationale, '') || ?"
                         " WHERE id = ?", (ts, f" [invalidated: {reason}]", link_id))

    # -------------------------------------------------------------- events --
    def add_event(self, run_id: int, topic_id: int, title: str, occurred_at: str, status: str,
                  items: list[tuple[int, str]], *, summary: str | None = None, is_backfill: bool = False,
                  thread_id: int | None = None, link_kind: str = "formal", relation: str | None = None,
                  link_rationale: str | None = None, subject_entity_id: int | None = None,
                  at: str | None = None) -> int:
        """Create an event with its sources (invariants 3 and 4), optionally linked to a thread."""
        run = self._run(run_id)
        topic = self._topic(topic_id)
        if status not in EVENT_STATUSES:
            raise InvariantError(f"unknown event status {status!r}")
        if not title or not title.strip():
            raise InvariantError("an event needs a title")
        if not items:
            raise InvariantError("invariant 4: an event needs at least one source item")
        if run["kind"] == "backfill" and not is_backfill:
            raise InvariantError("invariant 7: events written by a backfill run must carry is_backfill = 1")
        ids = [i for i, _ in items]
        if len(set(ids)) != len(ids):
            raise InvariantError("invariant 3: the same raw item is listed twice for one event")
        for raw_id, role in items:
            if role not in SOURCE_ROLES:
                raise InvariantError(f"unknown source role {role!r}")
            if self._one("SELECT 1 FROM raw_items WHERE id = ?", raw_id) is None:
                raise InvariantError(f"raw item {raw_id} does not exist")
            used = self._one("SELECT event_id FROM event_sources WHERE raw_item_id = ?", raw_id)
            if used:
                raise InvariantError(f"invariant 3: raw item {raw_id} already backs event {used['event_id']}")
        q = ",".join("?" * len(ids))
        first_seen = self._one(f"SELECT MIN(fetched_at) FROM raw_items WHERE id IN ({q})", *ids)[0]
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO events (topic_id, title, summary, occurred_at, first_seen_at, recorded_at, status,"
                " is_backfill, run_id) VALUES (?,?,?,?,?,?,?,?,?)",
                (topic_id, title.strip(), summary, occurred_at, first_seen, now(), status, int(is_backfill), run_id))
            eid = cur.lastrowid
            self.con.executemany("INSERT INTO event_sources (event_id, raw_item_id, role) VALUES (?,?,?)",
                                 [(eid, i, r) for i, r in items])
            self.con.execute(
                "INSERT INTO event_status_history (event_id, status, reason, run_id, recorded_at) VALUES (?,?,?,?,?)",
                (eid, status, "initial", run_id, now()))
            if thread_id is not None:
                self._link(run_id, eid, thread_id, link_kind, relation, link_rationale, subject_entity_id)
            self.log_change(run_id, "event_added", at=at or occurred_at, domain_id=topic["domain_id"],
                            topic_id=topic_id, thread_id=thread_id, event_id=eid)
        return eid

    def _link(self, run_id, event_id, thread_id, kind, relation, rationale, subject_entity_id=None) -> int:
        run = self._run(run_id)
        event = self._live_event(event_id)
        thread = self._live_thread(thread_id)
        if kind not in LINK_KINDS:
            raise InvariantError(f"unknown link kind {kind!r}")
        if kind == "formal":
            if relation not in FORMAL_RELATIONS:
                raise InvariantError(
                    f"invariant 6: a formal link needs an explicit relation ({', '.join(sorted(FORMAL_RELATIONS))})")
            if thread["topic_id"] != event["topic_id"]:
                raise InvariantError("a formally linked event must share its thread's home topic")
            # A rejected or merged thread releases its events: its links stay as history, but
            # they do not hold the event (discovery's pool and routing read it the same way).
            other = self._one("SELECT l.thread_id FROM event_threads l JOIN threads th ON th.id = l.thread_id"
                              " WHERE l.event_id = ? AND l.kind = 'formal' AND l.invalidated_at IS NULL"
                              " AND th.status != 'rejected' AND th.merged_into IS NULL", event_id)
            if other:
                raise InvariantError(f"event {event_id} already belongs formally to thread {other['thread_id']}")
        elif relation is not None and relation not in FORMAL_RELATIONS:
            raise InvariantError(f"unknown relation {relation!r}")
        if self._one("SELECT 1 FROM event_threads WHERE event_id = ? AND thread_id = ? AND invalidated_at IS NULL",
                     event_id, thread_id):
            raise InvariantError(f"event {event_id} is already linked to thread {thread_id}")
        subject = self._subject_for(run, thread_id, kind, subject_entity_id)
        cur = self.con.execute(
            "INSERT INTO event_threads (event_id, thread_id, kind, relation, rationale, run_id, recorded_at,"
            " subject_entity_id) VALUES (?,?,?,?,?,?,?,?)",
            (event_id, thread_id, kind, relation, rationale, run_id, now(), subject))
        return cur.lastrowid

    def link_event_thread(self, run_id: int, event_id: int, thread_id: int, *, kind: str = "formal",
                          relation: str | None = None, subject_entity_id: int | None = None,
                          rationale: str | None = None, at: str | None = None) -> int:
        """Link an event to a thread. A formal link needs an explicit relation (invariant 6)
        and a subject entity of the thread (invariant 11; see _subject_for for the
        backfill exemption and the human default)."""
        self._run(run_id)
        with self.tx():
            link_id = self._link(run_id, event_id, thread_id, kind, relation, rationale, subject_entity_id)
            thread = self._thread(thread_id)
            self.log_change(run_id, "event_linked", at=at, domain_id=thread["domain_id"],
                            topic_id=thread["topic_id"], thread_id=thread_id, event_id=event_id,
                            detail={"kind": kind})
        return link_id

    def upgrade_link(self, run_id: int, event_id: int, thread_id: int, *, relation: str | None = None,
                     subject_entity_id: int | None = None, rationale: str | None = None) -> int:
        """Turn a live candidate link into a formal one, in one transaction: the candidate row
        is invalidated (kept) and a formal row written, with every formal-link check of _link.
        The event never leaves the thread, so a state point citing it stays valid (invariant 5),
        which is why this is not unlink followed by link."""
        self._run(run_id)
        row = self._one("SELECT id FROM event_threads WHERE event_id = ? AND thread_id = ? AND kind = 'candidate'"
                        " AND invalidated_at IS NULL", event_id, thread_id)
        if row is None:
            raise InvariantError(f"event {event_id} has no live candidate link to thread {thread_id}")
        with self.tx():
            self.con.execute("UPDATE event_threads SET invalidated_at = ?, rationale = COALESCE(rationale, '') || ?"
                             " WHERE id = ?", (now(), " [invalidated: superseded by a formal link]", row["id"]))
            link_id = self._link(run_id, event_id, thread_id, "formal", relation, rationale, subject_entity_id)
            thread = self._thread(thread_id)
            self.log_change(run_id, "event_linked", domain_id=thread["domain_id"], topic_id=thread["topic_id"],
                            thread_id=thread_id, event_id=event_id,
                            detail={"kind": "formal", "upgraded_from": row["id"]})
        return link_id

    def unlink_event_thread(self, run_id: int, event_id: int, thread_id: int, reason: str) -> None:
        """Invalidate a link (the row is kept with invalidated_at)."""
        self._run(run_id)
        thread = self._thread(thread_id)
        row = self._one("SELECT id FROM event_threads WHERE event_id = ? AND thread_id = ? AND invalidated_at IS NULL",
                        event_id, thread_id)
        if row is None:
            raise InvariantError(f"event {event_id} is not linked to thread {thread_id}")
        cited = self._one(
            "SELECT 1 FROM thread_versions WHERE thread_id = ? AND superseded_at IS NULL AND state_points LIKE ?",
            thread_id, f"%[#{event_id}]%")
        if cited:
            raise InvariantError(
                f"invariant 5: thread {thread_id}'s current state cites event {event_id}; revise the state first")
        with self.tx():
            self.con.execute("UPDATE event_threads SET invalidated_at = ?, rationale = COALESCE(rationale, '') || ?"
                             " WHERE id = ?", (now(), f" [invalidated: {reason}]", row["id"]))
            self.log_change(run_id, "thread_revised", domain_id=thread["domain_id"], topic_id=thread["topic_id"],
                            thread_id=thread_id, event_id=event_id, detail={"unlinked": event_id, "reason": reason})

    def set_event_status(self, run_id: int, event_id: int, status: str, reason: str, *, at: str | None = None) -> None:
        """Status is a judgment with history: the current value lives on the event,
        every value ever held lives in event_status_history."""
        self._run(run_id)
        event = self._live_event(event_id)
        if status not in EVENT_STATUSES:
            raise InvariantError(f"unknown event status {status!r}")
        if status == event["status"]:
            raise InvariantError(f"event {event_id} is already {status}")
        if not reason:
            raise InvariantError("a status change needs a reason")
        thread = self._one("SELECT thread_id FROM event_threads WHERE event_id = ? AND invalidated_at IS NULL"
                           " AND kind = 'formal'", event_id)
        with self.tx():
            self.con.execute("UPDATE events SET status = ? WHERE id = ?", (status, event_id))
            self.con.execute(
                "INSERT INTO event_status_history (event_id, status, reason, run_id, recorded_at) VALUES (?,?,?,?,?)",
                (event_id, status, reason, run_id, now()))
            self.log_change(run_id, "status_changed", at=at, domain_id=event["domain_id"],
                            topic_id=event["topic_id"], thread_id=thread["thread_id"] if thread else None,
                            event_id=event_id, detail={"from": event["status"], "to": status, "reason": reason})

    def add_event_sources(self, run_id: int, event_id: int, items: list[tuple[int, str]], *,
                          at: str | None = None) -> None:
        """Attach further reports to an existing event (invariant 3 still holds)."""
        self._run(run_id)
        event = self._live_event(event_id)
        if not items:
            return
        for raw_id, role in items:
            if role not in SOURCE_ROLES:
                raise InvariantError(f"unknown source role {role!r}")
            if self._one("SELECT 1 FROM raw_items WHERE id = ?", raw_id) is None:
                raise InvariantError(f"raw item {raw_id} does not exist")
            used = self._one("SELECT event_id FROM event_sources WHERE raw_item_id = ?", raw_id)
            if used:
                raise InvariantError(f"invariant 3: raw item {raw_id} already backs event {used['event_id']}")
        with self.tx():
            self.con.executemany("INSERT INTO event_sources (event_id, raw_item_id, role) VALUES (?,?,?)",
                                 [(event_id, i, r) for i, r in items])
            self.log_change(run_id, "sources_added", at=at, domain_id=event["domain_id"], topic_id=event["topic_id"],
                            event_id=event_id, detail={"items": [i for i, _ in items]})

    def revise_event(self, run_id: int, event_id: int, *, title: str | None = None, summary: str | None = None,
                     topic_id: int | None = None, reason: str) -> None:
        """Correct an event's title, summary or home topic. The previous values are
        kept in the change log detail. Only a human run may do this in M0."""
        run = self._run(run_id)
        if run["kind"] != "human":
            raise InvariantError("events are revised only through human corrections in M0")
        event = self._live_event(event_id)
        if topic_id is not None and topic_id != event["topic_id"]:
            self._topic(topic_id)
            formal = self._one("SELECT thread_id FROM event_threads WHERE event_id = ? AND kind = 'formal'"
                               " AND invalidated_at IS NULL", event_id)
            if formal:
                raise InvariantError("unlink the event from its thread before moving it to another topic")
        new = {"title": title or event["title"], "summary": summary if summary is not None else event["summary"],
               "topic_id": topic_id or event["topic_id"]}
        old = {k: event[k] for k in new}
        with self.tx():
            self.con.execute("UPDATE events SET title = ?, summary = ?, topic_id = ? WHERE id = ?",
                             (new["title"], new["summary"], new["topic_id"], event_id))
            topic = self._topic(new["topic_id"])
            self.log_change(run_id, "thread_revised", domain_id=topic["domain_id"], topic_id=topic["id"],
                            event_id=event_id, detail={"revised_event": event_id, "before": old, "reason": reason})

    # ----------------------------------------- M2 restructuring corrections --
    # Invariant 13: a correction writes new rows and marks old ones. event_sources
    # rows move only here, and every move is written to the change log detail.
    def _sources(self, event_id: int) -> list[dict]:
        return [dict(r) for r in self.con.execute(
            "SELECT raw_item_id, role FROM event_sources WHERE event_id = ? ORDER BY raw_item_id", (event_id,))]

    def _first_seen(self, event_id: int) -> str:
        return self._one("SELECT MIN(r.fetched_at) FROM event_sources es JOIN raw_items r ON r.id = es.raw_item_id"
                         " WHERE es.event_id = ?", event_id)[0]

    def merge_events(self, run_id: int, keep_id: int, absorb_id: int, reason: str) -> None:
        """Fold event `absorb_id` into `keep_id` (human runs only). All of the absorbed
        event's sources move to the kept event; the absorbed event keeps its row, its
        status history and every judgment about it, and is stamped retired_at and
        merged_into. Its live thread links are invalidated and carried to the kept event
        where the kept event is not already linked to that thread. Refused when the two
        events sit formally in different threads, or when a thread's current state cites
        the absorbed event: revise that state first, as unlink_event_thread asks."""
        self._human(run_id, "merging events")
        if keep_id == absorb_id:
            raise InvariantError("an event cannot be merged into itself")
        keep, absorb = self._live_event(keep_id), self._live_event(absorb_id)
        if not reason:
            raise InvariantError("a merge needs a reason")
        formal = lambda eid: self._one("SELECT * FROM event_threads WHERE event_id = ? AND kind = 'formal'"  # noqa: E731
                                       " AND invalidated_at IS NULL", eid)
        fk, fa = formal(keep_id), formal(absorb_id)
        if fk and fa and fk["thread_id"] != fa["thread_id"]:
            raise InvariantError(f"event {keep_id} belongs to thread {fk['thread_id']} and event {absorb_id} to thread"
                                 f" {fa['thread_id']}; unlink one of them first")
        citing = self._cited_by_current_state(absorb_id)
        if citing:
            raise InvariantError(f"invariant 5: the current state of thread(s) {citing} cites event {absorb_id};"
                                 " revise the state first")
        ts = now()
        moved_sources = [{**s, "from_event": absorb_id} for s in self._sources(absorb_id)]
        links = []
        with self.tx():
            for link in self.con.execute("SELECT * FROM event_threads WHERE event_id = ? AND invalidated_at IS NULL",
                                         (absorb_id,)).fetchall():
                self._invalidate_link(link["id"], f"event {absorb_id} merged into {keep_id}", ts)
                existing = self._one("SELECT * FROM event_threads WHERE event_id = ? AND thread_id = ?"
                                     " AND invalidated_at IS NULL", keep_id, link["thread_id"])
                entry = {"thread_id": link["thread_id"], "from_link": link["id"], "kind": link["kind"]}
                if existing and (existing["kind"] == "formal" or link["kind"] == "candidate"):
                    entry["kept_link"] = existing["id"]
                else:
                    if existing:
                        self._invalidate_link(existing["id"], f"replaced by formal link from event {absorb_id}", ts)
                    entry["new_link"] = self._link(run_id, keep_id, link["thread_id"], link["kind"], link["relation"],
                                                   link["rationale"], self._carried_subject(run_id, link["thread_id"],
                                                                                            link))
                links.append(entry)
            self.con.execute("UPDATE event_sources SET event_id = ? WHERE event_id = ?", (keep_id, absorb_id))
            first_seen = self._first_seen(keep_id)
            self.con.execute("UPDATE events SET first_seen_at = ? WHERE id = ?", (first_seen, keep_id))
            self.con.execute("UPDATE events SET retired_at = ?, merged_into = ? WHERE id = ?", (ts, keep_id, absorb_id))
            thread = formal(keep_id)
            self.log_change(run_id, "event_merged", domain_id=keep["domain_id"], topic_id=keep["topic_id"],
                            thread_id=thread["thread_id"] if thread else None, event_id=keep_id,
                            detail={"absorbed": absorb_id, "absorbed_title": absorb["title"],
                                    "sources": moved_sources, "links": links,
                                    "first_seen_at": {"before": keep["first_seen_at"], "after": first_seen},
                                    "reason": reason})

    def split_event(self, run_id: int, event_id: int, items: list[int], *, title: str, reason: str,
                    occurred_at: str | None = None, status: str | None = None, summary: str | None = None,
                    topic_id: int | None = None) -> int:
        """Move some of an event's sources to a new event (human runs only) and return
        its id. The original keeps its id, its links and at least one source (invariant
        4), so state points citing it stay valid. The new event inherits the original's
        topic, date, status and backfill flag unless given, and starts unlinked."""
        self._human(run_id, "splitting an event")
        event = self._live_event(event_id)
        if not items:
            raise InvariantError("a split needs at least one source item to move")
        if len(set(items)) != len(items):
            raise InvariantError("invariant 3: the same raw item is listed twice")
        current = {s["raw_item_id"]: s["role"] for s in self._sources(event_id)}
        foreign = [i for i in items if i not in current]
        if foreign:
            raise InvariantError(f"raw item(s) {foreign} do not back event {event_id}")
        if len(items) >= len(current):
            raise InvariantError(f"invariant 4: event {event_id} must keep at least one source")
        if not title or not title.strip():
            raise InvariantError("an event needs a title")
        status = status or event["status"]
        if status not in EVENT_STATUSES:
            raise InvariantError(f"unknown event status {status!r}")
        topic = self._topic(topic_id if topic_id is not None else event["topic_id"])
        if not reason:
            raise InvariantError("a split needs a reason")
        q = ",".join("?" * len(items))
        first_seen = self._one(f"SELECT MIN(fetched_at) FROM raw_items WHERE id IN ({q})", *items)[0]
        moved = [{"raw_item_id": i, "role": current[i], "from_event": event_id} for i in sorted(items)]
        ts = now()
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO events (topic_id, title, summary, occurred_at, first_seen_at, recorded_at, status,"
                " is_backfill, run_id) VALUES (?,?,?,?,?,?,?,?,?)",
                (topic["id"], title.strip(), summary, occurred_at or event["occurred_at"], first_seen, ts, status,
                 event["is_backfill"], run_id))
            new_id = cur.lastrowid
            self.con.execute(f"UPDATE event_sources SET event_id = ? WHERE event_id = ? AND raw_item_id IN ({q})",
                             (new_id, event_id, *items))
            kept_first_seen = self._first_seen(event_id)
            self.con.execute("UPDATE events SET first_seen_at = ? WHERE id = ?", (kept_first_seen, event_id))
            self.con.execute(
                "INSERT INTO event_status_history (event_id, status, reason, run_id, recorded_at) VALUES (?,?,?,?,?)",
                (new_id, status, f"split from event {event_id}", run_id, ts))
            self.log_change(run_id, "event_split", domain_id=topic["domain_id"], topic_id=topic["id"],
                            event_id=new_id,
                            detail={"split_from": event_id, "sources": moved,
                                    "first_seen_at": {"event": event_id, "before": event["first_seen_at"],
                                                      "after": kept_first_seen},
                                    "reason": reason})
        return new_id

    # ------------------------------------------------ M2 model judgments --
    def add_point_check(self, run_id: int, thread_id: int, text: str, round_: int, verdict: str, outcome: str,
                        verifier: str, problem: str | None = None) -> int:
        """One verdict of the verifier on a model-written point. A point that was not supported
        cannot be recorded as written."""
        self._run(run_id)
        self._live_thread(thread_id)
        if outcome == "written" and verdict != "supported":
            raise InvariantError("a point the verifier did not support cannot be written")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO point_checks (thread_id, text, round, verdict, problem, outcome, verifier, run_id,"
                " recorded_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (thread_id, text, round_, verdict, problem or None, outcome, verifier, run_id, now()))
        return cur.lastrowid

    def add_discovery_judgment(self, run_id: int, events, title: str, outcome: str, answer, judge: str, *,
                               thread_id: int | None = None) -> int:
        """What became of one group discovery proposed as a thread. 'created' names the thread."""
        self._run(run_id)
        if (outcome == "created") != (thread_id is not None):
            raise InvariantError("a 'created' discovery judgment names its thread, and no other does")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO discovery_judgments (events, title, outcome, thread_id, answer, judge, run_id, recorded_at)"
                " VALUES (?,?,?,?,?,?,?,?)", (json.dumps(sorted(events)), title, outcome, thread_id,
                                              json.dumps(answer, ensure_ascii=False), judge, run_id, now()))
        return cur.lastrowid

    def add_state_review(self, run_id: int, thread_id: int, decision: str, new_events, *,
                         version_id: int | None = None, note: str | None = None, hollow_lint=(),
                         through_link_id: int | None = None) -> int:
        """One look the state stage took at a thread (M2-6), whatever it decided. Append-only.
        A 'change' names the version it wrote, which must be the thread's current one and
        written by the same run; a 'no_change' names none."""
        self._run(run_id)
        self._live_thread(thread_id)
        if decision not in {"change", "no_change"}:
            raise InvariantError(f"unknown state review decision {decision!r}")
        evs = sorted({int(e) for e in new_events})
        if not evs:
            raise InvariantError("a state review covers at least one new event")
        if decision == "change":
            row = self._one("SELECT thread_id, run_id, superseded_at FROM thread_versions WHERE id = ?", version_id)
            if row is None or row["thread_id"] != thread_id or row["run_id"] != run_id or row["superseded_at"]:
                raise InvariantError(f"a 'change' review names version {version_id}, which is not thread"
                                     f" {thread_id}'s current version written by run {run_id}")
        elif version_id is not None:
            raise InvariantError("a 'no_change' review names no version")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO state_reviews (thread_id, decision, version_id, new_events, note, hollow_lint, run_id,"
                " recorded_at, through_link_id) VALUES (?,?,?,?,?,?,?,?,?)",
                (thread_id, decision, version_id, json.dumps(evs), note, json.dumps(sorted(hollow_lint)), run_id, now(),
                 through_link_id))
        return cur.lastrowid

    def add_assignment_judgment(self, run_id: int, event_id: int, decision: str, candidates: list, *,
                                thread_id: int | None = None, relation: str | None = None,
                                subject_entity_id: int | None = None, confidence: str | None = None,
                                reason: str | None = None, link_id: int | None = None) -> int:
        """Record one assign decision (attach | candidate | none) with the threads that
        were offered. Append-only: accuracy is computed from these rows, whatever later
        corrections do to the links. Writes no change (the link itself is logged)."""
        run = self._run(run_id)
        event = self._live_event(event_id)
        if decision not in ASSIGN_DECISIONS:
            raise InvariantError(f"unknown assign decision {decision!r}")
        offered = _candidate_threads(candidates)
        if confidence is not None and confidence not in CONFIDENCES:
            raise InvariantError(f"unknown confidence {confidence!r}")
        if relation is not None and relation not in FORMAL_RELATIONS:
            raise InvariantError(f"unknown relation {relation!r}")
        if decision == "none":
            if thread_id is not None or relation is not None or subject_entity_id is not None:
                raise InvariantError("a 'none' decision names no thread, relation or subject")
        else:
            if thread_id is None:
                raise InvariantError(f"an {decision!r} decision names a thread")
            if thread_id not in offered:
                raise InvariantError(f"thread {thread_id} was not among the candidates offered")
            thread = self._live_thread(thread_id)
            if decision == "attach":
                if relation not in FORMAL_RELATIONS:
                    raise InvariantError("invariant 6: an attach decision needs an explicit relation")
                if thread["topic_id"] != event["topic_id"]:
                    raise InvariantError("an attach decision needs the thread's home topic; record a candidate")
            subject_entity_id = self._subject_for(run, thread_id, "formal" if decision == "attach" else "candidate",
                                                  subject_entity_id)
        for tid in set(offered):
            self._thread(tid)
        if link_id is not None:
            link = self._one("SELECT event_id, thread_id FROM event_threads WHERE id = ?", link_id)
            if link is None or link["event_id"] != event_id or link["thread_id"] != thread_id:
                raise InvariantError(f"link {link_id} is not a link of event {event_id} to thread {thread_id}")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO assignment_judgments (event_id, candidates, decision, thread_id, relation,"
                " subject_entity_id, confidence, reason, link_id, run_id, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (event_id, json.dumps(candidates), decision, thread_id, relation, subject_entity_id, confidence,
                 reason, link_id, run_id, now()))
        return cur.lastrowid

    def check_narrative(self, topic_id: int, narrative: str) -> list[str]:
        """Invariant 12: every sentence cites [#event] or [T#thread], and every cited
        event or thread belongs to the topic and is live."""
        problems = []
        sentences = narrative_sentences(narrative)
        if not sentences:
            problems.append("the narrative is empty")
        for i, sentence in enumerate(sentences, 1):
            if not ANY_CITATION.search(sentence):
                problems.append(f"sentence {i} cites no event or thread: {sentence!r}")
        for eid in {int(x) for x in CITATION.findall(narrative or "")}:
            row = self._one("SELECT topic_id, retired_at FROM events WHERE id = ?", eid)
            if row is None or row["topic_id"] != topic_id:
                problems.append(f"event {eid} is not an event of topic {topic_id}")
            elif row["retired_at"] is not None:
                problems.append(f"event {eid} was retired")
        for tid in {int(x) for x in THREAD_CITATION.findall(narrative or "")}:
            row = self._one("SELECT topic_id, merged_into FROM threads WHERE id = ?", tid)
            if row is None or row["topic_id"] != topic_id:
                problems.append(f"thread {tid} is not a thread of topic {topic_id}")
            elif row["merged_into"] is not None:
                problems.append(f"thread {tid} was merged into thread {row['merged_into']}")
        return problems

    def add_narrative_proposal(self, run_id: int, topic_id: int, narrative: str, rationale: str,
                               evidence) -> int:
        """Store a model-written narrative revision for the user to decide (invariant 12).
        Writes no change: nothing is current until a human run accepts it."""
        self._run(run_id)
        self._topic(topic_id)
        narrative = (narrative or "").strip()
        if not rationale or not rationale.strip():
            raise InvariantError("a narrative proposal needs a rationale")
        if not isinstance(evidence, (dict, list)):
            raise InvariantError("evidence must be a JSON object or list of event and thread ids")
        problems = self.check_narrative(topic_id, narrative)
        if problems:
            raise InvariantError("invariant 12: " + "; ".join(problems))
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO narrative_proposals (topic_id, narrative, rationale, evidence, run_id, recorded_at)"
                " VALUES (?,?,?,?,?,?)", (topic_id, narrative, rationale.strip(), json.dumps(evidence), run_id, now()))
        return cur.lastrowid

    def decide_narrative_proposal(self, run_id: int, proposal_id: int, decision: str, *,
                                  narrative: str | None = None, rationale: str | None = None) -> int | None:
        """A person decides a proposal, once (human runs only). 'accepted' and 'edited'
        write a confirmed topic version through set_topic_narrative (so the revision is
        logged as narrative_revised) and return its id; 'edited' takes the user's text,
        which is not held to the citation rule. 'rejected' writes no version and no change."""
        self._human(run_id, "deciding a narrative proposal")
        p = self._one("SELECT * FROM narrative_proposals WHERE id = ?", proposal_id)
        if p is None:
            raise InvariantError(f"narrative proposal {proposal_id} does not exist")
        if p["decision"] is not None:
            raise InvariantError(f"invariant 12: proposal {proposal_id} was already {p['decision']}")
        if decision not in PROPOSAL_DECISIONS:
            raise InvariantError(f"unknown proposal decision {decision!r}")
        if decision == "edited":
            if not narrative or not narrative.strip():
                raise InvariantError("an edited proposal needs the edited narrative")
            if narrative.strip() == p["narrative"]:
                raise InvariantError("the edited narrative is unchanged; accept the proposal instead")
        elif narrative is not None:
            raise InvariantError(f"a narrative text is given only when the decision is 'edited', not {decision!r}")
        version_id = None
        with self.tx():
            if decision != "rejected":
                version_id = self.set_topic_narrative(
                    run_id, p["topic_id"], narrative if decision == "edited" else p["narrative"],
                    rationale=rationale or f"proposal {proposal_id} {decision}: {p['rationale']}", confirmed=True)
            self.con.execute("UPDATE narrative_proposals SET decision = ?, decided_at = ?, decided_run_id = ?,"
                             " version_id = ? WHERE id = ?", (decision, now(), run_id, version_id, proposal_id))
        return version_id

    # ------------------------------------------------- M1 pipeline state --
    # Judgments about facts (triage, merges, entity matches) and operational
    # state. None of these rewrite a raw item.
    def source_ok(self, source_id: int, *, cursor: str | None, items: int) -> None:
        ts = now()
        with self.tx():
            self.con.execute(
                "INSERT INTO source_state (source_id, cursor, last_ok_at, fail_streak, items_last_run)"
                " VALUES (?,?,?,0,?) ON CONFLICT(source_id) DO UPDATE SET"
                " cursor = MAX(COALESCE(cursor, ''), COALESCE(excluded.cursor, '')),"
                " last_ok_at = excluded.last_ok_at, fail_streak = 0, items_last_run = excluded.items_last_run",
                (source_id, cursor, ts, items))

    def source_failed(self, source_id: int, error: str) -> int:
        """Record a failure; returns the number of consecutive failed runs."""
        ts = now()
        with self.tx():
            self.con.execute(
                "INSERT INTO source_state (source_id, last_error, last_error_at, fail_streak, items_last_run)"
                " VALUES (?,?,?,1,0) ON CONFLICT(source_id) DO UPDATE SET last_error = excluded.last_error,"
                " last_error_at = excluded.last_error_at, fail_streak = fail_streak + 1, items_last_run = 0",
                (source_id, error[:500], ts))
        return self._one("SELECT fail_streak FROM source_state WHERE source_id = ?", source_id)[0]

    def add_entity(self, name: str, kind: str, aliases: list[str], *, origin: str,
                   run_id: int | None = None) -> int:
        """Insert an entity if its name is new; returns its id either way."""
        name = name.strip()
        if not name:
            raise InvariantError("an entity needs a name")
        if kind not in ENTITY_KINDS:
            raise InvariantError(f"unknown entity kind {kind!r}")
        if origin not in {"seed", "triage", "discover"}:
            raise InvariantError(f"unknown entity origin {origin!r}")
        als = {a.strip() for a in aliases if a and a.strip()}
        if f"~{name}" not in als:          # a guarded form of the name replaces the plain one
            als.add(name)
        if run_id is not None:
            self._run(run_id)
        with self.tx():
            self.con.execute(
                "INSERT OR IGNORE INTO entities (name, kind, aliases, origin, run_id, created_at) VALUES (?,?,?,?,?,?)",
                (name, kind, json.dumps(sorted(als)), origin, run_id, now()))
        return self._one("SELECT id FROM entities WHERE name = ?", name)["id"]

    def set_entity_aliases(self, run_id: int, entity_id: int, aliases: list[str], *,
                           reason: str | None = None) -> bool:
        """Replace an entity's alias list. The previous list goes to the change log
        (entity_revised, weight 0) under the run that proposed the change. Returns
        False when nothing changed."""
        self._run(run_id)
        row = self._one("SELECT * FROM entities WHERE id = ?", entity_id)
        if row is None:
            raise InvariantError(f"entity {entity_id} does not exist")
        new = sorted({a.strip() for a in aliases if isinstance(a, str) and a.strip()})
        if not new:
            raise InvariantError(f"entity {entity_id} needs at least one alias")
        old = json.loads(row["aliases"])
        if new == sorted(old):
            return False
        with self.tx():
            self.con.execute("UPDATE entities SET aliases = ? WHERE id = ?", (json.dumps(new), entity_id))
            self.log_change(run_id, "entity_revised", detail={"entity_id": entity_id, "name": row["name"],
                                                              "aliases": new, "before": old, "reason": reason})
        return True

    def set_item_entities(self, raw_item_id: int, entity_ids) -> None:
        with self.tx():
            self.con.executemany("INSERT OR IGNORE INTO item_entities (raw_item_id, entity_id) VALUES (?,?)",
                                 [(raw_item_id, e) for e in set(entity_ids)])

    def replace_item_entities(self, add: list[tuple[int, int]], remove: list[tuple[int, int]]) -> None:
        """Re-matching (entities.rematch): item_entities is derived from the strings, so a
        match the current matcher no longer finds is deleted. One transaction."""
        with self.tx():
            self.con.executemany("DELETE FROM item_entities WHERE raw_item_id = ? AND entity_id = ?", remove)
            self.con.executemany("INSERT OR IGNORE INTO item_entities (raw_item_id, entity_id) VALUES (?,?)", add)

    def put_vectors(self, model: str, rows: list[tuple[int, bytes]]) -> None:
        with self.tx():
            self.con.executemany("INSERT OR REPLACE INTO item_vectors (raw_item_id, model, vector) VALUES (?,?,?)",
                                 [(i, model, v) for i, v in rows])

    def add_triage(self, run_id: int, raw_item_id: int, *, is_event: bool, topic_id: int | None,
                   claim_type: str | None, cites: str | None, title: str | None, reason: str | None,
                   coverage: bool = False) -> None:
        self._run(run_id)
        if topic_id is not None:
            self._topic(topic_id)
        if claim_type is not None and claim_type not in CLAIM_TYPES:
            raise InvariantError(f"unknown claim type {claim_type!r}")
        with self.tx():
            self.con.execute(
                "INSERT INTO item_triage (raw_item_id, is_event, topic_id, claim_type, cites, title, reason, run_id,"
                " recorded_at, coverage) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (raw_item_id, int(is_event), topic_id, claim_type, cites, title, reason, run_id, now(),
                 int(bool(coverage) and not is_event)))

    def add_merge_judgment(self, run_id: int, a: int, b: int, similarity: float, same: bool,
                           reason: str | None) -> None:
        self._run(run_id)
        with self.tx():
            self.con.execute(
                "INSERT INTO merge_judgments (item_a, item_b, similarity, same_event, reason, run_id, recorded_at)"
                " VALUES (?,?,?,?,?,?,?)", (a, b, similarity, int(same), reason, run_id, now()))

    def add_topic_suggestion(self, run_id: int, raw_item_id: int, name: str, domain: str | None,
                             reason: str | None) -> None:
        self._run(run_id)
        with self.tx():
            self.con.execute(
                "INSERT INTO topic_suggestions (raw_item_id, domain, name, reason, run_id, recorded_at)"
                " VALUES (?,?,?,?,?,?)", (raw_item_id, domain, name, reason, run_id, now()))

    def log_llm_call(self, *, run_id: int | None, tier: str, model: str, prompt_name: str, prompt_version: str,
                     input_hash: str, output: str | None, ok: bool, input_tokens: int | None = None,
                     output_tokens: int | None = None, cost_usd: float | None = None,
                     duration_ms: int | None = None, error: str | None = None, variant: str = "",
                     served_model: str | None = None) -> int:
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO llm_calls (run_id, tier, model, prompt_name, prompt_version, input_hash, output,"
                " input_tokens, output_tokens, cost_usd, duration_ms, ok, error, created_at, variant, served_model)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, tier, model, prompt_name, prompt_version, input_hash, output, input_tokens, output_tokens,
                 cost_usd, duration_ms, int(ok), error, now(), variant or "", served_model))
        return cur.lastrowid

    # ------------------------------------------------- M3-1: runs, series --
    def set_run_cli_version(self, run_id: int, version: str | None) -> None:
        self._run(run_id)
        with self.tx():
            self.con.execute("UPDATE runs SET cli_version = ? WHERE id = ?", (version, run_id))

    def note_run_stop(self, run_id: int, reason: str) -> int:
        """Record that an invocation of an open run stopped early (usage limit, budget, sign-in).
        Returns how many times this run has stopped: each stop is one invocation in a row."""
        run = self._run(run_id)
        if run["ended_at"] is not None:
            raise ValueError(f"run {run_id} has ended")
        try:
            note = json.loads(run["note"] or "{}")
        except json.JSONDecodeError:
            note = {"text": run["note"]}
        if not isinstance(note, dict):
            note = {"text": note}
        note.setdefault("stops", []).append({"at": now(), "reason": reason[:300]})
        with self.tx():
            self.con.execute("UPDATE runs SET note = ? WHERE id = ?", (json.dumps(note), run_id))
        return len(note["stops"])

    def add_collection_gap(self, run_id: int, from_at: str, to_at: str, hours: float) -> int:
        """More than GAP_HOURS between successful daily runs, closed by run_id (plan 8.3). Once per run."""
        self._run(run_id)
        with self.tx():
            cur = self.con.execute("INSERT OR IGNORE INTO collection_gaps (from_at, to_at, hours, run_id)"
                                   " VALUES (?,?,?,?)", (from_at, to_at, round(hours, 1), run_id))
        return cur.lastrowid

    def ensure_series(self, run_id: int | None, judge_model: str, prompt_versions: dict[str, str],
                      note: str | None = None) -> int:
        """The open series if it has this judge model and these scored prompt versions; otherwise
        close it and open a new one (plan 8.3). Returns the series id."""
        versions = json.dumps(dict(sorted(prompt_versions.items())), sort_keys=True)
        with self.tx():
            cur = self.con.execute("SELECT id, judge_model, prompt_versions FROM series WHERE ended_at IS NULL").fetchone()
            if cur and cur["judge_model"] == judge_model and cur["prompt_versions"] == versions:
                return cur["id"]
            t = now()
            if cur:
                self.con.execute("UPDATE series SET ended_at = ? WHERE id = ?", (t, cur["id"]))
            new = self.con.execute("INSERT INTO series (judge_model, prompt_versions, started_at, started_run_id, note)"
                                   " VALUES (?,?,?,?,?)", (judge_model, versions, t, run_id, note))
        return new.lastrowid

    # ------------------------------------------------------- M3 judgments --
    # Invariants 14-19 (M2+ plan 6.2). Statements are fixed when written; outcomes and probabilities
    # are new rows. A scored judgment is written only by a daily or weekly run, never about a
    # backfill event, and never about a target that is already decided.

    def _scoring_run(self, run_id: int) -> sqlite3.Row:
        run = self._run(run_id)
        if run["kind"] not in SCORING_RUN_KINDS:
            raise InvariantError(f"invariant 15: a {run['kind']} run writes no scored judgment")
        return run

    def _open_series(self, series_id: int) -> sqlite3.Row:
        row = self._one("SELECT * FROM series WHERE id = ?", series_id)
        if row is None:
            raise InvariantError(f"series {series_id} does not exist")
        if row["ended_at"] is not None:
            raise InvariantError(f"invariant 14: series {series_id} has ended")
        return row

    def _target(self, kind: str, target_id: int) -> sqlite3.Row:
        if kind not in JUDGMENT_TARGETS:
            raise InvariantError(f"unknown target kind {kind!r}")
        row = self._one(f"SELECT * FROM {JUDGMENT_TARGETS[kind]} WHERE id = ?", target_id)
        if row is None:
            raise InvariantError(f"{kind} {target_id} does not exist")
        return row

    def target_status(self, kind: str, target_id: int) -> str:
        """The latest outcome of a claim, expectation or prediction; 'open' when none."""
        row = self._one("SELECT status FROM outcomes WHERE target_kind = ? AND target_id = ? ORDER BY id DESC LIMIT 1",
                        kind, target_id)
        return row["status"] if row else "open"

    def open_expectations(self, thread_id: int) -> list[sqlite3.Row]:
        rows = self.con.execute("SELECT * FROM expectations WHERE thread_id = ? ORDER BY id", (thread_id,)).fetchall()
        return [r for r in rows if self.target_status("expectation", r["id"]) == "open"]

    def add_claim(self, run_id: int, event_id: int, statement: str, kind: str, criteria: str, close_after: str,
                  origins: int, *, named_date: str | None = None) -> int:
        self._scoring_run(run_id)
        event = self._live_event(event_id)
        if event["is_backfill"]:
            raise InvariantError(f"invariant 15: event {event_id} is backfill")
        if event["status"] != "unverified":
            raise InvariantError(f"a claim is written for an unverified event; event {event_id} is {event['status']}")
        if kind not in CLAIM_KINDS:
            raise InvariantError(f"unknown claim kind {kind!r}")
        if not statement.strip() or not criteria.strip() or origins < 1:
            raise InvariantError("a claim needs a statement, criteria and at least one origin")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO claims (event_id, statement, kind, named_date, criteria, close_after, origins, run_id,"
                " recorded_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (event_id, statement, kind, named_date, criteria, close_after, origins, run_id, now()))
        return cur.lastrowid

    def add_expectation(self, run_id: int, thread_id: int, statement: str, due: str, criteria: str, *,
                        version_id: int | None = None) -> int:
        self._scoring_run(run_id)
        self._live_thread(thread_id)
        if not statement.strip() or not due.strip() or not criteria.strip():
            raise InvariantError("an expectation needs a statement, a due date and criteria")
        if len(self.open_expectations(thread_id)) >= MAX_OPEN_EXPECTATIONS:
            raise InvariantError(f"thread {thread_id} already has {MAX_OPEN_EXPECTATIONS} open expectations")
        if version_id is None:
            cur = self._one("SELECT id FROM thread_versions WHERE thread_id = ? AND superseded_at IS NULL", thread_id)
            version_id = cur["id"] if cur else None
        elif not self._one("SELECT 1 FROM thread_versions WHERE id = ? AND thread_id = ?", version_id, thread_id):
            raise InvariantError(f"version {version_id} is not a version of thread {thread_id}")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO expectations (thread_id, version_id, statement, due, criteria, run_id, recorded_at)"
                " VALUES (?,?,?,?,?,?,?)", (thread_id, version_id, statement, due, criteria, run_id, now()))
        return cur.lastrowid

    def add_market_question(self, source: str, external_id: str, question: str, close_at: str, matched,
                            *, url: str | None = None) -> int:
        """Fetched by code (M3-7). Returns the id, existing or new."""
        with self.tx():
            self.con.execute(
                "INSERT OR IGNORE INTO market_questions (source, external_id, question, url, close_at, matched,"
                " recorded_at) VALUES (?,?,?,?,?,?,?)",
                (source, external_id, question, url, close_at, json.dumps(matched), now()))
        return self._one("SELECT id FROM market_questions WHERE source = ? AND external_id = ?",
                         source, external_id)["id"]

    def add_market_price(self, run_id: int, market_question_id: int, price: float) -> int:
        """The market's price of "Yes", read by code only after the blind probability was committed (M3-7)."""
        self._scoring_run(run_id)
        if isinstance(price, bool) or not isinstance(price, (int, float)) or not 0 <= price <= 1:
            raise InvariantError(f"a market price is between 0 and 1, not {price!r}")
        pred = self._one("SELECT id FROM predictions WHERE market_question_id = ?", market_question_id)
        if pred is None or not self._one("SELECT 1 FROM forecasts WHERE target_kind = 'prediction' AND target_id = ?"
                                         " AND blind = 1", pred["id"]):
            raise InvariantError(f"market question {market_question_id}: no price before a blind probability")
        with self.tx():
            cur = self.con.execute("INSERT INTO market_prices (market_question_id, price, fetched_at, run_id)"
                                   " VALUES (?,?,?,?)", (market_question_id, float(price), now(), run_id))
        return cur.lastrowid

    def add_prediction(self, run_id: int, kind: str, statement: str, due: str, criteria: str, *,
                       topic_id: int | None = None, market_question_id: int | None = None) -> int:
        self._scoring_run(run_id)
        if kind not in ("direction", "market") or (kind == "market") != (market_question_id is not None):
            raise InvariantError("a market prediction names its market question; a direction names none")
        if topic_id is not None:
            self._topic(topic_id)
        if not statement.strip() or not due.strip() or not criteria.strip():
            raise InvariantError("a prediction needs a statement, a due date and criteria")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO predictions (kind, topic_id, market_question_id, statement, due, criteria, run_id,"
                " recorded_at) VALUES (?,?,?,?,?,?,?,?)",
                (kind, topic_id, market_question_id, statement, due, criteria, run_id, now()))
        return cur.lastrowid

    def add_forecast(self, run_id: int, target_kind: str, target_id: int, probability: float, *, series_id: int,
                     arm: str, rationale: str | None = None, origins_seen: int | None = None,
                     market_price: float | None = None, blind: bool = True) -> int:
        """A probability for an open claim, expectation or prediction (invariants 14, 15, 19).
        The first row per target and arm is the commitment."""
        self._scoring_run(run_id)
        self._open_series(series_id)
        target = self._target(target_kind, target_id)
        if arm not in ARMS:
            raise InvariantError(f"invariant 14: unknown arm {arm!r}")
        if not isinstance(probability, (int, float)) or not 0.01 <= probability <= 0.99:
            raise InvariantError(f"a probability is between 0.01 and 0.99, not {probability!r}")
        status = self.target_status(target_kind, target_id)
        if status != "open":
            raise InvariantError(f"invariant 15: {target_kind} {target_id} is already {status}")
        if target_kind == "claim" and self._event(target["event_id"])["is_backfill"]:
            raise InvariantError(f"invariant 15: claim {target_id} is about a backfill event")
        market = target_kind == "prediction" and target["kind"] == "market"
        if market_price is not None and not market:
            raise InvariantError("only a market prediction records a market price")
        if not blind:
            # M3-7: a review that saw the market price follows a blind commitment and names the price seen.
            if not market or market_price is None:
                raise InvariantError("only a market prediction is forecast with the price in view, and names it")
            if not self._one("SELECT 1 FROM forecasts WHERE target_kind = 'prediction' AND target_id = ? AND arm = ?"
                             " AND blind = 1", target_id, arm):
                raise InvariantError(f"prediction {target_id}: the blind probability comes before the price")
        elif market and (market_price is not None or self._one(
                "SELECT 1 FROM market_prices WHERE market_question_id = ?", target["market_question_id"])):
            raise InvariantError(f"prediction {target_id}: a blind probability is given before any price is read")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO forecasts (target_kind, target_id, probability, rationale, origins_seen, market_price,"
                " blind, series_id, arm, run_id, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (target_kind, target_id, float(probability), rationale, origins_seen, market_price, int(blind),
                 series_id, arm, run_id, now()))
        return cur.lastrowid

    def set_outcome(self, run_id: int, target_kind: str, target_id: int, status: str, reason: str, *,
                    event_id: int | None = None, by_code: bool = False, evidence_at: str | None = None) -> int:
        """What became of a claim, expectation or prediction. Decided targets stay decided, except
        that a closed claim can reopen; a human run (a correction) may set any status. A withdrawn
        expectation cites an event of its thread (invariant 17); a status that an event decided
        names that event, and evidence_at (when the evidence was first fetched; by default the
        event's first_seen_at) decides whether the outcome is scored (scored_forecasts)."""
        run = self._run(run_id)
        if run["kind"] not in SCORING_RUN_KINDS | {"human"}:
            raise InvariantError(f"invariant 15: a {run['kind']} run decides no outcome")
        target = self._target(target_kind, target_id)
        if status not in OUTCOME_STATUSES[target_kind]:
            raise InvariantError(f"{target_kind} status {status!r} is not one of {sorted(OUTCOME_STATUSES[target_kind])}")
        if not reason.strip():
            raise InvariantError("an outcome needs a reason")
        current = self.target_status(target_kind, target_id)
        if run["kind"] == "human":
            if status == current:
                raise InvariantError(f"{target_kind} {target_id} is already {current}")
        elif status == "open":
            if not (target_kind == "claim" and current == "closed"):
                raise InvariantError(f"only a closed claim reopens; {target_kind} {target_id} is {current}")
        elif current != "open":
            raise InvariantError(f"{target_kind} {target_id} is already {current}")
        if status in EVENT_DECIDED and event_id is None:
            raise InvariantError(f"a {target_kind} {status} names the event that decided it")
        if target_kind == "prediction" and target["kind"] == "market" and run["kind"] != "human" \
                and (not by_code or event_id is not None):
            raise InvariantError(f"prediction {target_id}: a market question is resolved by its market, in code")
        if event_id is not None:
            evidence_at = evidence_at or self._live_event(event_id)["first_seen_at"]
        if target_kind == "expectation" and status in ("withdrawn", "met") and event_id is not None \
                and event_id not in self.thread_event_ids(target["thread_id"]):
            raise InvariantError(f"invariant 17: event {event_id} is not in thread {target['thread_id']}")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO outcomes (target_kind, target_id, status, reason, event_id, by_code, run_id, recorded_at,"
                " evidence_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (target_kind, target_id, status, reason, event_id, int(by_code), run_id, now(), evidence_at))
            if target_kind == "claim" and status in ("confirmed", "denied"):
                ev = self._event(target["event_id"])
                self.log_change(run_id, "claim_resolved", domain_id=ev["domain_id"], topic_id=ev["topic_id"],
                                event_id=target["event_id"],
                                detail={"claim_id": target_id, "status": status, "by_event": event_id})
        return cur.lastrowid

    def add_resolution_check(self, run_id: int, event_id: int, target_kind: str, target_id: int, through_item: int,
                             outcome: str, reason: str) -> int:
        """One judgment of the resolver on one pairing, "unrelated" included (M3-4)."""
        self._scoring_run(run_id)
        self._event(event_id)
        self._target(target_kind, target_id)
        allowed = {"claim": {"confirmed", "denied", "unrelated"}, "expectation": {"met", "missed", "unrelated"},
                   "prediction": {"true", "false", "unrelated"}}
        if target_kind not in allowed or outcome not in allowed[target_kind]:
            raise InvariantError(f"a {target_kind} resolves as one of {sorted(allowed.get(target_kind, ()))}")
        if target_kind == "prediction" and self._target("prediction", target_id)["kind"] != "direction":
            raise InvariantError(f"prediction {target_id}: a market question is resolved by its market, not from news")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO resolution_checks (event_id, target_kind, target_id, through_item, outcome, reason, run_id,"
                " recorded_at) VALUES (?,?,?,?,?,?,?,?)",
                (event_id, target_kind, target_id, through_item, outcome, reason, run_id, now()))
        return cur.lastrowid

    def account_expectations(self, run_id: int, thread_id: int, keep: list[int],
                             withdraw: list[tuple[int, int, str]]) -> dict[int, str]:
        """Invariant 17: every open expectation of the thread is kept or withdrawn, none left out.
        withdraw: (expectation, event cited, reason). A withdrawal citing an event marked against
        that expectation is recorded as missed: the deep path does not get to withdraw a miss.
        Returns {expectation: status written}."""
        self._scoring_run(run_id)
        open_ids = {x["id"] for x in self.open_expectations(thread_id)}
        named = list(keep) + [w[0] for w in withdraw]
        if len(named) != len(set(named)):
            raise InvariantError("invariant 17: an expectation is both kept and withdrawn, or named twice")
        if set(named) != open_ids:
            missing, extra = sorted(open_ids - set(named)), sorted(set(named) - open_ids)
            raise InvariantError("invariant 17: " + "; ".join(
                ([f"open expectations {missing} are not accounted for"] if missing else [])
                + ([f"{extra} are not open expectations of thread {thread_id}"] if extra else [])))
        out = {}
        with self.tx():
            for xid, event_id, reason in withdraw:
                against = self._one("SELECT 1 FROM surprise_marks WHERE event_id = ? AND expectation_id = ?"
                                    " AND mark = 'against'", event_id, xid)
                status = "missed" if against else "withdrawn"
                self.set_outcome(run_id, "expectation", xid, status, reason, event_id=event_id)
                out[xid] = status
        return out

    def add_deep_review(self, run_id: int, thread_id: int, decision: str, items: list[tuple[int, str]], *,
                        version_id: int | None = None, rationale: str | None = None) -> int:
        """The deep path took this thread for these queued (event, reason) items (M3-6)."""
        self._scoring_run(run_id)
        self._live_thread(thread_id)
        if decision == "change" and not self._one(
                "SELECT 1 FROM thread_versions WHERE id = ? AND thread_id = ? AND run_id = ?",
                version_id, thread_id, run_id):
            raise InvariantError(f"a 'change' names a version of thread {thread_id} written by run {run_id}")
        with self.tx():
            rid = self.con.execute(
                "INSERT INTO deep_reviews (thread_id, decision, version_id, rationale, run_id, recorded_at)"
                " VALUES (?,?,?,?,?,?)", (thread_id, decision, version_id, rationale, run_id, now())).lastrowid
            self.con.executemany("INSERT INTO deep_review_events (review_id, event_id, thread_id, reason)"
                                 " VALUES (?,?,?,?)", [(rid, e, thread_id, why) for e, why in items])
        return rid

    def version_at(self, thread_id: int, at: str) -> sqlite3.Row | None:
        """The version of a thread that was current at a moment."""
        return self._one("SELECT * FROM thread_versions WHERE thread_id = ? AND recorded_at < ?"
                         " AND (superseded_at IS NULL OR superseded_at >= ?) ORDER BY id DESC LIMIT 1",
                         thread_id, at, at)

    def add_surprise_mark(self, run_id: int, event_id: int, thread_id: int, mark: str, reason: str, *,
                          series_id: int, expectation_id: int | None = None, after_gap: bool = False,
                          version_id: int | None = None) -> int:
        """Compare a new event with the thread version current when it was first seen (invariants 8, 15)."""
        self._scoring_run(run_id)
        self._open_series(series_id)
        event = self._live_event(event_id)
        thread = self._live_thread(thread_id)
        if event["is_backfill"]:
            raise InvariantError(f"invariant 15: event {event_id} is backfill")
        if event_id not in self.thread_event_ids(thread_id):
            raise InvariantError(f"event {event_id} is not in thread {thread_id}")
        if mark not in SURPRISE_MARKS:
            raise InvariantError(f"unknown mark {mark!r}")
        if not reason.strip():
            raise InvariantError("a mark needs a reason")
        if version_id is None:
            v = self.version_at(thread_id, event["first_seen_at"])
            if v is None:
                raise InvariantError(f"invariant 8: thread {thread_id} had no version before event {event_id}"
                                     " was first seen")
        else:
            v = self._one("SELECT * FROM thread_versions WHERE id = ? AND thread_id = ?", version_id, thread_id)
            if v is None:
                raise InvariantError(f"version {version_id} is not a version of thread {thread_id}")
        if v["recorded_at"] >= event["first_seen_at"]:
            raise InvariantError(f"invariant 8: version {v['id']} was written at {v['recorded_at']}, not before"
                                 f" event {event_id} was first seen ({event['first_seen_at']})")
        if mark in ("against", "beyond") and expectation_id is None:
            raise InvariantError(f"a mark of {mark!r} names the expectation concerned")
        if mark == "unanticipated" and expectation_id is not None:
            raise InvariantError("an unanticipated event names no expectation")
        if expectation_id is not None:
            exp = self._target("expectation", expectation_id)
            if exp["thread_id"] != thread_id:
                raise InvariantError(f"expectation {expectation_id} is not of thread {thread_id}")
            if exp["recorded_at"] >= event["first_seen_at"]:
                raise InvariantError(f"invariant 8: expectation {expectation_id} was recorded after event"
                                     f" {event_id} was first seen")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO surprise_marks (event_id, thread_id, version_id, mark, expectation_id, reason, after_gap,"
                " series_id, run_id, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (event_id, thread_id, v["id"], mark, expectation_id, reason, int(after_gap), series_id, run_id, now()))
            if mark != "expected":
                self.log_change(run_id, "surprise", domain_id=thread["domain_id"], topic_id=thread["topic_id"],
                                thread_id=thread_id, event_id=event_id,
                                detail={"mark_id": cur.lastrowid, "mark": mark, "after_gap": bool(after_gap)})
        return cur.lastrowid

    def set_mark_outcome(self, run_id: int, mark_id: int, version_id: int | None) -> None:
        """Whether a mark forced a new thread version: filled in by code after the deep path."""
        self._run(run_id)
        mark = self._one("SELECT * FROM surprise_marks WHERE id = ?", mark_id)
        if mark is None:
            raise InvariantError(f"mark {mark_id} does not exist")
        if version_id is not None and not self._one(
                "SELECT 1 FROM thread_versions WHERE id = ? AND thread_id = ? AND id > ?",
                version_id, mark["thread_id"], mark["version_id"]):
            raise InvariantError(f"version {version_id} is not a later version of thread {mark['thread_id']}")
        with self.tx():
            self.con.execute("INSERT INTO mark_outcomes (mark_id, forced_change, version_id, run_id, recorded_at)"
                             " VALUES (?,?,?,?,?)", (mark_id, int(version_id is not None), version_id, run_id, now()))

    def _check_cases(self, cases) -> list[tuple]:
        rows = []
        for c in cases:
            thread_id, event_id, verdict = c.get("thread_id"), c.get("event_id"), c.get("verdict")
            if verdict not in ("supports", "contradicts"):
                raise InvariantError(f"a case supports or contradicts a pattern, not {verdict!r}")
            if thread_id is None and event_id is None:
                raise InvariantError("a pattern case names a thread or an event")
            if thread_id is not None:
                self._thread(thread_id)
            if event_id is not None:
                self._event(event_id)
            rows.append((thread_id, event_id, verdict, c.get("note")))
        return rows

    def add_pattern(self, run_id: int, statement: str, scope: dict, cases: list[dict]) -> int:
        """A regularity in the AI's words, with the cases that support it (at least one)."""
        self._scoring_run(run_id)
        if not statement.strip():
            raise InvariantError("a pattern needs a statement")
        rows = self._check_cases(cases)
        if not any(r[2] == "supports" for r in rows):
            raise InvariantError("a new pattern cites at least one supporting case")
        ts = now()
        with self.tx():
            pid = self.con.execute("INSERT INTO patterns (recorded_at, run_id) VALUES (?,?)", (ts, run_id)).lastrowid
            self.con.execute("INSERT INTO pattern_versions (pattern_id, statement, scope, status, run_id, recorded_at)"
                             " VALUES (?,?,?,?,?,?)", (pid, statement, json.dumps(scope), "active", run_id, ts))
            self.con.executemany("INSERT INTO pattern_evidence (pattern_id, thread_id, event_id, verdict, note, run_id,"
                                 " recorded_at) VALUES (?,?,?,?,?,?,?)",
                                 [(pid, *r, run_id, ts) for r in rows])
        return pid

    def revise_pattern(self, run_id: int, pattern_id: int, *, statement: str | None = None, scope: dict | None = None,
                       status: str | None = None, reason: str) -> int:
        self._run(run_id)
        cur = self._one("SELECT * FROM pattern_versions WHERE pattern_id = ? AND superseded_at IS NULL", pattern_id)
        if cur is None:
            raise InvariantError(f"pattern {pattern_id} does not exist")
        status = status or cur["status"]
        if status not in ("active", "retired"):
            raise InvariantError(f"unknown pattern status {status!r}")
        ts = now()
        with self.tx():
            self.con.execute("UPDATE pattern_versions SET superseded_at = ? WHERE id = ?", (ts, cur["id"]))
            new = self.con.execute(
                "INSERT INTO pattern_versions (pattern_id, statement, scope, status, reason, run_id, recorded_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (pattern_id, statement or cur["statement"], json.dumps(scope) if scope is not None else cur["scope"],
                 status, reason, run_id, ts))
        return new.lastrowid

    def add_pattern_evidence(self, run_id: int, pattern_id: int, cases: list[dict]) -> None:
        self._scoring_run(run_id)
        if not self._one("SELECT 1 FROM patterns WHERE id = ?", pattern_id):
            raise InvariantError(f"pattern {pattern_id} does not exist")
        rows = self._check_cases(cases)
        ts = now()
        with self.tx():
            self.con.executemany("INSERT INTO pattern_evidence (pattern_id, thread_id, event_id, verdict, note, run_id,"
                                 " recorded_at) VALUES (?,?,?,?,?,?,?)", [(pattern_id, *r, run_id, ts) for r in rows])

    def add_pattern_use(self, run_id: int, pattern_id: int, forecast_id: int, pattern_said: str, history_said: str,
                        chose: str) -> int:
        """Invariant 19: only the memory arm sees patterns, so only its forecasts record a use."""
        self._scoring_run(run_id)
        f = self._one("SELECT arm FROM forecasts WHERE id = ?", forecast_id)
        if f is None:
            raise InvariantError(f"forecast {forecast_id} does not exist")
        if f["arm"] != "memory":
            raise InvariantError("invariant 19: a no_memory forecast saw no pattern")
        if not self._one("SELECT 1 FROM pattern_versions WHERE pattern_id = ? AND superseded_at IS NULL"
                         " AND status = 'active'", pattern_id):
            raise InvariantError(f"pattern {pattern_id} is not active")
        if chose not in ("pattern", "history"):
            raise InvariantError(f"chose is 'pattern' or 'history', not {chose!r}")
        with self.tx():
            cur = self.con.execute(
                "INSERT INTO pattern_uses (pattern_id, forecast_id, pattern_said, history_said, chose, run_id,"
                " recorded_at) VALUES (?,?,?,?,?,?,?)",
                (pattern_id, forecast_id, pattern_said, history_said, chose, run_id, now()))
        return cur.lastrowid

    def add_record_digest(self, run_id: int, series_id: int, text: str, figures: dict) -> int:
        self._scoring_run(run_id)
        self._open_series(series_id)
        with self.tx():
            cur = self.con.execute("INSERT INTO record_digests (series_id, text, figures, run_id, recorded_at)"
                                   " VALUES (?,?,?,?,?)", (series_id, text, json.dumps(figures), run_id, now()))
        return cur.lastrowid

    def stage_start(self, run_id: int, stage: str) -> None:
        with self.tx():
            self.con.execute("INSERT OR REPLACE INTO run_stages (run_id, stage, started_at) VALUES (?,?,?)",
                             (run_id, stage, now()))

    def stage_end(self, run_id: int, stage: str, counts: dict, error: str | None = None) -> None:
        with self.tx():
            self.con.execute("UPDATE run_stages SET ended_at = ?, counts = ?, error = ? WHERE run_id = ? AND stage = ?",
                             (now(), json.dumps(counts), error, run_id, stage))


# ------------------------------------------------------------------- check --
def check(con: sqlite3.Connection) -> list[str]:
    """Re-verify every invariant over the whole database. Returns violations."""
    v: list[str] = []
    q = lambda sql, *a: con.execute(sql, a).fetchall()  # noqa: E731

    # 1. Facts are immutable: the stored hash still matches the stored text.
    for r in q("SELECT id, title, summary, content, content_hash FROM raw_items"):
        if content_hash(r["title"], r["summary"], r["content"]) != r["content_hash"]:
            v.append(f"[1] raw item {r['id']} no longer matches its content hash")

    # 2. Append-only versions: at most one current version, older ones stamped.
    for table, key in (("topic_versions", "topic_id"), ("thread_versions", "thread_id")):
        for r in q(f"SELECT {key} k, COUNT(*) n FROM {table} WHERE superseded_at IS NULL GROUP BY {key} HAVING n > 1"):
            v.append(f"[2] {key} {r['k']} has {r['n']} current versions in {table}")
        for r in q(f"SELECT a.id FROM {table} a WHERE a.superseded_at IS NOT NULL AND NOT EXISTS"
                   f" (SELECT 1 FROM {table} b WHERE b.{key} = a.{key} AND b.recorded_at >= a.superseded_at)"):
            v.append(f"[2] {table} row {r['id']} is superseded but nothing replaced it")

    # 3. One event per raw item.
    for r in q("SELECT raw_item_id, COUNT(*) n FROM event_sources GROUP BY raw_item_id HAVING n > 1"):
        v.append(f"[3] raw item {r['raw_item_id']} backs {r['n']} events")

    # 4. Every event has at least one source. An event merged into another (invariant
    # 13) handed its sources to the survivor; the [13] checks below cover it.
    for r in q("SELECT e.id FROM events e WHERE e.merged_into IS NULL"
               " AND NOT EXISTS (SELECT 1 FROM event_sources s WHERE s.event_id = e.id)"):
        v.append(f"[4] event {r['id']} has no source")

    # 5. Every thread state point cites an event of that thread (all versions).
    links: dict[int, set[int]] = {}
    for r in q("SELECT thread_id, event_id FROM event_threads WHERE invalidated_at IS NULL"):
        links.setdefault(r["thread_id"], set()).add(r["event_id"])
    all_links: dict[int, set[int]] = {}
    for r in q("SELECT thread_id, event_id FROM event_threads"):
        all_links.setdefault(r["thread_id"], set()).add(r["event_id"])
    merged_threads = {r[0] for r in q("SELECT id FROM threads WHERE merged_into IS NOT NULL")}
    for r in q("SELECT id, thread_id, state_points, superseded_at FROM thread_versions"):
        # A merged thread's last version is history, like a superseded one.
        pool = links if r["superseded_at"] is None and r["thread_id"] not in merged_threads else all_links
        for i, point in enumerate(json.loads(r["state_points"]), 1):
            cited = [int(x) for x in CITATION.findall(point)]
            for other in JUDGMENT_CITATION.findall(point):
                v.append(f"[18] thread {r['thread_id']} version {r['id']} point {i} cites {other}, not an event")
            if not cited:
                v.append(f"[5] thread {r['thread_id']} version {r['id']} point {i} cites no event")
            for eid in cited:
                if eid not in pool.get(r["thread_id"], set()):
                    v.append(f"[5] thread {r['thread_id']} version {r['id']} point {i} cites event {eid},"
                             " which is not in the thread")

    # 6. Formal vs candidate links.
    for r in q("SELECT id, kind, relation FROM event_threads"):
        if r["kind"] not in LINK_KINDS:
            v.append(f"[6] link {r['id']} has unknown kind {r['kind']!r}")
        elif r["kind"] == "formal" and r["relation"] not in FORMAL_RELATIONS:
            v.append(f"[6] formal link {r['id']} has no explicit relation")
    for r in q("SELECT l.event_id, COUNT(*) n FROM event_threads l JOIN threads th ON th.id = l.thread_id"
               " WHERE l.kind = 'formal' AND l.invalidated_at IS NULL AND th.status != 'rejected'"
               " AND th.merged_into IS NULL GROUP BY l.event_id HAVING n > 1"):
        v.append(f"[6] event {r['event_id']} belongs formally to {r['n']} threads")
    for r in q("SELECT l.id, e.id eid FROM event_threads l JOIN events e ON e.id = l.event_id"
               " JOIN threads t ON t.id = l.thread_id WHERE l.kind = 'formal' AND l.invalidated_at IS NULL"
               " AND t.topic_id != e.topic_id"):
        v.append(f"[6] event {r['eid']} is formally linked to a thread under a different topic")

    # 7. Backfill events are marked as such.
    for r in q("SELECT e.id FROM events e JOIN runs r ON r.id = e.run_id WHERE r.kind = 'backfill'"
               " AND e.is_backfill = 0"):
        v.append(f"[7] event {r['id']} was written by a backfill run but is not marked is_backfill")

    # 11. A formal link names a subject entity of its thread (links written by a
    # backfill run are exempt: the M0 import predates subjects).
    subjects: dict[int, set[int]] = {}
    for r in q("SELECT thread_id, entity_id FROM thread_entities WHERE removed_at IS NULL AND role = 'subject'"):
        subjects.setdefault(r["thread_id"], set()).add(r["entity_id"])
    for r in q("SELECT l.id, l.thread_id, l.subject_entity_id s, l.invalidated_at FROM event_threads l"
               " JOIN runs r ON r.id = l.run_id WHERE l.kind = 'formal' AND r.kind != 'backfill'"):
        if r["s"] is None:
            v.append(f"[11] formal link {r['id']} names no subject entity")
        elif r["invalidated_at"] is None and r["s"] not in subjects.get(r["thread_id"], set()):
            v.append(f"[11] formal link {r['id']} names entity {r['s']}, not a current subject of thread"
                     f" {r['thread_id']}")
    # Every active thread has a current subject (M2-2). Threads a backfill run created
    # predate subjects and are held to it once a backfill run has loaded subjects
    # (the M2-2 load); a thread any other run created is held to it from the start.
    backfilled = q("SELECT 1 FROM thread_entities te JOIN runs r ON r.id = te.run_id"
                   " WHERE r.kind = 'backfill' LIMIT 1")
    for r in q("SELECT t.id, r.kind FROM threads t JOIN runs r ON r.id = t.run_id"
               " WHERE t.status = 'active' AND t.merged_into IS NULL"):
        if not subjects.get(r["id"]) and (backfilled or r["kind"] != "backfill"):
            v.append(f"[11] active thread {r['id']} has no subject entity")
    for r in q("SELECT l.id, l.thread_id, l.subject_entity_id s FROM event_threads l WHERE l.kind = 'candidate'"
               " AND l.invalidated_at IS NULL AND l.subject_entity_id IS NOT NULL"):
        if r["s"] not in subjects.get(r["thread_id"], set()):
            v.append(f"[11] candidate link {r['id']} names entity {r['s']}, not a current subject of thread"
                     f" {r['thread_id']}")

    # 12. Only human and backfill runs write topic versions; proposals cite the topic's
    # events or threads in every sentence and are decided once, by a human run.
    kinds = ",".join(f"'{k}'" for k in sorted(NARRATIVE_RUN_KINDS))
    for r in q(f"SELECT v.id, v.topic_id, r.kind FROM topic_versions v JOIN runs r ON r.id = v.run_id"
               f" WHERE r.kind NOT IN ({kinds})"):
        v.append(f"[12] topic {r['topic_id']} version {r['id']} was written by a {r['kind']} run")
    for r in q("SELECT v.id, v.topic_id FROM topic_versions v JOIN runs r ON r.id = v.run_id"
               " WHERE v.confirmed_by_human = 1 AND r.kind != 'human'"):
        v.append(f"[12] topic {r['topic_id']} version {r['id']} is marked confirmed but no human run wrote it")
    store = Store(con)
    for p in q("SELECT p.*, r.kind decided_kind FROM narrative_proposals p LEFT JOIN runs r ON r.id = p.decided_run_id"):
        for problem in store.check_narrative(p["topic_id"], p["narrative"]):
            v.append(f"[12] proposal {p['id']}: {problem}")
        if p["decision"] is None:
            if p["decided_at"] or p["decided_run_id"] or p["version_id"]:
                v.append(f"[12] proposal {p['id']} has decision fields but no decision")
            continue
        if p["decision"] not in PROPOSAL_DECISIONS:
            v.append(f"[12] proposal {p['id']} has unknown decision {p['decision']!r}")
        if not p["decided_at"] or p["decided_kind"] != "human":
            v.append(f"[12] proposal {p['id']} was not decided by a human run")
        if p["decision"] == "rejected":
            if p["version_id"] is not None:
                v.append(f"[12] rejected proposal {p['id']} points at a topic version")
            continue
        tv = con.execute("SELECT * FROM topic_versions WHERE id = ?", (p["version_id"],)).fetchone()
        if tv is None or tv["topic_id"] != p["topic_id"] or tv["run_id"] != p["decided_run_id"] \
                or not tv["confirmed_by_human"]:
            v.append(f"[12] {p['decision']} proposal {p['id']} has no confirmed version of its topic written by"
                     " the deciding run")
        elif p["decision"] == "accepted" and tv["narrative"] != p["narrative"]:
            v.append(f"[12] accepted proposal {p['id']} differs from version {tv['id']}")

    # 13. Corrections are new rows: retired and merged events and threads stay
    # consistent, and the absorbed side keeps nothing live.
    ev = {r["id"]: r for r in q("SELECT id, retired_at, merged_into FROM events")}
    merged_logged = set()
    for r in q("SELECT detail FROM change_log WHERE change_type = 'event_merged'"):
        merged_logged.add(json.loads(r["detail"] or "{}").get("absorbed"))
    for eid, r in ev.items():
        if r["merged_into"] is None:
            continue
        if r["retired_at"] is None:
            v.append(f"[13] event {eid} is merged into {r['merged_into']} but not retired")
        seen, cur = {eid}, r["merged_into"]
        while cur is not None and cur in ev and cur not in seen and ev[cur]["merged_into"] is not None:
            seen.add(cur)
            cur = ev[cur]["merged_into"]
        if cur not in ev or cur in seen or ev[cur]["retired_at"] is not None:
            v.append(f"[13] event {eid} does not resolve by merged_into to a live event")
        if eid not in merged_logged:
            v.append(f"[13] event {eid} was merged but the change log has no event_merged record of its sources")
    for r in q("SELECT e.id FROM events e WHERE e.merged_into IS NOT NULL"
               " AND EXISTS (SELECT 1 FROM event_sources s WHERE s.event_id = e.id)"):
        v.append(f"[13] merged event {r['id']} still holds sources")
    for r in q("SELECT DISTINCT l.event_id FROM event_threads l JOIN events e ON e.id = l.event_id"
               " WHERE l.invalidated_at IS NULL AND e.retired_at IS NOT NULL"):
        v.append(f"[13] retired event {r['event_id']} still has a live thread link")
    th = {r["id"]: r for r in q("SELECT id, topic_id, merged_into FROM threads")}
    for tid, r in th.items():
        if r["merged_into"] is None:
            continue
        seen, cur = {tid}, r["merged_into"]
        while cur is not None and cur in th and cur not in seen and th[cur]["merged_into"] is not None:
            seen.add(cur)
            cur = th[cur]["merged_into"]
        if cur not in th or cur in seen:
            v.append(f"[13] thread {tid} does not resolve by merged_into to a live thread")
        elif th[cur]["topic_id"] != r["topic_id"]:
            v.append(f"[13] thread {tid} is merged into thread {cur} under a different topic")
    for r in q("SELECT DISTINCT l.thread_id FROM event_threads l JOIN threads t ON t.id = l.thread_id"
               " WHERE l.invalidated_at IS NULL AND t.merged_into IS NOT NULL"):
        v.append(f"[13] merged thread {r['thread_id']} still has live links")

    # Assignment judgments are well formed.
    for r in q("SELECT * FROM assignment_judgments"):
        try:
            offered = _candidate_threads(json.loads(r["candidates"]))
        except (InvariantError, ValueError):
            v.append(f"[assign] judgment {r['id']} has malformed candidates")
            continue
        if r["decision"] == "none":
            if r["thread_id"] is not None:
                v.append(f"[assign] 'none' judgment {r['id']} names a thread")
        elif r["thread_id"] not in offered:
            v.append(f"[assign] judgment {r['id']} chose thread {r['thread_id']}, which was not offered")
        if r["decision"] == "attach" and r["relation"] not in FORMAL_RELATIONS:
            v.append(f"[assign] attach judgment {r['id']} has no explicit relation")

    # Scope notes are versions (invariant 2): one current per thread, superseded ones replaced.
    if q("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'thread_scopes'"):
        for r in q("SELECT thread_id, COUNT(*) n FROM thread_scopes WHERE superseded_at IS NULL"
                   " GROUP BY thread_id HAVING n > 1"):
            v.append(f"[2] thread {r['thread_id']} has {r['n']} current scope notes")
        for r in q("SELECT a.id FROM thread_scopes a WHERE a.superseded_at IS NOT NULL AND NOT EXISTS"
                   " (SELECT 1 FROM thread_scopes b WHERE b.thread_id = a.thread_id AND b.id != a.id"
                   " AND b.recorded_at >= a.superseded_at)"):
            v.append(f"[2] thread_scopes row {r['id']} is superseded but nothing replaced it")
        for r in q("SELECT id, note, relation FROM thread_scopes"):
            if not (r["note"] or "").strip():
                v.append(f"[scope] scope note {r['id']} is empty")
            if r["relation"] is not None and r["relation"] not in FORMAL_RELATIONS:
                v.append(f"[scope] scope note {r['id']} has unknown relation {r['relation']!r}")

    # A state point written under a run that records the verifier has a supporting check.
    if q("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'point_checks'"):
        for r in q("SELECT id FROM point_checks WHERE outcome = 'written' AND verdict != 'supported'"):
            v.append(f"[verify] check {r['id']} was written without support")
        ok = {(r["thread_id"], r["text"]) for r in q("SELECT thread_id, text FROM point_checks WHERE outcome = 'written'")}
        for r in q("SELECT v.id, v.thread_id, v.state_points, (SELECT p.state_points FROM thread_versions p WHERE"
                   " p.thread_id = v.thread_id AND p.id < v.id ORDER BY p.id DESC LIMIT 1) prev FROM thread_versions v"
                   " JOIN runs r ON r.id = v.run_id JOIN state_reviews s ON s.version_id = v.id"
                   " WHERE r.prompt_version LIKE '%verify-v%'"):
            for p in set(json.loads(r["state_points"])) - set(json.loads(r["prev"] or "[]")):
                if (r["thread_id"], p) not in ok:
                    v.append(f"[verify] version {r['id']} of thread {r['thread_id']} has an unchecked point: {p[:60]!r}")

    # State reviews (M2-6): a 'change' names a version of that thread written by the same run.
    if q("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'state_reviews'"):
        for r in q("SELECT r.id, r.decision, r.version_id, v.thread_id vt, v.run_id vr, r.thread_id, r.run_id"
                   " FROM state_reviews r LEFT JOIN thread_versions v ON v.id = r.version_id"):
            if r["decision"] == "change" and (r["vt"] != r["thread_id"] or r["vr"] != r["run_id"]):
                v.append(f"[state] review {r['id']} names a version not written for its thread by its run")
            if r["decision"] == "no_change" and r["version_id"] is not None:
                v.append(f"[state] 'no_change' review {r['id']} names a version")

    # M3 judgments (invariants 8, 14, 15, 17, 18, 19), once migration 010 is applied.
    if q("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'forecasts'"):
        for r in q("SELECT c.id FROM claims c JOIN events e ON e.id = c.event_id WHERE e.is_backfill = 1"):
            v.append(f"[15] claim {r['id']} is about a backfill event")
        for r in q("SELECT m.id FROM surprise_marks m JOIN events e ON e.id = m.event_id WHERE e.is_backfill = 1"):
            v.append(f"[15] surprise mark {r['id']} is about a backfill event")
        for r in q("SELECT r.id FROM runs r WHERE r.kind NOT IN ('daily', 'weekly') AND (EXISTS"
                   " (SELECT 1 FROM forecasts f WHERE f.run_id = r.id) OR EXISTS"
                   " (SELECT 1 FROM surprise_marks m WHERE m.run_id = r.id))"):
            v.append(f"[15] run {r['id']} is not a daily or weekly run but wrote scored judgments")
        # A probability given after its target was decided (and before any reopening) scores nothing.
        hist: dict[tuple, list] = {}
        for r in q("SELECT target_kind, target_id, status, recorded_at, id FROM outcomes ORDER BY id"):
            hist.setdefault((r["target_kind"], r["target_id"]), []).append(r)
        for r in q("SELECT id, target_kind, target_id, recorded_at FROM forecasts"):
            before = [o for o in hist.get((r["target_kind"], r["target_id"]), []) if o["recorded_at"] < r["recorded_at"]]
            if before and before[-1]["status"] != "open":
                v.append(f"[15] forecast {r['id']} was given after {r['target_kind']} {r['target_id']}"
                         f" was {before[-1]['status']}")
        for r in q("SELECT m.id, m.event_id, v.recorded_at vat, e.first_seen_at fs FROM surprise_marks m"
                   " JOIN thread_versions v ON v.id = m.version_id JOIN events e ON e.id = m.event_id"
                   " WHERE v.recorded_at >= e.first_seen_at OR v.thread_id != m.thread_id"):
            v.append(f"[8] surprise mark {r['id']} compares event {r['event_id']} with a version not written"
                     " before it was first seen, or of another thread")
        for r in q("SELECT m.id FROM surprise_marks m JOIN expectations x ON x.id = m.expectation_id"
                   " WHERE x.thread_id != m.thread_id"):
            v.append(f"[mark] surprise mark {r['id']} names an expectation of another thread")
        for r in q("SELECT o.id, o.target_id, o.event_id, x.thread_id FROM outcomes o"
                   " JOIN expectations x ON x.id = o.target_id WHERE o.target_kind = 'expectation'"
                   " AND o.status = 'withdrawn'"):
            if r["event_id"] is None or r["event_id"] not in all_links.get(r["thread_id"], set()):
                v.append(f"[17] expectation {r['target_id']} was withdrawn without citing an event of its thread")
        for r in q("SELECT id, target_kind, target_id FROM outcomes WHERE event_id IS NOT NULL AND evidence_at IS NULL"
                   " AND EXISTS (SELECT 1 FROM sqlite_master WHERE name = 'resolution_checks')"):
            v.append(f"[resolve] outcome {r['id']} of {r['target_kind']} {r['target_id']} names an event but no"
                     " evidence time")
        if q("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'market_prices'"):
            for r in q("SELECT mp.id, mp.fetched_at, p.id pid, (SELECT MIN(f.recorded_at) FROM forecasts f"
                       " WHERE f.target_kind = 'prediction' AND f.target_id = p.id AND f.blind = 1) committed"
                       " FROM market_prices mp LEFT JOIN predictions p ON p.market_question_id = mp.market_question_id"):
                # Timestamps have one-second resolution; within a second, add_market_price enforced the order.
                if r["committed"] is None or r["committed"] > r["fetched_at"]:
                    v.append(f"[markets] price {r['id']} was read before prediction {r['pid']} had a blind probability")
            for r in q("SELECT f.id FROM forecasts f JOIN predictions p ON p.id = f.target_id"
                       " WHERE f.target_kind = 'prediction' AND p.kind = 'market' AND f.blind = 1 AND EXISTS"
                       " (SELECT 1 FROM market_prices mp WHERE mp.market_question_id = p.market_question_id"
                       " AND mp.fetched_at < f.recorded_at)"):
                v.append(f"[markets] blind forecast {r['id']} was given after a price was read")
            for r in q("SELECT f.id FROM forecasts f LEFT JOIN predictions p ON f.target_kind = 'prediction'"
                       " AND p.id = f.target_id WHERE (f.blind = 0 AND (p.kind IS NOT 'market' OR f.market_price IS NULL))"
                       " OR (f.blind = 1 AND f.market_price IS NOT NULL)"):
                v.append(f"[markets] forecast {r['id']}: only a market review sees a price, and names it")
            for r in q("SELECT o.id, o.target_id FROM outcomes o JOIN predictions p ON p.id = o.target_id"
                       " JOIN runs r ON r.id = o.run_id WHERE o.target_kind = 'prediction' AND p.kind = 'market'"
                       " AND o.status != 'open' AND r.kind != 'human' AND (o.by_code = 0 OR o.event_id IS NOT NULL)"):
                v.append(f"[markets] market prediction {r['target_id']} was resolved other than by its market")
        for r in q("SELECT u.id FROM pattern_uses u JOIN forecasts f ON f.id = u.forecast_id WHERE f.arm != 'memory'"):
            v.append(f"[19] pattern use {r['id']} belongs to a no_memory forecast")
        scored_tables = ["claims", "expectations", "predictions", "forecasts", "outcomes", "surprise_marks"]
        if q("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'market_prices'"):
            scored_tables += ["market_prices", "market_questions"]
        for table in scored_tables:
            if len(q("SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ?", table)) < 2:
                v.append(f"[14] {table} has lost its append-only triggers")

    # Every model-written row points at a run that records model and prompt version.
    for r in q("SELECT id FROM runs WHERE model = '' OR prompt_version = ''"):
        v.append(f"[run] run {r['id']} does not record model and prompt version")
    for r in q("PRAGMA foreign_key_check"):
        v.append(f"[fk] {r[0]} row {r[1]} points at a missing {r[2]}")

    # Enumerated values.
    for r in q("SELECT id, status FROM events"):
        if r["status"] not in EVENT_STATUSES:
            v.append(f"[enum] event {r['id']} has unknown status {r['status']!r}")
    for r in q("SELECT event_id, raw_item_id, role FROM event_sources"):
        if r["role"] not in SOURCE_ROLES:
            v.append(f"[enum] source {r['raw_item_id']} of event {r['event_id']} has unknown role {r['role']!r}")
    return v


# ------------------------------------------------------------- user.db --
_AUDIT_TARGETS = {"link": "event_threads", "candidate_link": "event_threads", "thread": "threads",
                  "state_point": "thread_versions"}


def add_question(ucon: sqlite3.Connection, question: str, retrieved: dict, answer: dict, citations: dict, *,
                 held: bool, model: str, prompt_version: str) -> int:
    """M3-11: a question and its answer go to user.db.questions, never to world.db. Append-only."""
    if not question.strip():
        raise InvariantError("a question needs text")
    if held and not model:
        raise InvariantError("an answer from the world model names the model that wrote it")
    cur = ucon.execute(
        "INSERT INTO questions (question, retrieved, answer, citations, held, model, prompt_version, created_at)"
        " VALUES (?,?,?,?,?,?,?,?)", (question, json.dumps(retrieved), json.dumps(answer), json.dumps(citations),
                                      int(held), model, prompt_version, now()))
    return cur.lastrowid


def add_audit(ucon: sqlite3.Connection, kind: str, target_id: int, verdict: str, note: str | None = None, *,
              world_con: sqlite3.Connection | None = None) -> int:
    """Record the user's verdict on one sampled judgment in user.db.audits, the way
    api.create_correction records a correction. Append-only: a changed verdict is a
    new row. With world_con, the target must exist in world.db (missed_story targets
    are not looked up there)."""
    if kind not in AUDIT_KINDS:
        raise InvariantError(f"unknown audit kind {kind!r}")
    if verdict not in AUDIT_VERDICTS:
        raise InvariantError(f"unknown audit verdict {verdict!r}")
    if not isinstance(target_id, int) or isinstance(target_id, bool):
        raise InvariantError("an audit needs an integer target id")
    table = _AUDIT_TARGETS.get(kind)
    if world_con is not None and table is not None and \
            world_con.execute(f"SELECT 1 FROM {table} WHERE id = ?", (target_id,)).fetchone() is None:
        raise InvariantError(f"no {kind} target {target_id} in world.db ({table})")
    cur = ucon.execute("INSERT INTO audits (user_id, kind, target_id, verdict, note, created_at)"
                       " VALUES ('me', ?, ?, ?, ?, ?)", (kind, target_id, verdict, (note or "").strip() or None, now()))
    return cur.lastrowid
