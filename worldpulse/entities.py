"""Entity registry: zero-token matching of companies, products, people, institutions,
models and processes.

Aliases match case-sensitively in an item's title and the first 600 characters of its
summary (cut back to a whole word). Matching rules, all plain code:

1. Typography is normalised on both sides before matching: non-breaking and other
   hyphens (U+2010, U+2011, U+2012, U+2043, U+2212) become '-', curly apostrophes
   and quotes become straight ones, non-breaking and thin spaces become spaces, and
   soft hyphens and zero-width characters are dropped. An en dash is kept as a
   separator ("Nvidia–AMD" names both), but inside an alias '-' and '–' match either.
2. An alias matches only as a whole name. It may not start after a letter, digit or
   hyphen (except after the prefixes ex-, anti-, pro-, non-, pre-, post-), and it may
   not run on into a longer name: no letter or digit after it, no '.' followed by a
   letter or digit ("GPT-6" is not in "GPT-6.1 Sol"), and no name suffix after it
   ("Donald Trump" is not in "Donald Trump Jr.").
3. A hyphen after a name continues the match only into an ordinary compound word
   (COMPOUND_SUFFIXES: "Mythos-class", "Nvidia-backed"); "GPT-6-mini" is another
   name. An alias whose last word is lowercase ("export controls") is a common-noun
   phrase and may be followed by any hyphenated lowercase word ("measles-related").
4. An alias written with a leading '~' (for example "~Nature") is an ordinary English
   word. It matches only where it reads as a name: not at the start of the text, a
   line or a sentence (where capitals are grammar, and where journal bylines such as
   "Nature, Published online" sit), and not next to another capitalised word ("Nature
   Medicine", "Squamous Cell Carcinoma"). A guarded match inside a longer unguarded
   match is dropped.
5. Longest alias first, so "Claude Code" wins over "Claude" at the same place. An alias
   ending in '.' matches with or without the dot ("Trump Jr." and "Trump Jr,").
   Matching stays case-sensitive: case variants ("Mofcom") are added as aliases.

Triage may propose entities for an item; they are added automatically (origin
'triage') and linked to that item. Those links are triage's judgment and are kept by
rematch(); everything else in item_entities is derived from the strings and is
recomputed. Merging aliases is left to the weekly review.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from pathlib import Path

from .db import ROOT
from .store import ENTITY_KINDS, Store

SEED = ROOT / "curation" / "entities_seed_v1.json"
SUMMARY_CHARS = 600

_NORMALISE = str.maketrans({
    "‐": "-", "‑": "-", "‒": "-", "⁃": "-", "−": "-", "﹣": "-", "－": "-",
    " ": " ", " ": " ", " ": " ", " ": " ", " ": " ", " ": " ", " ": " ",
    " ": " ", " ": " ", " ": " ", " ": " ",
    "‘": "'", "’": "'", "‛": "'", "ʼ": "'", "′": "'",
    "“": '"', "”": '"', "‟": '"',
    "­": None, "​": None, "‌": None, "‍": None, "⁠": None, "﻿": None,
})

COMPOUND_PREFIXES = ("ex", "anti", "pro", "non", "pre", "post")
COMPOUND_SUFFIXES = (
    "class", "level", "grade", "scale", "sized", "size", "style", "like", "type", "esque", "ish",
    "based", "backed", "funded", "owned", "led", "run", "made", "built", "designed", "developed", "powered",
    "generated", "trained", "linked", "related", "affiliated", "aligned", "allied", "branded", "sponsored",
    "supported", "specific", "focused", "centric", "native", "first", "only", "exclusive", "compatible",
    "approved", "certified", "bound", "era", "maker", "makers", "rival", "friendly", "ready", "enabled",
    "connected", "dependent", "inspired", "derived", "tuned", "adjacent", "wide", "free", "proof", "heavy",
)
NAME_SUFFIXES = ("Jr", "Sr", "II", "III", "IV")

_LEFT = "(?:(?<![\\w\\-])" + "".join(f"|(?<=\\b{p}-)" for p in COMPOUND_PREFIXES) + ")"
_END = "(?!\\w)(?!\\.\\w)(?!,?[ \\t]+(?:" + "|".join(NAME_SUFFIXES) + ")(?!\\w))"
_RIGHT_NAME = _END + "(?!-(?!(?:" + "|".join(COMPOUND_SUFFIXES) + ")(?![\\w-])))"
_RIGHT_PHRASE = _END + "(?!-(?![a-z]))"
_LINE_OR_SENTENCE_START = re.compile(r"(?:^|\n|[.!?:][ \t]+)[ \t]*[\"'(\[]?$")
_PREV_WORD = re.compile(r"(\S+)[ \t]$")
_NEXT_WORD = re.compile(r"[ \t](\S+)")


def normalise(text: str) -> str:
    return (text or "").translate(_NORMALISE)


def alias_key(alias: str) -> str:
    """The form an alias and a matched span are compared in."""
    a = normalise(alias).lstrip("~").replace("–", "-")
    a = re.sub(r"[ \t]+", " ", a.strip())
    return a[:-1] if a.endswith(".") and len(a) > 2 else a


def _pattern(alias: str) -> str:
    a = re.sub(r"[ \t]+", " ", normalise(alias).lstrip("~").strip())
    dot = a.endswith(".") and len(a) > 2
    if dot:
        a = a[:-1]
    out = []
    for ch in a:
        out.append("[ \\t]+" if ch == " " else "[-–]" if ch in "-–" else re.escape(ch))
    last = a.split(" ")[-1]
    right = _RIGHT_PHRASE if last[:1].islower() else _RIGHT_NAME
    return "".join(out) + ("\\.?" if dot else "") + right


def _compile(aliases: list[str]):
    if not aliases:
        return None
    aliases = sorted(set(aliases), key=lambda a: (-len(alias_key(a)), a))
    return re.compile(_LEFT + "(" + "|".join(f"(?:{_pattern(a)})" for a in aliases) + ")")


def _reads_as_name(text: str, start: int, end: int) -> bool:
    """Rule 4: where an ordinary-word alias can be told from the word."""
    if _LINE_OR_SENTENCE_START.search(text[max(0, start - 80):start]) and \
            (start <= 80 or _LINE_OR_SENTENCE_START.search(text[:start])):
        return False
    prev = _PREV_WORD.search(text[max(0, start - 40):start])
    if prev and prev.group(1).lstrip("\"'([")[:1].isupper():
        return False
    nxt = _NEXT_WORD.match(text, end)
    if nxt and nxt.group(1).lstrip("\"'([")[:1].isupper():
        return False
    return True


def seed(con: sqlite3.Connection, path: Path = SEED, *, required: bool = False) -> int:
    """Load the entity list into the registry. The list is operator data and is not
    distributed with the code, so a missing file is a no-op unless `required`:
    entities also accumulate from triage, and a replay without the list still runs."""
    if not path.exists():
        if required:
            raise FileNotFoundError(f"{path}: no entity list. Write one as "
                                    '{"entities": [[name, kind, [aliases]], ...]} or pass a path.')
        return 0
    store = Store(con)
    doc = json.loads(path.read_text())
    before = con.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
    with store.tx():
        for name, kind, aliases in doc["entities"]:
            store.add_entity(name, kind, aliases, origin="seed")
    return con.execute("SELECT COUNT(*) FROM entities").fetchone()[0] - before


def seed_alias_changes(con: sqlite3.Connection, path: Path = SEED) -> dict[int, list[str]]:
    """Seed entities whose stored aliases lack aliases now in the seed file:
    {entity_id: the new alias list}. Additive: a stored alias is never dropped,
    except a plain alias whose guarded form ('~X') the seed now gives.
    No file, no changes: the list is operator data and is not distributed."""
    if not path.exists():
        return {}
    out = {}
    for name, _kind, aliases in json.loads(path.read_text())["entities"]:
        row = con.execute("SELECT id, aliases FROM entities WHERE name = ?", (name,)).fetchone()
        if row is None:
            continue
        have = set(json.loads(row["aliases"]))
        want = {a.strip() for a in aliases if a and a.strip()}
        guarded = {a[1:] for a in want if a.startswith("~")}
        new = (have | want) - guarded
        if f"~{name}" not in new:
            new.add(name)
        if new != have:
            out[row["id"]] = sorted(new)
    return out


class Matcher:
    def __init__(self, con: sqlite3.Connection):
        self.reload(con)

    def reload(self, con: sqlite3.Connection) -> None:
        self.by_alias: dict[str, int] = {}
        self.clashes: dict[str, set[int]] = {}
        plain, guarded = [], []
        for r in con.execute("SELECT id, aliases FROM entities ORDER BY id"):
            for a in json.loads(r["aliases"]):
                k = alias_key(a)
                if len(k) < 2:
                    continue
                if k in self.by_alias and self.by_alias[k] != r["id"]:
                    self.clashes.setdefault(k, {self.by_alias[k]}).add(r["id"])
                    continue
                self.by_alias[k] = r["id"]
                (guarded if a.startswith("~") else plain).append(a)
        self.rx = _compile(plain)
        self.rx_guarded = _compile(guarded)

    def match(self, text: str) -> set[int]:
        if not text or not (self.rx or self.rx_guarded):
            return set()
        t = normalise(text)
        found, spans = set(), []
        if self.rx:
            for m in self.rx.finditer(t):
                found.add(self.by_alias[alias_key(m.group(1))])
                spans.append(m.span(1))
        if self.rx_guarded:
            for m in self.rx_guarded.finditer(t):
                s, e = m.span(1)
                if any(a < e and s < b for a, b in spans) or not _reads_as_name(t, s, e):
                    continue
                found.add(self.by_alias[alias_key(m.group(1))])
        return found


def item_text(row) -> str:
    summary = row["summary"] or ""
    if len(summary) > SUMMARY_CHARS:
        cut = summary[:SUMMARY_CHARS]
        if not summary[SUMMARY_CHARS].isspace():     # never match a name cut in half
            cut = cut[:max(cut.rfind(" "), cut.rfind("\n"), 0)]
        summary = cut
    return f"{row['title']}\n{summary}"


def match_items(con: sqlite3.Connection, rows, matcher: Matcher | None = None) -> dict[int, set[int]]:
    """Match and store entities for the given raw item rows. Returns {raw_id: entity ids}."""
    store = Store(con)
    m = matcher or Matcher(con)
    found = {}
    with store.tx():
        for r in rows:
            ids = m.match(item_text(r))
            found[r["id"]] = ids
            if ids:
                store.set_item_entities(r["id"], ids)
    return found


def add_proposed(con: sqlite3.Connection, run_id: int, raw_id: int, proposed: list[dict]) -> set[int]:
    """Entities named by triage: add new ones and link them to the item."""
    store = Store(con)
    ids = set()
    for e in proposed or []:
        name = (e.get("name") or "").strip()
        kind = e.get("kind")
        if not name or kind not in ENTITY_KINDS or len(name) > 80:
            continue
        row = con.execute("SELECT id FROM entities WHERE name = ?", (name,)).fetchone()
        ids.add(row["id"] if row else store.add_entity(name, kind, [], origin="triage", run_id=run_id))
    if ids:
        store.set_item_entities(raw_id, ids)
    return ids


def triage_named(con: sqlite3.Connection) -> set[tuple[int, int]]:
    """(raw item, entity) pairs that triage itself named for the item, read back from the
    triage replies the item's triage run applied. item_entities records no provenance, so
    this is how rematch() tells triage's judgments from string matches. For each item in
    item_triage, the replies are the run's own triage calls that contain the item; when
    the run reused a cached reply (no call of its own covers the item), any successful
    triage reply of the run's prompt version that contains the item. Names resolve to
    entities exactly as add_proposed resolves them. Only pairs that are stored count."""
    version_of = {}
    for r in con.execute("SELECT id, prompt_version FROM runs"):
        m = re.search(r"triage-v\d+", r["prompt_version"] or "")
        version_of[r["id"]] = m.group(0) if m else None
    by_run: dict[int, dict[int, set[str]]] = {}
    by_version: dict[str, dict[int, set[str]]] = {}
    for c in con.execute("SELECT run_id, prompt_version, output FROM llm_calls WHERE prompt_name = 'triage' AND ok = 1"):
        try:
            entries = json.loads(c["output"]).get("items") or []
        except (TypeError, ValueError, AttributeError):
            continue
        for x in entries:
            if not isinstance(x, dict):
                continue
            try:
                rid = int(x.get("id"))
            except (TypeError, ValueError):
                continue
            names = {(e.get("name") or "").strip() for e in (x.get("entities") or [])
                     if isinstance(e, dict) and e.get("kind") in ENTITY_KINDS and isinstance(e.get("name"), str)}
            names = {n for n in names if n and len(n) <= 80}
            if c["run_id"] is not None:
                by_run.setdefault(c["run_id"], {}).setdefault(rid, set()).update(names)
            by_version.setdefault(c["prompt_version"], {}).setdefault(rid, set()).update(names)
    ids = {r[1]: r[0] for r in con.execute("SELECT id, name FROM entities")}
    stored = {(r[0], r[1]) for r in con.execute("SELECT raw_item_id, entity_id FROM item_entities")}
    out = set()
    for r in con.execute("SELECT raw_item_id, run_id FROM item_triage"):
        rid = r["raw_item_id"]
        names = by_run.get(r["run_id"], {}).get(rid)
        if names is None:
            names = by_version.get(version_of.get(r["run_id"]), {}).get(rid, set())
        out |= {(rid, ids[n]) for n in names if n in ids and (rid, ids[n]) in stored}
    return out


def rematch(con: sqlite3.Connection, *, dry_run: bool = False) -> dict:
    """Make item_entities equal to what the current matcher finds in every raw item,
    plus the pairs triage named (triage_named), which are judgments and are kept.
    Returns counts and, per entity whose item count changed, (before, after)."""
    m = Matcher(con)
    rows = con.execute("SELECT id, title, summary FROM raw_items").fetchall()
    want = {(r["id"], e) for r in rows for e in m.match(item_text(r))}
    kept = triage_named(con)
    have = {(r[0], r[1]) for r in con.execute("SELECT raw_item_id, entity_id FROM item_entities")}
    target = want | kept
    add, remove = sorted(target - have), sorted(have - target)
    before = Counter(e for _, e in have)
    after = Counter(e for _, e in target)
    names_ = names(con)
    changed = {names_[e]: (before.get(e, 0), after.get(e, 0)) for e in set(before) | set(after)
               if before.get(e, 0) != after.get(e, 0)}
    if not dry_run and (add or remove):
        Store(con).replace_item_entities(add, remove)
    return {"items": len(rows), "rows_before": len(have), "rows_after": len(target), "added": len(add),
            "removed": len(remove), "kept_from_triage": len(kept), "kept_only_from_triage": len(kept - want),
            "alias_clashes": {k: sorted(v) for k, v in m.clashes.items()}, "changed": dict(sorted(changed.items())),
            "dry_run": dry_run}


def item_entities(con: sqlite3.Connection, ids: list[int]) -> dict[int, set[int]]:
    out: dict[int, set[int]] = {i: set() for i in ids}
    for chunk in range(0, len(ids), 900):
        part = ids[chunk:chunk + 900]
        q = ",".join("?" * len(part))
        for r in con.execute(f"SELECT raw_item_id, entity_id FROM item_entities WHERE raw_item_id IN ({q})", part):
            out[r[0]].add(r[1])
    return out


def names(con: sqlite3.Connection) -> dict[int, str]:
    return {r[0]: r[1] for r in con.execute("SELECT id, name FROM entities")}
