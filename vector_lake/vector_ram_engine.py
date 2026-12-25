"""Process-resident compact SQ8 + 1-bit Binary POPCNT vector engine (VLK3 snapshot)."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

from vector_lake.native_core import EXPECTED_CORE_VERSION, load_native_core
from vector_lake.schema_validator import canonical_domain
from vector_lake.wiki_utils import get_meta_dir

log = logging.getLogger("vector-lake-vector-ram")

DEFAULT_VECTOR_RAM_MAX_BYTES = 256 * 1024 * 1024  # 256 MiB (~75K x 3072 vectors in SQ8+bits)
STREAM_BATCH = 1000
FLOAT_TABLE = "vec_emb_float"

_LOCK = threading.RLock()
_SNAPSHOT: dict[str, Any] | None = None
_PID = os.getpid()


def max_ram_bytes() -> int:
    raw = os.environ.get("VECTOR_LAKE_VECTOR_RAM_MAX_BYTES")
    if raw is None or not str(raw).strip():
        return DEFAULT_VECTOR_RAM_MAX_BYTES
    try:
        return max(0, int(str(raw).strip()))
    except ValueError:
        log.warning("Ignoring unparsable VECTOR_LAKE_VECTOR_RAM_MAX_BYTES=%r", raw)
        return DEFAULT_VECTOR_RAM_MAX_BYTES


def clear() -> None:
    """Drop the resident compact vector index."""
    global _SNAPSHOT
    with _LOCK:
        _SNAPSHOT = None


def _snapshot_path() -> Path | None:
    try:
        meta = get_meta_dir()
    except Exception:
        return None
    if not meta.exists():
        return None
    return meta / ".cache" / "vector_ram_v3.bin"


def _db_identity(conn: sqlite3.Connection) -> str | None:
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main":
                return str(row[2] or "") or None
    except sqlite3.Error:
        return None
    return None


def _stamp_bytes(db_path: str, state: dict[str, Any]) -> bytes:
    payload = json.dumps(
        {
            "db": db_path,
            "model": state.get("model"),
            "dimension": state.get("dimension"),
            "row_count": state.get("row_count"),
            "vec_rev": state.get("vector_revision"),
            "core": EXPECTED_CORE_VERSION,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return payload.encode("utf-8")


def acquire(conn: sqlite3.Connection, state: dict[str, Any] | None):
    """Acquire or lazily build the process-resident Rust ``CompactVectorIndex``."""
    global _SNAPSHOT, _PID
    if state is None:
        return None
    budget = max_ram_bytes()
    if budget <= 0:
        return None
    core, _ = load_native_core()
    if core is None or not hasattr(core, "CompactVectorIndex") or not hasattr(core, "CompactVectorIndexBuilder"):
        return None
    db_path = _db_identity(conn)
    if not db_path:
        return None
    dim = int(state.get("dimension") or 0)
    if dim <= 0:
        return None
    stamp_key = (
        db_path,
        state.get("model"),
        dim,
        int(state.get("row_count") or 0),
        state.get("vector_revision"),
    )

    with _LOCK:
        if _PID != os.getpid():
            _SNAPSHOT = None
            _PID = os.getpid()

        snap = _SNAPSHOT
        if snap is not None and snap["stamp_key"] == stamp_key:
            return snap["index"]

        snap_bytes = _stamp_bytes(db_path, state)
        snap_path = _snapshot_path()
        # Drop old snapshot before loading/building to avoid 2x RAM spike.
        _SNAPSHOT = None
        if snap_path is not None and hasattr(core.CompactVectorIndex, "load_snapshot"):
            loaded = core.CompactVectorIndex.load_snapshot(str(snap_path), snap_bytes)
            if (
                loaded is not None
                and len(loaded) == int(state.get("row_count") or 0)
                and loaded.dim() == dim
                and loaded.ram_bytes() <= budget
            ):
                _SNAPSHOT = {"stamp_key": stamp_key, "index": loaded}
                return loaded

        builder = core.CompactVectorIndexBuilder(dim, budget)
        try:
            cur = conn.execute(
                f"SELECT f.page_key, f.embedding, p.domain, p.topic_cluster, p.status "
                f"FROM {FLOAT_TABLE} f "
                f"LEFT JOIN page_index_nodes p ON p.node_key = f.page_key "
                f"ORDER BY f.page_key"
            )
            while True:
                chunk = cur.fetchmany(STREAM_BATCH)
                if not chunk:
                    break
                rows = [
                    (
                        str(r[0]),
                        bytes(r[1]),
                        canonical_domain(r[2]).lower() if r[2] is not None else "",
                        str(r[3] or "").lower(),
                        str(r[4] or "").lower() in ("deprecated", "archived"),
                    )
                    for r in chunk
                ]
                if not builder.add_batch(rows):
                    return None
        except (sqlite3.Error, ValueError, RuntimeError) as exc:
            log.debug("Compact vector index build skipped: %s", exc)
            return None

        index = builder.finish()
        if snap_path is not None:
            try:
                index.save_snapshot(str(snap_path), snap_bytes)
            except OSError as exc:
                log.debug("Compact vector snapshot save skipped: %s", exc)
        _SNAPSHOT = {"stamp_key": stamp_key, "index": index}
        return index


def search(
    conn: sqlite3.Connection,
    state: dict[str, Any] | None,
    query_blob: bytes,
    top_k: int,
    *,
    shortlist: int = 256,
    domains: list[str] | None = None,
    cluster: str | None = None,
    include_history: bool = False,
) -> list[tuple[str, float]] | None:
    """Search the compact SQ8+binary vector index with scope pre-filtering."""
    index = acquire(conn, state)
    if index is None:
        return None
    norm_domains = [canonical_domain(d).lower() for d in domains] if domains else None
    norm_cluster = str(cluster or "").strip().lower() or None
    return index.search(
        bytes(query_blob),
        max(1, int(top_k)),
        max(1, int(shortlist)),
        norm_domains,
        norm_cluster,
        bool(include_history),
    )


def status() -> dict[str, Any]:
    snap = _SNAPSHOT
    return {
        "active": snap is not None,
        "max_bytes": max_ram_bytes(),
        "ram_bytes": snap["index"].ram_bytes() if snap is not None else 0,
        "vector_count": len(snap["index"]) if snap is not None else 0,
        "dimension": snap["index"].dim() if snap is not None else 0,
    }
