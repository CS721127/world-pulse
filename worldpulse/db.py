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


def _connect(path: Path, schema: str) -> sqlite3.Connection:
    """Open a database in autocommit mode; store.Store.tx() groups writes into transactions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript((Path(__file__).parent / schema).read_text())
    return con


def world(path: Path | None = None) -> sqlite3.Connection:
    return _connect(path or WORLD_DB, "schema_world.sql")


def user(path: Path | None = None) -> sqlite3.Connection:
    return _connect(path or USER_DB, "schema_user.sql")
