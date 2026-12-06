"""Keep world.db and user.db in one place every writer starts from: the `data` branch of the
project's own (private) GitHub repository, as gzipped SQLite snapshots plus a small manifest.

    wp db-pull     take the latest snapshot into data/ (refused if local changes were never pushed)
    wp db-push     put data/ back as a new snapshot (refused if someone pushed since your pull)
    wp db-status   what is local, what is remote, whether they differ

One writer at a time, enforced by the base check: a push must build on the snapshot it pulled.
The daily cloud run pulls, runs, pushes. Before correcting anything on the Mac: pull, correct,
push. Snapshots are kept as commits, so any earlier day can be restored.
Replacing a database uses SQLite's backup API, which is safe while `wp serve` reads it.
"""
from __future__ import annotations

import functools
import gzip
import hashlib
import json
import shutil
import socket
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from . import db

BRANCH = "data"
KEEP = 21                              # snapshots kept on the branch (each ~9 MB gzipped; older ones are dropped)
REPO: Path | None = None               # the project checkout whose `origin` holds the data branch (None: db.ROOT)


def _files() -> dict[str, Path]:
    return {"world": db.WORLD_DB, "user": db.USER_DB}


def _state_path() -> Path:
    return db.DATA / "sync.json"       # what this copy last pulled or pushed


def _work() -> Path:
    return db.DATA / "sync-repo"       # a clone of the data branch only


class SyncError(RuntimeError):
    pass


@functools.lru_cache(maxsize=1)
def _gh_helper() -> tuple[str, ...]:
    if shutil.which("gh") and subprocess.run(["gh", "auth", "status"], capture_output=True).returncode == 0:
        return ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential")
    return ()


