"""Bounded resident RAM engine for exact operational-memory retrieval.

Wraps the native ``MemoryRamIndex`` snapshot (CSR n-gram postings + dense columnar
document metadata) behind strict freshness, transaction, and memory bounds. Any
unavailable, stale, in-transaction, or budget-exceeded state returns ``None`` so
callers fall back seamlessly to the SQLite/scan paths.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
import sqlite3
import threading

from vector_lake import memory_gram_index as gram
from vector_lake import retrieval_runtime as runtime
from vector_lake.native_core import load_native_core

log = logging.getLogger("vector-lake-memory-ram")

DEFAULT_MEMORY_RAM_MAX_BYTES = 160 * 1024 * 1024  # 160 MiB
LONG_TERM_CACHE_LIMIT = 512
GRAM_FETCH_BATCH = 10_000
DOC_FETCH_BATCH = 4_000
VERIFY_FETCH_BATCH = 4_000

_LOCK = threading.RLock()
_SNAPSHOT: _RamSnapshot | None = None
_PID = os.getpid()


@dataclass
class _RamSnapshot:
    db_identity: tuple
    stamp: tuple
    purpose_key: tuple
    index: object
    long_term_cache: OrderedDict[str, list[tuple[int, int]]]


def max_ram_bytes() -> int:
    raw = os.environ.get("VECTOR_LAKE_MEMORY_RAM_MAX_BYTES")
    if raw is None or not str(raw).strip():
        return DEFAULT_MEMORY_RAM_MAX_BYTES
    try:
        return max(0, int(str(raw).strip()))
    except ValueError:
        log.warning("Ignoring unparsable VECTOR_LAKE_MEMORY_RAM_MAX_BYTES=%r", raw)
        return DEFAULT_MEMORY_RAM_MAX_BYTES


def clear() -> None:
    """Drop the resident RAM index snapshot."""
    global _SNAPSHOT
    with _LOCK:
        _SNAPSHOT = None


def _after_fork() -> None:
    global _LOCK, _SNAPSHOT, _PID
    _LOCK = threading.RLock()
    _SNAPSHOT = None
    _PID = os.getpid()


if hasattr(os, "register_at_fork"):
    try:
        os.register_at_fork(after_in_child=_after_fork)
    except RuntimeError:
        pass


def _db_identity(conn: sqlite3.Connection) -> tuple | None:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            path = str(row[2] or "")
            if not path:
                return None  # :memory: database is connection-local; never cache globally
            return ("file", path)
    return None


@contextmanager
def _read_snapshot(conn: sqlite3.Connection):
    runtime.track_connection(conn)
    owned = not conn.in_transaction
    query_only = conn.execute("PRAGMA query_only").fetchone()[0]
    changed_flag = not query_only
    if changed_flag:
        conn.execute("PRAGMA query_only=ON")
    try:
        if owned:
            conn.execute("BEGIN")
        try:
            yield
        finally:
            if owned:
                conn.rollback()
    finally:
        if changed_flag:
            conn.execute("PRAGMA query_only=OFF")


def _purpose_signature() -> tuple[tuple, float, list[str]]:
    from vector_lake import governance_store as store

    vectors = store.get_purpose_vectors()
    keywords = sorted(str(k).lower() for k in (vectors.get("keywords") or []) if k)
    boost = float(vectors.get("weight_boost") or 0.0)
    # Include resolved meta dir in key so isolated test dirs never alias each other.
    meta_dir = str(store.get_meta_dir())
    return (meta_dir, boost, tuple(keywords)), boost, keywords


def _gram_state_stamp(conn: sqlite3.Connection) -> tuple | None:
    if not gram.ensure_memory_gram_index() or not gram.gram_index_usable():
        return None
    state = gram.gram_index_state()
    dirty_total = int(
        conn.execute("SELECT COUNT(*) FROM operational_memory_gram_dirty").fetchone()[0] or 0
    )
    return (
        int(state.get("base_docs") or 0),
        int(state.get("gram_count") or 0),
        int(state.get("postings_count") or 0),
        str(state.get("updated_at") or ""),
        dirty_total,
    )


def _connection_stamp(conn: sqlite3.Connection, gram_stamp: tuple) -> tuple:
    return (
        int(conn.execute("PRAGMA data_version").fetchone()[0]),
        int(conn.total_changes),
        int(conn.execute("PRAGMA schema_version").fetchone()[0]),
        gram_stamp,
    )


def _build_snapshot(
    conn: sqlite3.Connection,
    core,
    db_id: tuple,
    max_bytes: int,
    purpose_key: tuple,
    purpose_keywords: list[str],
) -> _RamSnapshot | None:
    with _read_snapshot(conn):
        gram_stamp = _gram_state_stamp(conn)
        if gram_stamp is None:
            return None
        row = conn.execute("SELECT COALESCE(MAX(doc), 0) FROM operational_memory_gram_docs").fetchone()
        max_doc = int(row[0] or 0)
        skip_docs = gram.skip_doc_set(conn)

        builder = core.MemoryRamIndexBuilder(max_doc, max_bytes, list(purpose_keywords))

        cursor = conn.execute("SELECT gram, postings FROM operational_memory_gram")
        try:
            while True:
                batch = cursor.fetchmany(GRAM_FETCH_BATCH)
                if not batch:
                    break
                rows = [(str(r[0]), bytes(r[1])) for r in batch]
                if not builder.add_grams(rows):
                    return None
        finally:
            cursor.close()

        doc_cursor = conn.execute(
            "SELECT g.doc, i.memory_id, i.memory_type, "
            "lower(COALESCE(NULLIF(i.memory_domain, ''), p.domain, '')), "
            "lower(COALESCE(NULLIF(i.memory_cluster, ''), p.topic_cluster, '')), "
            "i.updated_rank, CAST(m.data_json AS BLOB) "
            "FROM operational_memory_gram_docs g "
            "JOIN operational_memory_index i ON i.memory_id = g.memory_id "
            "JOIN operational_memory m ON m.memory_id = i.memory_id "
            "LEFT JOIN page_index_nodes p ON p.node_key = i.page_key"
        )
        try:
            while True:
                batch = doc_cursor.fetchmany(DOC_FETCH_BATCH)
                if not batch:
                    break
                rows = []
                for r in batch:
                    doc = int(r[0])
                    if doc in skip_docs:
                        continue
                    rows.append((
                        doc,
                        str(r[1]),
                        str(r[2] or "fact"),
                        str(r[3] or ""),
                        str(r[4] or ""),
                        float(r[5] or 0.0),
                        bytes(r[6]),
                    ))
                if rows and not builder.add_raw_docs(rows):
                    return None
        finally:
            doc_cursor.close()

        index = builder.finish()
        stamp = _connection_stamp(conn, gram_stamp)
        return _RamSnapshot(
            db_identity=db_id,
            stamp=stamp,
            purpose_key=purpose_key,
            index=index,
            long_term_cache=OrderedDict(),
        )


def _acquire_snapshot(conn: sqlite3.Connection, *, allow_read_tx: bool = False):
    global _SNAPSHOT, _PID
    core, _ = load_native_core()
    if core is None or not hasattr(core, "MemoryRamIndex") or not hasattr(core, "MemoryRamIndexBuilder"):
        return None, 0.0
    max_bytes = max_ram_bytes()
    if max_bytes <= 0 or (conn.in_transaction and not allow_read_tx):
        return None, 0.0
    db_id = _db_identity(conn)
    if db_id is None:
        return None, 0.0

    purpose_key, purpose_boost, purpose_keywords = _purpose_signature()
    with _LOCK:
        if _PID != os.getpid():
            _SNAPSHOT = None
            _PID = os.getpid()

        snap = _SNAPSHOT
        if snap is not None and snap.db_identity == db_id and snap.purpose_key == purpose_key:
            dv = int(conn.execute("PRAGMA data_version").fetchone()[0])
            tc = int(conn.total_changes)
            sv = int(conn.execute("PRAGMA schema_version").fetchone()[0])
            if snap.stamp[0] == dv and snap.stamp[1] == tc and snap.stamp[2] == sv:
                return snap, purpose_boost
            # Connection changes or external write occurred; check whether gram state moved.
            gram_stamp = _gram_state_stamp(conn)
            if gram_stamp is None:
                _SNAPSHOT = None
                return None, purpose_boost
            if snap.stamp[3] == gram_stamp and dv == snap.stamp[0] and tc == snap.stamp[1] and sv == snap.stamp[2]:
                return snap, purpose_boost

        built = _build_snapshot(conn, core, db_id, max_bytes, purpose_key, purpose_keywords)
        _SNAPSHOT = built
        return built, purpose_boost


def _resolve_long_term_postings(
    conn: sqlite3.Connection,
    snap: _RamSnapshot,
    long_terms: list[str],
) -> list[tuple[str, list[tuple[int, int]]]]:
    if not long_terms:
        return []
    result: list[tuple[str, list[tuple[int, int]]]] = []
    missing: list[str] = []
    with _LOCK:
        for term in long_terms:
            cached = snap.long_term_cache.get(term)
            if cached is not None:
                snap.long_term_cache.move_to_end(term)
                result.append((term, cached))
            else:
                missing.append(term)
    if not missing:
        return result

    candidates_by_term: dict[str, list[int]] = {}
    needed_docs: set[int] = set()
    for term in missing:
        bigrams = sorted({term[i : i + 2] for i in range(len(term) - 1)})
        docs = snap.index.intersect_bigrams(bigrams)
        candidates_by_term[term] = docs
        needed_docs.update(docs)

    blobs: dict[int, tuple[str, str, str]] = {}
    if needed_docs:
        ordered = sorted(needed_docs)
        for start in range(0, len(ordered), VERIFY_FETCH_BATCH):
            chunk = ordered[start : start + VERIFY_FETCH_BATCH]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT g.doc, i.key_blob, i.text_blob, i.page_blob "
                f"FROM operational_memory_gram_docs g "
                f"JOIN operational_memory_index i ON i.memory_id = g.memory_id "
                f"WHERE g.doc IN ({placeholders})",
                chunk,
            ):
                blobs[int(row[0])] = (str(row[1]), str(row[2]), str(row[3]))

    newly_resolved: dict[str, list[tuple[int, int]]] = {}
    for term in missing:
        postings: list[tuple[int, int]] = []
        for doc in candidates_by_term[term]:
            fields = blobs.get(doc)
            if fields is None:
                continue
            mask = 0
            if term in fields[0]:
                mask |= 1
            if term in fields[1]:
                mask |= 2
            if term in fields[2]:
                mask |= 4
            if mask:
                postings.append((doc, mask))
        newly_resolved[term] = postings
        result.append((term, postings))

    with _LOCK:
        for term, postings in newly_resolved.items():
            snap.long_term_cache[term] = postings
            snap.long_term_cache.move_to_end(term)
            while len(snap.long_term_cache) > LONG_TERM_CACHE_LIMIT:
                snap.long_term_cache.popitem(last=False)
    return result


def _now_micros(now) -> int:
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = now - epoch
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def _fetch_payloads_by_memory_id(conn: sqlite3.Connection, memory_ids: list[str]) -> dict[str, tuple[dict, int]]:
    by_id: dict[str, tuple[dict, int]] = {}
    ordered = list(dict.fromkeys(str(mid) for mid in memory_ids if mid))
    if not ordered:
        return by_id
    for start in range(0, len(ordered), 400):
        chunk = ordered[start : start + 400]
        placeholders = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"SELECT memory_id, data_json FROM operational_memory WHERE memory_id IN ({placeholders})",
            chunk,
        ):
            raw = row[1]
            by_id[str(row[0])] = (json.loads(raw), len(raw))
    return by_id


def _fetch_memory_ids_by_docs(conn: sqlite3.Connection, docs: list[int]) -> list[str]:
    if not docs:
        return []
    ids: list[str] = []
    ordered = sorted({int(d) for d in docs})
    for start in range(0, len(ordered), 400):
        chunk = ordered[start : start + 400]
        placeholders = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"SELECT memory_id FROM operational_memory_gram_docs WHERE doc IN ({placeholders})",
            chunk,
        ):
            ids.append(str(row[0]))
    return ids


def search_memory_ram(
    conn: sqlite3.Connection,
    terms: list[str],
    windows: list[tuple[int, bool, set[str] | None]],
    *,
    domain: str | None = None,
    cluster: str | None = None,
    now=None,
    fact_entity=None,
    display_groups: bool = False,
    allow_read_tx: bool = False,
) -> list[list[dict]] | None:
    """Answer multi-window operational memory queries from the bounded Rust RAM index.

    Returns ``None`` if the resident index is disabled, unusable, in a write
    transaction, or hits an overflow fallback bound.
    """
    from vector_lake import governance_store as store

    if not windows or any(top_k < 0 for top_k, _, _ in windows):
        return None
    if not any(top_k > 0 for top_k, _, _ in windows):
        return [[] for _ in windows]

    snap, purpose_boost = _acquire_snapshot(conn, allow_read_tx=allow_read_tx)
    if snap is None:
        return None

    domain_aliases = store._scope_domain_aliases(domain) if domain else []
    domain_ids, cluster_id, empty_scope, total_docs = snap.index.resolve_scope(
        domain_aliases, cluster
    )
    if empty_scope or total_docs == 0:
        return [[] for _ in windows]

    orig_limits = [top_k for top_k, _, _ in windows]
    eff_limits = [
        (max(top_k * store.MEMORY_SEARCH_RESULT_WINDOW, top_k + 16) if display_groups else top_k)
        if top_k > 0 else 0
        for top_k, _, _ in windows
    ]
    # Add a small tie-margin when fact_entity is inactive so oracle score_memory_items
    # settles boundary ties identically.
    rust_windows = [
        (
            (eff_k + 8) if (eff_k > 0 and fact_entity is None) else eff_k,
            bool(include_history),
            sorted(allowed_types) if allowed_types else None,
        )
        for eff_k, (_, include_history, allowed_types) in zip(eff_limits, windows)
    ]

    all_terms = [t for t in terms if t]
    short_terms = [t for t in all_terms if len(t) <= 2]
    long_terms = [t for t in all_terms if len(t) > 2]
    long_postings = _resolve_long_term_postings(conn, snap, long_terms) if long_terms else []

    entity_page = fact_entity[0] if fact_entity is not None else None
    entity_id = (
        str(fact_entity[1].get("id"))
        if fact_entity is not None and fact_entity[1].get("id")
        else None
    )

    now = now or store._memory_now()
    df_map, resolved_total, win_candidates, dyn_docs, _dyn_rel, fact_overflow = (
        snap.index.search_windows(
            short_terms,
            long_postings,
            all_terms,
            total_docs,
            domain_ids,
            cluster_id,
            rust_windows,
            _now_micros(now),
            float(purpose_boost),
            entity_page,
            entity_id,
            fact_entity is not None,
        )
    )
    if fact_overflow:
        return None

    dyn_ids = _fetch_memory_ids_by_docs(conn, dyn_docs) if dyn_docs else []
    needed_ids: list[str] = list(dyn_ids)
    for candidates in win_candidates:
        for mid, _ in candidates:
            needed_ids.append(mid)
    payloads = _fetch_payloads_by_memory_id(conn, needed_ids) if needed_ids else {}

    if fact_entity is not None:
        from vector_lake.page_index_projection import _memory_matches_entity

    results: list[list[dict]] = []
    retained_bytes = 0
    retained_rows = 0
    for w_idx, (orig_k, include_history, allowed_types) in enumerate(windows):
        eff_k = eff_limits[w_idx]
        if orig_k <= 0:
            results.append([])
            continue
        candidates = win_candidates[w_idx]
        if fact_entity is not None:
            aligned_ids: list[str] = []
            for mid, needs_check in candidates:
                entry = payloads.get(mid)
                if entry is None:
                    continue
                item, _ = entry
                if not needs_check or _memory_matches_entity(item, fact_entity):
                    aligned_ids.append(mid)
                    if len(aligned_ids) >= eff_k + len(dyn_ids):
                        break
            pool_ids = aligned_ids + [mid for mid in dyn_ids if mid not in set(aligned_ids)]
            ordered_items = []
            window_bytes = 0
            for mid in pool_ids:
                entry = payloads.get(mid)
                if entry is None:
                    continue
                item, raw_len = entry
                if _memory_matches_entity(item, fact_entity):
                    ordered_items.append(item)
                    window_bytes += raw_len
        else:
            seen = set()
            ordered_items = []
            window_bytes = 0
            for mid, _ in candidates:
                if mid not in seen and mid in payloads:
                    seen.add(mid)
                    item, raw_len = payloads[mid]
                    ordered_items.append(item)
                    window_bytes += raw_len
            for mid in dyn_ids:
                if mid not in seen and mid in payloads:
                    seen.add(mid)
                    item, raw_len = payloads[mid]
                    ordered_items.append(item)
                    window_bytes += raw_len

        scored = store.score_memory_items(
            ordered_items,
            terms,
            eff_k,
            allowed_types=allowed_types,
            include_history=include_history,
            df=df_map,
            total=resolved_total,
            now=now,
        )
        if display_groups:
            scored = store._aggregate_memory_display(scored, orig_k)
        retained_rows += len(ordered_items)
        retained_bytes += window_bytes
        results.append(scored)

    runtime.backend("memory_index")
    runtime.generation("memory_scope", {
        "scanned_rows": resolved_total,
        "scanned_bytes": 0,
        "passes": 1,
        "retained_rows": retained_rows,
        "retained_bytes": retained_bytes,
        "source": "ram",
    })
    return results


def status() -> dict:
    snap = _SNAPSHOT
    return {
        "active": snap is not None,
        "max_bytes": max_ram_bytes(),
        "ram_bytes": snap.index.ram_bytes() if snap is not None else 0,
        "doc_count": snap.index.doc_count() if snap is not None else 0,
        "gram_count": snap.index.gram_count() if snap is not None else 0,
        "long_term_cache_entries": len(snap.long_term_cache) if snap is not None else 0,
    }
