"""Candidate retrieval followed by the original SQL full-precision L2 rerank.

Auto/ram can use a bounded optional RAM full scan. Explicit two_stage keeps the
binary path described below; unavailable shadows keep the legacy scan. Query
views pin selection, metadata and rerank to one readonly SQLite generation.

Why this shape (measured on the production corpus, 7162 x 3072, ``gemini-embedding-2``):

    vec0 float32 MATCH            227-254 ms   recall@10 1.0000  (today's path, ground truth)
    vec0 bit[3072] hamming           2.04 ms   recall@10 0.7167  (unusable alone)
    bit top-100 -> float rerank      3.38 ms   recall@10 1.0000
    vec0 lookup by ``page_key``      7.7 ms/vector             (trap: never fetch vectors by key)
    plain table lookup by ``rowid``  0.012 ms/vector

So the shortlist must come from a vec0 ``bit`` table (its scan is C-side and the tiny index is
cache-resident), and the rerank must address full-precision vectors by integer ``rowid`` -- an
``IN (page_key)`` fetch against the vec0 table costs more than scanning everything.

The shadow tables are derived data: ``build`` can be re-run at any time, and ``status`` reports
both membership and the recorded projection so a drifted or stale shadow is *unavailable* rather
than silently wrong.  Every write to the shadow happens inside the caller's transaction, so a
half-written vector cannot be observed.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import logging
import os
import sqlite3
import threading
from typing import Any

log = logging.getLogger(__name__)

FLOAT_TABLE = "vec_emb_float"
BITS_TABLE = "vec_emb_bits"
META_TABLE = "vec_emb_two_stage_meta"

# Knobs whose defaults come from the measurements above.  ``DEFAULT_SHORTLIST`` is deliberately
# above the 100 that sufficed on the production corpus: binary codes cannot order a crowd of
# near-duplicate vectors (measured: a synthetic 2000-row corpus at pairwise cosine ~0.96 lost true
# tail neighbours -- 0.2 overlap at k=100, 0.4 at k=256, 0.9 at k=1024 -- while the top hit stayed
# correct).  Depth buys margin for such regions; the adaptive "extend until the boundary is not
# inside a tie crowd" rule is the next step, not implemented here.
DEFAULT_SHORTLIST = 256
DEFAULT_FUSION_MODES = ("auto", "ram", "compact", "two_stage", "legacy")
DEFAULT_RAM_SHORTLIST = 64
_VIEWS = threading.local()
_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_CACHE: dict[tuple, dict | None] = {}
_STATUS_CACHE_LIMIT = 16


def invalidate_status_cache() -> None:
    """Clear the cached two-stage status snapshot."""
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE.clear()


def _status_cache_key(conn: sqlite3.Connection) -> tuple | None:
    if conn.in_transaction:
        try:
            if not bool(conn.execute("PRAGMA query_only").fetchone()[0]):
                return None
        except sqlite3.Error:
            return None
    try:
        db_path = ""
        for row in conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main":
                db_path = str(row[2] or "")
                break
        if not db_path:
            return None
        sv = int(conn.execute("PRAGMA schema_version").fetchone()[0])
        from vector_lake import scoped_retrieval_index
        vec_rev = scoped_retrieval_index.vector_revision(conn)
        if vec_rev is not None:
            proj_row = conn.execute(
                "SELECT model, dimension FROM vec_embedding_projection WHERE id = 1"
            ).fetchone()
            proj_key = (str(proj_row[0] or ""), int(proj_row[1] or 0)) if proj_row is not None else None
            return (db_path, sv, vec_rev, proj_key)
        dv = int(conn.execute("PRAGMA data_version").fetchone()[0])
        tc = int(conn.total_changes)
        return (db_path, dv, tc, sv, None)
    except sqlite3.Error:
        return None


def _reset_views_after_fork() -> None:
    global _VIEWS
    _VIEWS = threading.local()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_views_after_fork)


def mode() -> str:
    """``auto`` prefers optional RAM candidates; scoring stays SQL. Explicit two_stage is binary."""
    requested = os.environ.get("VECTOR_LAKE_VECTOR_INDEX", "auto").strip().lower()
    if requested not in DEFAULT_FUSION_MODES:
        log.warning("Unknown VECTOR_LAKE_VECTOR_INDEX=%r; using 'auto'.", requested)
        return "auto"
    return requested


def ensure_schema(conn: sqlite3.Connection, dimension: int | None = None) -> None:
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {FLOAT_TABLE} ("
        "  rowid INTEGER PRIMARY KEY,"
        "  page_key TEXT NOT NULL UNIQUE,"
        "  embedding BLOB NOT NULL"
        ")"
    )
    if dimension is None:
        _model, dimension = _dimension(conn)
    declared = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = ?", (BITS_TABLE,)
    ).fetchone()
    want = f"bits bit[{int(dimension)}]" if dimension else None
    # vec0 fixes the width at CREATE time: a projection at a new dimension must not inherit the
    # old table, or it would reject vectors under a name that still looks correct.
    if declared and want and want not in declared[0]:
        conn.execute(f"DROP TABLE {BITS_TABLE}")
        declared = None
    if not declared:
        if not want:
            raise ValueError("no recorded embedding projection; cannot size the bit index")
        conn.execute(
            f"CREATE VIRTUAL TABLE {BITS_TABLE} USING vec0("
            "  page_key TEXT PRIMARY KEY,"
            f"  {want}"
            ")"
        )
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {META_TABLE} ("
        "  id INTEGER PRIMARY KEY CHECK (id = 1),"
        "  model TEXT,"
        "  dimension INTEGER,"
        "  row_count INTEGER,"
        "  shortlist INTEGER,"
        "  written_at TEXT"
        ")"
    )


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = ? LIMIT 1", (name,)
    ).fetchone()
    return row is not None


def _dimension(conn: sqlite3.Connection) -> tuple[str | None, int | None]:
    row = conn.execute(
        "SELECT model, dimension FROM vec_embedding_projection WHERE id = 1"
    ).fetchone()
    if not row:
        return None, None
    return row[0], int(row[1]) if row[1] is not None else None


def status(conn: sqlite3.Connection) -> dict | None:
    """The shadow's recorded state, or ``None`` when it must not be trusted.

    Unavailable is a first-class answer: a missing, half-built, drifted or dimension-mismatched
    shadow falls back to the legacy scan instead of answering from stale vectors.
    """
    cache_key = _status_cache_key(conn)
    if cache_key is not None:
        with _STATUS_CACHE_LOCK:
            if cache_key in _STATUS_CACHE:
                cached = _STATUS_CACHE[cache_key]
                return dict(cached) if cached is not None else None

    res: dict | None = None
    for name in (FLOAT_TABLE, BITS_TABLE, META_TABLE):
        if not _table_exists(conn, name):
            break
    else:
        meta = conn.execute(
            f"SELECT model, dimension, row_count, shortlist, written_at FROM {META_TABLE} WHERE id = 1"
        ).fetchone()
        if meta:
            model, dimension, row_count, shortlist, written_at = meta
            projected_model, projected_dim = _dimension(conn)
            if projected_model == model and projected_dim == dimension:
                counts = {
                    "float": int(conn.execute(f"SELECT COUNT(*) FROM {FLOAT_TABLE}").fetchone()[0]),
                    "bits": int(conn.execute(f"SELECT COUNT(*) FROM {BITS_TABLE}").fetchone()[0]),
                    "live": int(conn.execute("SELECT COUNT(*) FROM vec_embeddings").fetchone()[0]),
                }
                # ``mirror_write``/``mirror_delete`` keep the shadow in step with the live table, so the
                # invariant is that the three agree now -- not that they equal the count captured at build
                # time, which any legitimate write after the build would break.
                if len(set(counts.values())) == 1:
                    drift = conn.execute(
                        f"SELECT 1 FROM vec_embeddings e "
                        f"LEFT JOIN {FLOAT_TABLE} f ON f.page_key = e.page_key "
                        f"WHERE f.page_key IS NULL LIMIT 1"
                    ).fetchone()
                    if drift is None:
                        from vector_lake import scoped_retrieval_index
                        res = {
                            "model": model,
                            "dimension": dimension,
                            "vector_revision": scoped_retrieval_index.vector_revision(conn),
                            "row_count": counts["live"],
                            "built_row_count": row_count,
                            "shortlist": int(shortlist or DEFAULT_SHORTLIST),
                            "written_at": written_at,
                        }

    if cache_key is not None:
        with _STATUS_CACHE_LOCK:
            if len(_STATUS_CACHE) >= _STATUS_CACHE_LIMIT:
                _STATUS_CACHE.clear()
            _STATUS_CACHE[cache_key] = dict(res) if res is not None else None
    return res


def build(conn: sqlite3.Connection, *, shortlist: int = DEFAULT_SHORTLIST) -> dict:
    """(Re)build both shadow tables from ``vec_embeddings``.

    Must be called inside a transaction; the caller commits.  Non-unit vectors are rejected by the
    ``1 - d^2/2`` conversion the product uses, so the copy stays byte-identical to the source.
    """
    ensure_schema(conn)
    model, dimension = _dimension(conn)
    if dimension is None:
        raise ValueError("no recorded embedding projection; refusing to build a blind shadow index")
    conn.execute(f"DELETE FROM {FLOAT_TABLE}")
    conn.execute(f"DELETE FROM {BITS_TABLE}")
    conn.execute(
        f"INSERT INTO {FLOAT_TABLE}(page_key, embedding) SELECT page_key, embedding FROM vec_embeddings"
    )
    conn.execute(
        f"INSERT INTO {BITS_TABLE}(page_key, bits)"
        f" SELECT page_key, vec_quantize_binary(vec_f32(embedding)) FROM vec_embeddings"
    )
    row_count = int(conn.execute("SELECT COUNT(*) FROM vec_embeddings").fetchone()[0])
    conn.execute(
        f"INSERT INTO {META_TABLE}(id, model, dimension, row_count, shortlist, written_at)"
        " VALUES (1, ?, ?, ?, ?, datetime('now'))"
        " ON CONFLICT(id) DO UPDATE SET model = excluded.model, dimension = excluded.dimension,"
        " row_count = excluded.row_count, shortlist = excluded.shortlist,"
        " written_at = excluded.written_at",
        (model, dimension, row_count, int(shortlist)),
    )
    invalidate_status_cache()
    return {"row_count": row_count, "model": model, "dimension": dimension, "shortlist": shortlist}


@dataclass
class QueryView:
    conn: sqlite3.Connection
    state: dict | None
    requested_mode: str
    backend: str
    lease: Any = None
    owned: bool = False
    state_token: tuple = ()

    @property
    def stamp(self) -> tuple:
        return (self.requested_mode, self.backend,
                self.conn.execute("PRAGMA data_version").fetchone()[0], self.conn.total_changes,
                self.conn.execute("PRAGMA schema_version").fetchone()[0])


def _current_view(conn: sqlite3.Connection) -> QueryView | None:
    view = getattr(_VIEWS, "current", None)
    return view if view is not None and view.conn is conn else None


def _projection_digest(conn, table=FLOAT_TABLE):
    from vector_lake.retrieval_runtime import checkpoint
    digest = hashlib.sha256()
    cursor = conn.execute(f'SELECT page_key, embedding FROM {table} ORDER BY page_key')
    try:
        for key, blob in cursor:
            checkpoint()
            encoded = key.encode('utf-8')
            digest.update(len(encoded).to_bytes(8, 'little'))
            digest.update(encoded)
            digest.update(blob)
    finally:
        cursor.close()
    return digest.hexdigest()


@contextmanager
def query_view(conn: sqlite3.Connection, *, status_hint: tuple | None = None):
    """Keep candidate/selector/SQL rerank on one snapshot; never own a caller's transaction.

    A borrowed transaction never caches data that a rollback could undo. Auto/ram
    retain exact SQL selection when a RAM lease cannot be acquired; only explicit
    two_stage opts into binary approximation.
    """
    nested = _current_view(conn)
    if nested is not None:
        yield nested
        return
    owned = not getattr(conn, "in_transaction", True)
    requested = mode()
    query_only = None
    previous = getattr(_VIEWS, "current", None)
    view = None
    try:
        if owned:
            query_only = conn.execute("PRAGMA query_only").fetchone()[0]
            conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN DEFERRED")
            # Pin before inspecting a reused token: a commit after this SELECT
            # belongs to the next view, not a mixture of two source generations.
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        state_token = ()
        if owned:
            state_token = (conn, os.getpid(), requested,
                           conn.execute("PRAGMA data_version").fetchone()[0], conn.total_changes,
                           conn.execute("PRAGMA schema_version").fetchone()[0])
        if requested == "legacy":
            state = None
        elif owned and status_hint is not None and status_hint[0] == state_token:
            state = status_hint[1]
        else:
            state = status(conn)
        lease = None
        if owned and state is not None and requested in ("auto", "ram"):
            from vector_lake import ram_candidate_index
            lease = ram_candidate_index.acquire(conn, state)
        compact_idx = None
        if owned and state is not None and (requested == "compact" or (requested == "auto" and lease is None)):
            from vector_lake import vector_ram_engine
            compact_idx = vector_ram_engine.acquire(conn, state)
        from vector_lake.retrieval_runtime import generation
        if state is not None:
            revision = state.get('vector_revision')
            content = None
            if revision is None or not owned:
                # Borrowed writes can roll back and reuse the transactional revision.
                content = (lease.snapshot.digest.hex() if lease is not None else
                           _projection_digest(conn, FLOAT_TABLE if requested == 'two_stage' else 'vec_embeddings'))
            generation('vectors', (state.get('model'), state.get('dimension'), state.get('row_count'),
                                   state.get('written_at'), revision, content))
        if requested in ('auto', 'ram') and lease is None and compact_idx is None:
            state = None
        elif requested == 'compact' and compact_idx is None:
            state = None
        backend = (
            "legacy" if state is None
            else "ram" if lease is not None
            else "compact" if compact_idx is not None
            else "two_stage"
        )
        from vector_lake.retrieval_runtime import backend as record_backend
        record_backend('exact_sql' if backend == 'legacy' else backend)
        view = QueryView(conn, state, requested, backend, lease, owned, state_token)
        _VIEWS.current = view
        yield view
    finally:
        _VIEWS.current = previous
        if view is not None and view.lease is not None:
            view.lease.close()
        if owned and query_only is not None:
            try:
                conn.rollback()
            finally:
                conn.execute("PRAGMA query_only = ON" if query_only else "PRAGMA query_only = OFF")


def shortlist_keys(
    conn: sqlite3.Connection,
    query_blob: bytes,
    k: int,
    *,
    state: dict | None = None,
) -> list[str]:
    """Candidate keys without final scores; exactly the requested depth.

    Inside a query view this uses its RAM lease when available; standalone calls
    retain the old binary kernel. Metadata rejection still precedes SQL rerank.
    """
    view = _current_view(conn)
    if view is not None and view.lease is not None:
        return view.lease.shortlist(query_blob, k)
    if view is not None and view.backend == "compact" and view.state is not None:
        from vector_lake import vector_ram_engine
        hits = vector_ram_engine.search(conn, view.state, query_blob, k, shortlist=max(int(k), DEFAULT_SHORTLIST))
        if hits is not None:
            return [key for key, _ in hits]
    rows = conn.execute(
        f"SELECT page_key FROM {BITS_TABLE}"
        " WHERE bits MATCH vec_bit(vec_quantize_binary(vec_f32(?))) AND k = ?"
        " ORDER BY distance",
        (query_blob, max(1, int(k))),
    ).fetchall()
    return [row[0] for row in rows]


def rerank_keys(
    conn: sqlite3.Connection,
    query_blob: bytes,
    keys,
    limit: int,
) -> list[tuple[str, float]]:
    """Exact L2 over *only* the given keys, ascending; ``[(page_key, distance)]``."""
    keys = list(keys)
    if not keys:
        return []
    marks = ",".join("?" * len(keys))
    rows = conn.execute(
        f"SELECT page_key, vec_distance_l2(embedding, vec_f32(?)) AS d FROM {FLOAT_TABLE}"
        f" WHERE page_key IN ({marks}) ORDER BY d LIMIT ?",
        (query_blob, *keys, max(1, int(limit))),
    ).fetchall()
    return [(row[0], float(row[1])) for row in rows]


def _ram_direct_score_enabled() -> bool:
    raw = os.environ.get("VECTOR_LAKE_RAM_DIRECT_SCORE", "0").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def search(
    conn: sqlite3.Connection,
    query_blob: bytes,
    limit: int,
    *,
    state: dict,
) -> list[tuple[str, float]]:
    """``[(page_key, original SQL L2 distance)]`` from this view's candidate arm.

    RAM is an exact float32 scan for candidate selection, not an alternate final
    scorer. Floating/tie boundaries may differ from the full SQL scan. Explicit
    binary retains its recorded shortlist floor; RAM uses a floor of64.
    """
    with query_view(conn) as view:
        if view.state is None:
            rows = conn.execute(
                "SELECT page_key, distance FROM vec_embeddings"
                " WHERE embedding MATCH ? AND k = ? ORDER BY distance", (query_blob, limit)
            ).fetchall()
            return [(row[0], float(row[1])) for row in rows]
        if (
            view.backend == "ram"
            and view.lease is not None
            and _ram_direct_score_enabled()
            and hasattr(view.lease, "shortlist_with_scores")
        ):
            return view.lease.shortlist_with_scores(query_blob, limit)
        floor = DEFAULT_RAM_SHORTLIST if view.backend == "ram" else int(
            view.state.get("shortlist") or DEFAULT_SHORTLIST
        )
        shortlist = max(int(limit), floor)
        return rerank_keys(
            conn, query_blob, shortlist_keys(conn, query_blob, shortlist, state=view.state), limit
        )


def rebuild_report(dry_run: bool = True, shortlist: int = DEFAULT_SHORTLIST) -> str:
    """Human-readable (re)build of the shadow index, for the CLI.

    Recovery path for a shadow that ``status`` reports unavailable -- after a projection change, a
    dimension change, or a first install.  Dry-run reports what would be rebuilt without writing.
    """
    from vector_lake import db_store

    conn = db_store.get_connection()
    before = status(conn)
    live = int(conn.execute("SELECT COUNT(*) FROM vec_embeddings").fetchone()[0])
    model, dimension = _dimension(conn)
    if dry_run:
        return (
            f"[DRY-RUN] shadow index: {'available' if before else 'unavailable'}; "
            f"would rebuild {live} vectors (projection {model}/{dimension}) with shortlist {shortlist}"
        )
    import time

    started = time.perf_counter()
    with db_store.transaction():
        info = build(conn, shortlist=shortlist)
    elapsed = time.perf_counter() - started
    after = status(conn)
    invalidate_status_cache()
    return (
        f"Rebuilt shadow index: {info['row_count']} vectors in {elapsed:.1f}s "
        f"(projection {info['model']}/{info['dimension']}, shortlist {info['shortlist']}); "
        f"status now {'available' if after else 'unavailable'}"
    )


def mirror_write(conn: sqlite3.Connection, page_key: str, query_blob: bytes) -> None:
    """Keep the shadow current for one vector, inside the caller's transaction.

    A no-op when the shadow is absent, so a host that never built it pays nothing (the search path
    falls back on the same condition).
    """
    if not _table_exists(conn, FLOAT_TABLE):
        return
    conn.execute(f"DELETE FROM {FLOAT_TABLE} WHERE page_key = ?", (str(page_key),))
    conn.execute(
        f"INSERT INTO {FLOAT_TABLE}(page_key, embedding) VALUES (?, ?)", (str(page_key), query_blob)
    )
    if _table_exists(conn, BITS_TABLE):
        conn.execute(f"DELETE FROM {BITS_TABLE} WHERE page_key = ?", (str(page_key),))
        conn.execute(
            f"INSERT INTO {BITS_TABLE}(page_key, bits)"
            " VALUES (?, vec_quantize_binary(vec_f32(?)))",
            (str(page_key), query_blob),
        )
    invalidate_status_cache()


def mirror_delete(conn: sqlite3.Connection, page_keys) -> None:
    """Remove shadow rows for vectors that are being deleted, inside the caller's transaction."""
    if not _table_exists(conn, FLOAT_TABLE):
        return
    keys = [(str(key),) for key in page_keys]
    conn.executemany(f"DELETE FROM {FLOAT_TABLE} WHERE page_key = ?", keys)
    if _table_exists(conn, BITS_TABLE):
        conn.executemany(f"DELETE FROM {BITS_TABLE} WHERE page_key = ?", keys)
    invalidate_status_cache()
