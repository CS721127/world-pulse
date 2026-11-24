"""Paths, environment and SQLite connections."""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
WORLD_DB = DATA / "world.db"
USER_DB = DATA / "user.db"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def env(key: str) -> str | None:
    """Read a setting from the process environment, falling back to .env."""
    if key in os.environ:
        return os.environ[key]
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text().splitlines():
            name, sep, value = line.partition("=")
            if sep and name.strip() == key:
                return value.strip()
    return None


MIGRATIONS = Path(__file__).parent / "migrations"


def migrate(con: sqlite3.Connection, kind: str) -> list[str]:
    """Apply numbered schema migrations (migrations/<kind>/NNN_name.sql) not yet
    applied, tracked in PRAGMA user_version. Schema only: data is written by store.py.
    The M0 base schema stays in schema_<kind>.sql; never edit an applied migration."""
    current = con.execute("PRAGMA user_version").fetchone()[0]
    applied = []
    for f in sorted((MIGRATIONS / kind).glob("[0-9][0-9][0-9]_*.sql")):
        n = int(f.name[:3])
        if n <= current:
            continue
        con.executescript(f"BEGIN;\n{f.read_text()}\nPRAGMA user_version = {n};\nCOMMIT;")
        applied.append(f.name)
    return applied


def _connect(path: Path, schema: str, kind: str) -> sqlite3.Connection:
    """Open a database in autocommit mode; store.Store.tx() groups writes into transactions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript((Path(__file__).parent / schema).read_text())
    migrate(con, kind)
    return con


def world(path: Path | None = None) -> sqlite3.Connection:
    return _connect(path or WORLD_DB, "schema_world.sql", "world")


def user(path: Path | None = None) -> sqlite3.Connection:
    return _connect(path or USER_DB, "schema_user.sql", "user")