def _git(*args, cwd: Path | None = None, check: bool = True) -> str:
    """git, with gh's credentials for this call only when gh is signed in (on the Mac); a cloud
    session's git is already authorised."""
    p = subprocess.run(["git", *_gh_helper(), *args], cwd=cwd or REPO or db.ROOT, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise SyncError(f"git {' '.join(args)}: {(p.stderr or p.stdout).strip()[-400:]}")
    return p.stdout.strip()


def fingerprint() -> dict:
    """What says whether the local databases have changed since a pull or push."""
    out = {}
    if db.WORLD_DB.exists():
        c = sqlite3.connect(f"file:{db.WORLD_DB}?mode=ro", uri=True)
        out["world"] = [c.execute(q).fetchone()[0] for q in (
            "SELECT COALESCE(MAX(id), 0) FROM runs", "SELECT COALESCE(MAX(id), 0) FROM change_log",
            "SELECT COALESCE(MAX(id), 0) FROM llm_calls", "SELECT COALESCE(MAX(id), 0) FROM raw_items",
            "SELECT COUNT(*) FROM runs WHERE ended_at IS NULL")]
        c.close()
    if db.USER_DB.exists():
        c = sqlite3.connect(f"file:{db.USER_DB}?mode=ro", uri=True)
        # visits are left out: browsing the UI should not block a pull (they are pushed along, not guarded)
        out["user"] = [list(c.execute(f"SELECT COUNT(*), COALESCE(MAX(id), 0) FROM {t}").fetchone()) for t in
                       ("corrections", "audits")] + [
            c.execute("SELECT COUNT(*) FROM corrections WHERE resolved_at IS NOT NULL").fetchone()[0]]
        c.close()
    return out


def _state() -> dict:
    return json.loads(_state_path().read_text()) if _state_path().exists() else {}


def _remote_head() -> str | None:
    line = _git("ls-remote", "origin", f"refs/heads/{BRANCH}")
    return line.split()[0] if line else None


def _checkout() -> Path:
    WORK = _work()
    db.DATA.mkdir(parents=True, exist_ok=True)     # a fresh checkout has no data/ yet
    url = _git("remote", "get-url", "origin")
    if not (WORK / ".git").exists():
        shutil.rmtree(WORK, ignore_errors=True)
        if _remote_head():
            _git("clone", "-q", "--branch", BRANCH, "--single-branch", url, str(WORK), cwd=db.DATA)
        else:
            WORK.mkdir(parents=True)
            _git("init", "-q", "-b", BRANCH, cwd=WORK)
            _git("remote", "add", "origin", url, cwd=WORK)
    elif _remote_head():
        _git("fetch", "-q", "origin", BRANCH, cwd=WORK)
        _git("reset", "-q", "--hard", f"origin/{BRANCH}", cwd=WORK)
    return WORK


def _keep_last(work: Path, n: int) -> str:
    """HEAD rebuilt from its last n snapshots (same trees and messages) when there are more; the push
    then replaces the branch, guarded by a lease on the head this copy started from."""
    revs = _git("rev-list", "--reverse", "HEAD", cwd=work).split()
    if len(revs) <= n:
        return revs[-1]
    parent = None
    for rev in revs[-n:]:
        msg = _git("log", "-1", "--format=%B", rev, cwd=work)
        tree = _git("rev-parse", f"{rev}^{{tree}}", cwd=work)
        parent = _git("-c", "user.name=WorldPulse sync", "-c", "user.email=sync@localhost", "commit-tree", tree,
                      *(["-p", parent] if parent else []), "-m", msg, cwd=work)
    return parent


def status() -> dict:
    st, head = _state(), _remote_head()
    return {"remote_head": head, "pulled_or_pushed": st.get("base"), "remote_moved": head != st.get("base"),
            "local_changed": fingerprint() != st.get("fingerprint"), "last": st.get("at"), "by": st.get("by")}


def pull(*, force: bool = False) -> dict:
    st, head = _state(), _remote_head()
    if head is None:
        raise SyncError("there is no snapshot yet: push one first (wp db-push)")
    if head == st.get("base"):
        return {"pulled": False, "reason": "already the latest", "base": head}
    if not force and st and fingerprint() != st.get("fingerprint"):
        raise SyncError("local changes were never pushed and would be lost: push them first, or pull --force")
    if not force and not st and db.WORLD_DB.exists():
        raise SyncError("this copy has never synced and has a database: push it, or pull --force to replace it")
    work = _checkout()
    manifest = json.loads((work / "manifest.json").read_text())
    db.DATA.mkdir(parents=True, exist_ok=True)
    for name, dst in _files().items():
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / f"{name}.db"
            with gzip.open(work / f"{name}.db.gz", "rb") as f, open(raw, "wb") as g:
                shutil.copyfileobj(f, g)
            if hashlib.sha256(raw.read_bytes()).hexdigest() != manifest["sha256"][name]:
                raise SyncError(f"{name}.db.gz does not match its manifest")
            src = sqlite3.connect(raw)
            out = sqlite3.connect(dst)
            src.backup(out)            # in place: safe for readers such as wp serve
            out.close()
            src.close()
    _state_path().write_text(json.dumps({"base": head, "fingerprint": fingerprint(), "at": manifest["at"],
                                 "by": manifest["by"]}, indent=1))
    return {"pulled": True, "base": head, "snapshot_of": manifest["at"], "by": manifest["by"]}


def push(note: str = "", *, by: str | None = None) -> dict:
    st, head = _state(), _remote_head()
    if head is not None and head != st.get("base"):
        raise SyncError("someone pushed a newer snapshot since your last pull: pull first (your changes since "
                        "then must be made again), or your push would overwrite theirs")
    if head is not None and fingerprint() == st.get("fingerprint"):
        return {"pushed": False, "reason": "nothing changed since the last pull or push", "base": head}
    work = _checkout()
    sums = {}
    for name, src_path in _files().items():
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / f"{name}.db"
            src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
            out = sqlite3.connect(snap)
            src.backup(out)            # a consistent copy, WAL included
            out.execute("PRAGMA journal_mode=DELETE")
            out.close()
            src.close()
            sums[name] = hashlib.sha256(snap.read_bytes()).hexdigest()
            with open(snap, "rb") as f, gzip.open(work / f"{name}.db.gz", "wb", compresslevel=9) as g:
                shutil.copyfileobj(f, g)
    c = sqlite3.connect(f"file:{db.WORLD_DB}?mode=ro", uri=True)
    manifest = {"at": db.now(), "by": by or socket.gethostname(), "note": note, "sha256": sums,
                "schema": c.execute("PRAGMA user_version").fetchone()[0],
                "last_run": c.execute("SELECT MAX(id) FROM runs").fetchone()[0]}
    c.close()
    (work / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    _git("add", "-A", cwd=work)
    _git("-c", "user.name=WorldPulse sync", "-c", "user.email=sync@localhost", "commit", "-q", "-m",
         f"snapshot {manifest['at']} by {manifest['by']}" + (f": {note}" if note else ""), cwd=work)
    new = _keep_last(work, KEEP)
    lease = [f"--force-with-lease=refs/heads/{BRANCH}:{head}"] if head else []
    _git("push", "-q", *lease, "origin", f"{new}:refs/heads/{BRANCH}", cwd=work)
    _git("reset", "-q", "--hard", new, cwd=work)
    _state_path().write_text(json.dumps({"base": new, "fingerprint": fingerprint(), "at": manifest["at"],
                                 "by": manifest["by"]}, indent=1))
    return {"pushed": True, "base": new, "size_kb": {n: (work / f"{n}.db.gz").stat().st_size // 1024 for n in _files()}}
