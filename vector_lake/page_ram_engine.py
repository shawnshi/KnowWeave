"""Process-resident Rust BM25 RAM engine & binary disk snapshot for wiki_search_index."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from pathlib import Path

from vector_lake.native_core import EXPECTED_CORE_VERSION, load_native_core
from vector_lake.schema_validator import canonical_domain
from vector_lake.wiki_utils import get_meta_dir

log = logging.getLogger("vector-lake-page-ram")

DEFAULT_PAGE_RAM_MAX_BYTES = 128 * 1024 * 1024  # 128 MiB
PAGE_STREAM_BATCH = 500

_LOCK = threading.RLock()
_SNAPSHOT: dict | None = None
_PID = os.getpid()


def clear() -> None:
    """Drop the cached PageRamIndex."""
    global _SNAPSHOT
    with _LOCK:
        _SNAPSHOT = None


def _page_snapshot_path() -> Path | None:
    try:
        meta = get_meta_dir()
    except Exception:
        return None
    if not meta.exists():
        return None
    return meta / ".cache" / "page_ram_v1.bin"


def _db_identity(conn: sqlite3.Connection) -> str | None:
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        if row[1] == "main":
            path = str(row[2] or "")
            return path or None
    return None


def _live_footprint(conn: sqlite3.Connection) -> tuple | None:
    try:
        doc_row = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM wiki_search_index_docsize"
        ).fetchone()
        node_row = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM page_index_nodes"
        ).fetchone()
        state_row = conn.execute(
            "SELECT * FROM page_index_state WHERE singleton = 1"
        ).fetchone()
        ddl_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='wiki_search_index'"
        ).fetchone()
    except sqlite3.Error:
        return None
    doc_count = int(doc_row[0] or 0) if doc_row else 0
    if doc_count <= 0:
        return None
    ddl_sql = str(ddl_row[0] or "") if ddl_row else ""
    use_porter = "porter" in ddl_sql.lower()
    return (
        doc_count,
        int(doc_row[1] or 0),
        int(node_row[0] or 0) if node_row else 0,
        int(node_row[1] or 0) if node_row else 0,
        tuple(state_row) if state_row is not None else (),
        use_porter,
    )


def _acquire_page_index(conn: sqlite3.Connection):
    global _SNAPSHOT, _PID
    core, _ = load_native_core()
    if core is None or not hasattr(core, "PageRamIndex"):
        return None
    if conn.in_transaction:
        try:
            if not bool(conn.execute("PRAGMA query_only").fetchone()[0]):
                return None
        except sqlite3.Error:
            return None
    db_path = _db_identity(conn)
    if not db_path:
        return None

    with _LOCK:
        if _PID != os.getpid():
            _SNAPSHOT = None
            _PID = os.getpid()

        dv = int(conn.execute("PRAGMA data_version").fetchone()[0])
        tc = int(conn.total_changes)
        sv = int(conn.execute("PRAGMA schema_version").fetchone()[0])
        snap = _SNAPSHOT
        if (
            snap is not None
            and snap["db_path"] == db_path
            and (snap["dv"], snap["tc"], snap["sv"]) == (dv, tc, sv)
        ):
            return snap["index"]

        footprint = _live_footprint(conn)
        if footprint is None:
            _SNAPSHOT = None
            return None

        if snap is not None and snap["db_path"] == db_path and snap["footprint"] == footprint:
            snap["dv"] = dv
            snap["tc"] = tc
            snap["sv"] = sv
            return snap["index"]

        stamp_bytes = json.dumps(
            {
                "db": db_path,
                "fp": footprint,
                "core": EXPECTED_CORE_VERSION,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")

        snap_path = _page_snapshot_path()
        # Drop any stale resident snapshot before loading/building so two snapshots never coexist in RAM.
        _SNAPSHOT = None
        max_bytes = DEFAULT_PAGE_RAM_MAX_BYTES
        if snap_path is not None and hasattr(core.PageRamIndex, "load_snapshot"):
            loaded = core.PageRamIndex.load_snapshot(str(snap_path), stamp_bytes)
            if (
                loaded is not None
                and loaded.doc_count() == footprint[0]
                and (not hasattr(loaded, "ram_bytes") or loaded.ram_bytes() <= max_bytes)
            ):
                _SNAPSHOT = {
                    "db_path": db_path,
                    "dv": dv,
                    "tc": tc,
                    "sv": sv,
                    "footprint": footprint,
                    "index": loaded,
                }
                return loaded

        use_porter = bool(footprint[5])
        sql = (
            "SELECT w.node_key, w.title, w.summary, w.text, "
            "p.domain, p.topic_cluster, p.status, p.node_key "
            "FROM wiki_search_index w "
            "LEFT JOIN page_index_nodes p ON p.node_key = w.node_key"
        )
        if hasattr(core, "PageRamIndexBuilder"):
            builder = core.PageRamIndexBuilder(use_porter=use_porter, max_bytes=max_bytes)
            total_rows = 0
            try:
                cur = conn.execute(sql)
                while True:
                    chunk = cur.fetchmany(PAGE_STREAM_BATCH)
                    if not chunk:
                        break
                    total_rows += len(chunk)
                    batch = [
                        (
                            str(r[0] or ""),
                            str(r[1] or ""),
                            str(r[2] or ""),
                            str(r[3] or ""),
                            canonical_domain(r[4]).lower() if r[4] is not None else "",
                            str(r[5] or "").lower(),
                            str(r[6] or "").lower() in ("deprecated", "archived"),
                            r[7] is not None,
                        )
                        for r in chunk
                    ]
                    if not builder.add_batch(batch):
                        return None
            except sqlite3.Error:
                return None
            if total_rows == 0:
                return None
            idx = builder.finish()
        else:
            try:
                rows = [
                    (
                        str(r[0] or ""),
                        str(r[1] or ""),
                        str(r[2] or ""),
                        str(r[3] or ""),
                        canonical_domain(r[4]).lower() if r[4] is not None else "",
                        str(r[5] or "").lower(),
                        str(r[6] or "").lower() in ("deprecated", "archived"),
                        r[7] is not None,
                    )
                    for r in conn.execute(sql)
                ]
            except sqlite3.Error:
                return None
            if not rows:
                return None
            idx = core.PageRamIndex(rows, use_porter=use_porter)

        if hasattr(idx, "ram_bytes") and idx.ram_bytes() > max_bytes:
            return None
        if snap_path is not None and hasattr(idx, "save_snapshot"):
            try:
                idx.save_snapshot(str(snap_path), stamp_bytes)
            except OSError:
                pass
        _SNAPSHOT = {
            "db_path": db_path,
            "dv": dv,
            "tc": tc,
            "sv": sv,
            "footprint": footprint,
            "index": idx,
        }
        return idx


def search_pages(
    conn: sqlite3.Connection,
    terms: list[str],
    *,
    limit: int = 50,
    scope: dict | None = None,
    rescue_term_probes: int = 16,
    rescue_match_budget: int = 1500,
) -> list[dict] | None:
    """Serve FTS5 conjunction + rescue disjunction from resident PageRamIndex when eligible."""
    if not terms or limit <= 0:
        return None
    idx = _acquire_page_index(conn)
    if idx is None:
        return None
    enforce_page_join = scope is not None
    domain = canonical_domain(scope.get("domain")).lower() if (scope and scope.get("domain")) else None
    cluster = str(scope.get("cluster") or "").lower() if (scope and scope.get("cluster")) else None
    include_history = bool(scope.get("include_history", True)) if scope is not None else True

    raw = idx.search(
        list(terms),
        int(limit),
        enforce_page_join,
        domain,
        cluster,
        include_history,
        int(rescue_term_probes),
        int(rescue_match_budget),
    )
    if raw is None:
        return None
    return [
        {
            "node_key": node_key,
            "title": title,
            "summary": summary,
            "rank": float(rank),
        }
        for node_key, title, summary, rank in raw
    ]
