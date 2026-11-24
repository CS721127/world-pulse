"""Local sentence embeddings for duplicate detection. No vector database:
brute-force cosine over a NumPy matrix is fast enough for tens of thousands of items."""
from __future__ import annotations

import sqlite3
from functools import lru_cache
from pathlib import Path

import numpy as np

from .store import Store

MODEL = "BAAI/bge-small-en-v1.5"
CACHE = Path.home() / "Library" / "Caches" / "worldpulse" / "fastembed"


@lru_cache(maxsize=1)
def _model():
    from fastembed import TextEmbedding
    CACHE.mkdir(parents=True, exist_ok=True)
    return TextEmbedding(MODEL, cache_dir=str(CACHE))


def text_of(row) -> str:
    return f"{row['title']}. {(row['summary'] or '')[:300]}"


def ensure_vectors(con: sqlite3.Connection, ids: list[int]) -> int:
    """Embed the given raw items that have no vector yet. Returns how many were embedded."""
    have = set()
    for c in range(0, len(ids), 900):
        part = ids[c:c + 900]
        q = ",".join("?" * len(part))
        have |= {r[0] for r in con.execute(
            f"SELECT raw_item_id FROM item_vectors WHERE model = ? AND raw_item_id IN ({q})", (MODEL, *part))}
    missing = [i for i in ids if i not in have]
    if not missing:
        return 0
    rows = []
    for c in range(0, len(missing), 900):
        part = missing[c:c + 900]
        q = ",".join("?" * len(part))
        rows += con.execute(f"SELECT id, title, summary FROM raw_items WHERE id IN ({q})", part).fetchall()
    vecs = np.array(list(_model().embed([text_of(r) for r in rows], batch_size=64)), dtype=np.float32)
    vecs /= np.linalg.norm(vecs, axis=1, keepdims=True) + 1e-12
    Store(con).put_vectors(MODEL, [(r["id"], v.tobytes()) for r, v in zip(rows, vecs)])
    return len(rows)


def load(con: sqlite3.Connection, ids: list[int]) -> tuple[list[int], np.ndarray]:
    out_ids, out = [], []
    for c in range(0, len(ids), 900):
        part = ids[c:c + 900]
        q = ",".join("?" * len(part))
        for r in con.execute(f"SELECT raw_item_id, vector FROM item_vectors WHERE model = ? AND raw_item_id IN ({q})",
                             (MODEL, *part)):
            out_ids.append(r[0])
            out.append(np.frombuffer(r[1], dtype=np.float32))
    return out_ids, (np.vstack(out) if out else np.zeros((0, 384), dtype=np.float32))
