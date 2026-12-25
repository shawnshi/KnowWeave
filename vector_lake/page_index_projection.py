"""SQLite projection of ``index.json`` for the read paths.

``index.json`` stays the sovereign, portable artifact: it is what an operator can
inspect, diff and ship.  But it is one document, so every reader had to parse the
whole thing and rebuild derived structures from scratch:

* ``_search_scored_pages`` parsed the file once per process (18 MB / 0.2 s on the
  live 7 178-node corpus, and the parsed dict is a much larger object graph), and
  rebuilt a 30 140-edge undirected adjacency dict on *every* query;
* ``assemble_context`` re-parsed the whole file to render a 50-line summary;
* at 10^5 nodes the file is the dominant read cost and the in-memory dict is the
  dominant memory cost.

This module projects what the read paths consume into SQLite:

``page_index_nodes``
    One row per node: the filter columns as real columns plus ``node_json`` for
    full fidelity, because ``filter_expr`` is a caller-supplied expression over
    arbitrary node fields.  Read paths fetch only the keys they actually need, so
    the 7 178-node dict never has to exist in memory.

``page_index_edges``
    ``weighted_edges`` with an explicit ``sequence`` column.  It is the only database
    projection of that set -- a second table used to mirror it, was removed on 2026-09-18 because
    nothing read it -- and it derives from the published file, which is the source.  The sequence
    preserves ``index.json``'s edge
    order, which the two-step personalised PageRank walk is sensitive to.
    The undirected adjacency is built once per process and reused.

``page_index_state``
    ``(index_mtime, index_size)`` of the ``index.json`` this projection was built
    from, so an out-of-band rewrite is detected with one ``stat`` instead of a
    parse, and the projection repairs itself.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from types import MappingProxyType

from vector_lake.db_store import (
    get_cache_revision,
    get_connection,
    get_db_path,
    init_db,
    read_snapshot,
    transaction,
)
from vector_lake.link_resolution import build_link_map, declared_names_from_nodes, resolve_link_target
from vector_lake.wiki_utils import get_index_path
from vector_lake.schema_validator import canonical_domain
from vector_lake.node_vocabulary import strip_prefix
from vector_lake import retrieval_runtime as runtime
from vector_lake.wiki_utils import get_meta_dir

log = logging.getLogger("vector-lake-page-index")

ADJACENCY_CACHE_LIMIT = 1
SCOPED_ADJACENCY_CACHE_LIMIT = 8
SCOPED_ADJACENCY_REFERENCE_LIMIT = 200_000

ScopedAdjacency = Mapping[str, tuple[tuple[str, float], ...]]

# ``link_target_resolver`` memo.  Keyed on the two index-only numbers below, so a per-page
# caller pays one build per index change, not one per page.
_LINK_RESOLVER_CACHE: dict = {"fingerprint": None, "resolver": None}
_LINK_RESOLVER_LOCK = threading.Lock()


def link_target_resolver():
    """``resolve(name) -> page key | None`` over the published node index, or ``None``.

    Who answers "which page does this link name" is ``link_resolution``; this is the adapter that
    hands it the index it resolves against.  It exists because the two producers of edges had two
    rules: the indexer resolved through ``link_resolution``, while ``claim_extractor`` stored the
    link's **literal text** as the edge target -- the "one question, two answers" defect the
    resolution module was created to end, still live on the claim-graph side.  Live measurement of
    where that left the corpus: 232 of 10 487 ``claim_graph_edges`` rows had an endpoint no page
    answers, 230 of which the resolver could answer (``Concept_CoMET`` -> ``Product_CoMET``).

    Memoised against the node projection's row count and highest rowid -- both index-only reads,
    0.2 ms warm on the live corpus -- so a 7 000-page batch pays one 0.20 s build instead of 7 000.

    Returns ``None`` when the projection is empty, absent, or unreadable.  A caller must then keep
    the target as written: no index means no answer, and guessing one would invent a page key.
    """
    # ``get_connection`` *creates* the database file when it is absent, and this is called from
    # the extractor, which runs on dry-run paths too -- ``migrate_existing_wiki(dry_run=True)``
    # asserts that no SQLite file appears, and it did.  A database that does not exist has no
    # index to answer with, so the guard is also the honest answer: keep the target as written.
    if not get_db_path().exists():
        return None
    try:
        conn = get_connection()
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM page_index_nodes"
        ).fetchone()
    except sqlite3.Error as exc:
        log.debug("No node index to resolve link targets against: %s", exc)
        return None
    count, highest = int(row[0]), int(row[1])
    if not count:
        return None
    # The database identity is part of the key, not only the row numbers: two isolated corpora
    # (tests, a backup being inspected) can both hold one node, and a memo keyed on the numbers
    # alone would answer one with the other's index.  Same reason ``tool_timeline``'s parity
    # fingerprint carries the path.
    page_rev = get_cache_revision(conn, "page_index_nodes")
    adj_gen = adjacency_generation()
    if page_rev is not None:
        fingerprint = (str(get_db_path()), count, highest, "rev", page_rev, adj_gen)
    else:
        data_version = int(conn.execute("PRAGMA data_version").fetchone()[0])
        total_changes = int(conn.total_changes)
        fingerprint = (str(get_db_path()), count, highest, data_version, total_changes, adj_gen)
    with _LINK_RESOLVER_LOCK:
        if _LINK_RESOLVER_CACHE["fingerprint"] == fingerprint:
            return _LINK_RESOLVER_CACHE["resolver"]

        nodes: dict[str, dict] = {}
        for node in conn.execute("SELECT node_key, node_json FROM page_index_nodes"):
            try:
                payload = json.loads(node["node_json"])
            except (TypeError, ValueError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            nodes[str(node["node_key"])] = {
                "title": payload.get("title"),
                "aliases": payload.get("aliases") or [],
            }
        link_map, _core_pages, unique_cores, _contested = build_link_map(
            nodes.keys(), declared_names_from_nodes(nodes)
        )
        resolver = lambda target: resolve_link_target(str(target), link_map, unique_cores)  # noqa: E731
        _LINK_RESOLVER_CACHE["fingerprint"] = fingerprint
        _LINK_RESOLVER_CACHE["resolver"] = resolver
        return resolver

def index_file_stamp() -> tuple[float, int] | None:
    path = get_index_path()
    if not path.exists():
        return None
    stat = path.stat()
    return (stat.st_mtime, stat.st_size)


# --- writer-reported staleness ----------------------------------------------
#
# ``indexer._write_index`` refreshes this projection right after it rewrites
# ``index.json``.  When that refresh loses the write lock, the failure used to be
# swallowed as a log line, so the next reader silently paid for the rebuild -- and
# was the only party who could report it.  The marker records the failure where
# the reader can see it: it travels with the database, is written with an atomic
# replace, and never blocks, because the situation it describes is precisely the
# one where the database is unavailable to us.

STALE_MARKER_NAME = "page_index_projection.stale.json"


def stale_marker_path():
    return get_meta_dir() / STALE_MARKER_NAME


def projection_stale() -> dict | None:
    """The last writer-reported refresh failure, or ``None`` when there is none."""
    path = stale_marker_path()
    try:
        if not path.exists():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def mark_projection_stale(reason: str) -> None:
    """Record that a writer could not refresh the projection.  Never raises."""
    path = stale_marker_path()
    payload = {"reason": str(reason)[:500], "at": _utc_now()}
    stamp = index_file_stamp()
    if stamp is not None:
        payload["index_stamp"] = [stamp[0], stamp[1]]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        log.warning("Could not record projection staleness at %s: %s", path, exc)


def clear_projection_stale() -> None:
    """Drop the marker once the projection is known to be in step again."""
    path = stale_marker_path()
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("Could not clear projection staleness at %s: %s", path, exc)


def projection_state() -> dict | None:
    """The recorded stamp row, or ``None`` when the projection is absent.

    Tolerates a missing ``page_index_state`` table: readers run before
    ``init_db`` can be shown to be necessary, and a fresh database has no
    projection yet.  Treating that as "not current" sends the caller down the
    rebuild path; raising here would turn a cold lake into a hard error.
    """
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT index_mtime, index_size, node_count, edge_count, updated_at, edge_digest "
            "FROM page_index_state WHERE singleton = 1"
        ).fetchone()
    except sqlite3.OperationalError:
        # A database last initialised by an older build has no digest column yet;
        # it arrives with the next ``init_db``.  Until then the refresh path falls
        # back to rewriting edges, which is the behaviour that build had.
        try:
            row = conn.execute(
                "SELECT index_mtime, index_size, node_count, edge_count, updated_at "
                "FROM page_index_state WHERE singleton = 1"
            ).fetchone()
        except sqlite3.OperationalError:
            return None
    return dict(row) if row is not None else None


def projection_is_current() -> bool:
    stamp = index_file_stamp()
    if stamp is None:
        return False
    state = projection_state()
    if state is None:
        return False
    return (float(state["index_mtime"]), int(state["index_size"])) == stamp


def _node_columns(key: str, node: dict) -> tuple:
    """Full column tuple, including ``node_key`` (which is the dict key, not ``node['id']``)."""
    return (
        str(key),
        str(node.get("id") or ""),
        str(node.get("title") or ""),
        str(node.get("type") or ""),
        str(node.get("status") or ""),
        str(node.get("domain") or ""),
        str(node.get("topic_cluster") or ""),
        json.dumps(node, ensure_ascii=False),
    )


def _node_insert() -> str:
    return (
        "INSERT OR REPLACE INTO page_index_nodes "
        "(node_key, node_id, title, type, status, domain, topic_cluster, node_json) "
        "SELECT ?, ?, ?, ?, ?, ?, ?, ? WHERE NOT EXISTS ("
        "SELECT 1 FROM page_index_nodes WHERE node_key IS ? AND node_id IS ? "
        "AND title IS ? AND type IS ? AND status IS ? AND domain IS ? "
        "AND topic_cluster IS ? AND node_json IS ?)"
    )


def _weighted_edges_digest(index_data: dict) -> str | None:
    """Content digest of ``weighted_edges``; ``None`` when the key is absent.

    The stamp on ``page_index_state`` is ``(mtime, size)``, which changes on every
    ``index.json`` rewrite -- including the many rewrites that leave the topology
    untouched (a page edit with no link change, a governance pass, a decay tick).
    Without a content check every one of those rewrites re-projected all 1.6 M
    edge rows while holding the write lock.

    ``json.dumps`` then one hash, rather than a Python loop over the edges: on the
    live corpus this measures 1.58 s (1.36 s dump + 0.22 s blake2b) against a
    measured 2.92 s for the bare DELETE+INSERT on an empty database, and the
    rewrite additionally holds ``BEGIN IMMEDIATE`` while updating two indexes on a
    2.3 GB database.  The cost moved off the lock and the locked work is skipped.

    The digest is over the edge order too, so it can only ever answer "identical",
    never "equivalent": the PageRank walk depends on that order.
    """
    if "weighted_edges" not in index_data:
        return None
    edges = index_data.get("weighted_edges") or []
    blob = json.dumps(edges, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.blake2b(blob, digest_size=16).hexdigest()


def _edge_digest_supported(conn) -> bool:
    """Whether ``page_index_state`` carries the digest column yet.

    Probed per call rather than assumed: ``refresh_page_index_projection`` is also
    reached from the indexer's write path, and a database last initialised by an
    older build has not run the ``ALTER`` that adds the column.
    """
    try:
        return "edge_digest" in {
            str(row[1]) for row in conn.execute("PRAGMA table_info(page_index_state)")
        }
    except sqlite3.Error:
        return False


def _stored_edge_state(conn):
    """``(edge_count, edge_digest)`` as recorded, or ``None`` when unknown."""
    if not _edge_digest_supported(conn):
        return None
    try:
        row = conn.execute(
            "SELECT edge_count, edge_digest FROM page_index_state WHERE singleton = 1"
        ).fetchone()
    except sqlite3.Error:
        return None
    return (row[0], row[1]) if row is not None else None


def refresh_page_index_projection(index_data: dict, node_keys=None, *, _expected_stamp: tuple | None = None) -> dict:
    """Project ``index_data`` into SQLite and record the index.json stamp.

    ``node_keys`` restricts the upsert to those nodes, which is what the indexer's
    partial-update path needs.  Nodes that disappeared still have to be removed,
    so that branch compares the projection against the authoritative key set
    rather than trusting the partial list.  The edge rows for a partial update are written by
    :func:`refresh_page_index_projection` itself, from the published file.
    """
    conn = get_connection()
    nodes = index_data.get("nodes") or {}
    partial_keys = None if node_keys is None else [str(key) for key in node_keys]
    if partial_keys is not None:
        projected_keys = {str(row[0]) for row in conn.execute("SELECT node_key FROM page_index_nodes")}
        if projected_keys != {str(key) for key in nodes}:
            partial_keys = None  # page membership changed: refresh everything

    if partial_keys is None:
        rows = [_node_columns(str(key), node) for key, node in nodes.items()]
    else:
        rows = []
        for key in partial_keys:
            node = nodes.get(key)
            if node is None:
                continue
            rows.append(_node_columns(str(key), node))
    # Keep serialization outside the write transaction. Full refresh still
    # reconciles every authoritative column; only identical rows skip REPLACE.
    # Changed rows retain the existing REPLACE/rowid semantics and invalidate
    # the same readers as before, rather than adopting an in-place UPSERT.
    authoritative_keys = json.dumps(sorted(str(key) for key in nodes))
    # Retain the historical count of prepared/processed rows, not SQLite's
    # affected-row count, so callers need no result-schema change.
    written = len(rows)

    stamp = _expected_stamp if _expected_stamp is not None else index_file_stamp()
    edge_changed = True
    for_edge_digest: str | None = None
    if "weighted_edges" not in index_data:
        edge_changed = False
    else:
        edges = index_data.get("weighted_edges") or []
        stored = _stored_edge_state(conn)
        # Only pay for the digest when an identical row count makes "unchanged"
        # possible; a different count is proof of change on its own.
        if stored is not None and stored[1] and int(stored[0] or 0) == len(edges):
            for_edge_digest = _weighted_edges_digest(index_data)
            edge_changed = for_edge_digest != stored[1]

    edge_rows = None
    if edge_changed and "weighted_edges" in index_data:
        edge_rows = [
            (position, str(edge.get("source") or ""), str(edge.get("target") or ""),
             float(edge.get("weight", 1.0) or 0.0))
            for position, edge in enumerate(index_data.get("weighted_edges") or [])
        ]
        if for_edge_digest is None:
            for_edge_digest = _weighted_edges_digest(index_data)
    # Scope membership, ordered edges and their generation must become visible
    # together. Separate commits could cache a new domain with the old graph.
    with transaction():
        if rows:
            conn.executemany(_node_insert(), (row + row for row in rows))
        conn.execute(
            "DELETE FROM page_index_nodes "
            "WHERE node_key IS NULL OR node_key NOT IN (SELECT value FROM json_each(?))",
            (authoritative_keys,),
        )
        edges_changed = 0
        if edge_rows is not None:
            existing_edges = {
                int(r[0]): (str(r[1]), str(r[2]), float(r[3]))
                for r in conn.execute("SELECT sequence, source_key, target_key, weight FROM page_index_edges")
            }
            changed_rows = [
                row for row in edge_rows
                if existing_edges.get(row[0]) != (row[1], row[2], row[3])
            ]
            edges_changed = len(changed_rows)
            if changed_rows:
                for start_idx in range(0, len(changed_rows), 5000):
                    conn.executemany(
                        "INSERT OR REPLACE INTO page_index_edges "
                        "(sequence, source_key, target_key, weight) VALUES (?, ?, ?, ?)",
                        changed_rows[start_idx : start_idx + 5000],
                    )
            if existing_edges:
                new_len = len(edge_rows)
                stale_seqs = [seq for seq in existing_edges if seq < 0 or seq >= new_len]
                if stale_seqs:
                    edges_changed += len(stale_seqs)
                    conn.execute(
                        "DELETE FROM page_index_edges WHERE sequence < 0 OR sequence >= ?",
                        (new_len,),
                    )
        if stamp is not None:
            _write_projection_state(conn, stamp, index_data, for_edge_digest)
    _invalidate_adjacency()
    return {
        "nodes_written": written,
        "partial": partial_keys is not None,
        "edges_rewritten": edge_changed,
        "edges_changed": edges_changed,
    }


def _write_projection_state(conn, stamp, index_data, for_edge_digest):
    digest_supported = _edge_digest_supported(conn)
    columns = (
        "(singleton, index_mtime, index_size, node_count, edge_count, updated_at, edge_digest) "
        if digest_supported
        else "(singleton, index_mtime, index_size, node_count, edge_count, updated_at) "
    )
    placeholders = "VALUES (1, ?, ?, ?, ?, ?, ?)" if digest_supported else "VALUES (1, ?, ?, ?, ?, ?)"
    digest_update = "edge_digest = excluded.edge_digest, " if digest_supported else ""
    values = [
        stamp[0], stamp[1],
        conn.execute("SELECT COUNT(*) FROM page_index_nodes").fetchone()[0],
        conn.execute("SELECT COUNT(*) FROM page_index_edges").fetchone()[0],
        _utc_now(),
    ]
    if digest_supported:
        # Committed atomically with the rows it describes.
        values.append(for_edge_digest if for_edge_digest is not None else _weighted_edges_digest(index_data))
    conn.execute(
        "INSERT INTO page_index_state "
        + columns
        + placeholders
        + " ON CONFLICT(singleton) DO UPDATE SET "
        "index_mtime = excluded.index_mtime, index_size = excluded.index_size, "
        "node_count = excluded.node_count, edge_count = excluded.edge_count, "
        + digest_update
        + "updated_at = excluded.updated_at",
        tuple(values),
    )


def ensure_page_index_projection() -> bool:
    """Rebuild the node projection from ``index.json`` when it is behind.

    Returns False when there is no index at all, which callers report as the
    cold-start "lake is drying" state.

    **Writer-side only.**  This takes the write lock, so a reader that called it
    made every query queue behind whichever writer held the lock -- and a reader
    that lost that race returned no answer at all.  Readers use
    :func:`read_catalog` instead, which never writes and falls back to
    ``index.json`` itself when the projection is behind.  The repair below is the
    outbox consumer's job (:func:`heal_projection_if_stale`).
    """
    if projection_is_current():
        return True
    init_db()
    if projection_is_current():
        return True
    stamp = index_file_stamp()
    if stamp is None:
        return False
    path = get_index_path()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            index_data = json.load(handle)
    except Exception as exc:  # noqa: BLE001 - surfaced as a degraded read
        log.error("Failed to read index.json: %s", exc)
        raise
    refresh_page_index_projection(index_data, _expected_stamp=stamp)
    clear_projection_stale()
    log.info(
        "Rebuilt the page index projection from %s (%s nodes).",
        path.name, len(index_data.get("nodes") or {}),
    )
    return True


def heal_projection_if_stale() -> dict:
    """Single-writer repair entry point: bring the projection back in step.

    Called by the outbox consumer, never by a reader.  Kept separate from
    :func:`ensure_page_index_projection` so the intent is explicit at the call
    site and so the write-lock cost lands on the one process that already owns
    the index instead of on whoever happens to query next.

    Returns a small report rather than raising: a contended heal is a normal
    outcome that the next cycle retries.
    """
    from vector_lake.db_store import DatabaseLockTimeout

    marker = projection_stale()
    if projection_is_current():
        if marker is not None:
            clear_projection_stale()
        return {"healed": False, "reason": "current"}
    if index_file_stamp() is None:
        return {"healed": False, "reason": "no index.json"}
    try:
        rebuilt = ensure_page_index_projection()
    except DatabaseLockTimeout as exc:
        return {"healed": False, "reason": f"write lock unavailable: {exc}", "marker": bool(marker)}
    except Exception as exc:  # noqa: BLE001 - the writer reports and retries next cycle
        return {"healed": False, "reason": f"{type(exc).__name__}: {exc}", "marker": bool(marker)}
    return {"healed": bool(rebuilt), "reason": "rebuilt", "marker": bool(marker)}


def _load_index_json() -> dict | None:
    """Parse ``index.json``; ``None`` when it is missing or unreadable."""
    path = get_index_path()
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        log.error("Failed to read index.json: %s", exc)
        return None
    return data if isinstance(data, dict) else None


_NAME_INDEX_CACHE: OrderedDict[tuple, tuple[list[tuple[str, dict]], object | None, dict[tuple[str, str], list[int]]]] = OrderedDict()
_NAME_INDEX_LOCK = threading.RLock()
_NAME_INDEX_CACHE_LIMIT = 1
_EDITION_DECLARED_RE = re.compile(r'(.+?)[\s_-]+([1-9][0-9]*)')


def _word_char(char: str) -> bool:
    return (char.isalnum() or char == '_') and not ('\u4e00' <= char <= '\u9fff')


def _build_name_index_snapshot(entries: list[tuple[str, dict]]):
    from vector_lake.native_core import load_native_core

    core, _ = load_native_core()
    matcher = None
    edition_map: dict[tuple[str, str], list[int]] = {}
    native_entries: list[tuple[int, list[str]]] = []

    for ordinal, (key, node) in enumerate(entries):
        aliases = node.get('aliases') or []
        if isinstance(aliases, str):
            aliases = [aliases]
        names_for_matcher: list[str] = []
        is_edition_type = str(node.get('type') or '').lower() in ('concept', 'product', 'standard')
        for raw_name in (node.get('title'), strip_prefix(key), *aliases):
            lowered = str(raw_name or '').lower()
            if len(lowered) >= 2:
                names_for_matcher.append(lowered)
            if is_edition_type and lowered:
                declared = _EDITION_DECLARED_RE.fullmatch(lowered)
                if declared is not None:
                    ek = (declared[1], declared[2])
                    edition_map.setdefault(ek, []).append(ordinal)
        if names_for_matcher:
            native_entries.append((ordinal, names_for_matcher))

    if core is not None and hasattr(core, "NameMatcherIndex"):
        try:
            matcher = core.NameMatcherIndex(native_entries)
        except Exception as exc:  # pragma: no cover - defensive fallback
            log.debug("NameMatcherIndex build failed (%s); using Python literal scan", exc)
            matcher = None
    return entries, matcher, edition_map


def _sqlite_name_index_snapshot():
    conn = get_connection()
    with read_snapshot():
        try:
            state = conn.execute("SELECT * FROM page_index_state WHERE singleton=1").fetchone()
        except sqlite3.OperationalError:
            return None
        if state is None:
            return None
        node_rev = get_cache_revision(conn, "page_index_nodes")
        sv = int(conn.execute("PRAGMA schema_version").fetchone()[0])
        if node_rev is not None:
            key = ("projection", _scope_source_identity(), tuple(state), "rev", node_rev, sv)
        else:
            key = (
                "projection",
                _scope_source_identity(),
                tuple(state),
                int(conn.execute("PRAGMA data_version").fetchone()[0]),
                int(conn.total_changes),
                sv,
            )
        with _NAME_INDEX_LOCK:
            cached = _NAME_INDEX_CACHE.get(key)
            if cached is not None:
                _NAME_INDEX_CACHE.move_to_end(key)
                return cached
        entries: list[tuple[str, dict]] = []
        for row in conn.execute(
            "SELECT node_key, node_id, title, type, status, domain, topic_cluster, "
            "json_quote(json_extract(node_json, '$.aliases')) FROM page_index_nodes ORDER BY node_key"
        ):
            aliases = row[7]
            entries.append((
                str(row[0]),
                dict(
                    id=row[1],
                    title=row[2],
                    type=row[3],
                    status=row[4],
                    domain=row[5],
                    topic_cluster=row[6],
                    aliases=json.loads(aliases) if aliases else [],
                ),
            ))
    snapshot = _build_name_index_snapshot(entries)
    with _NAME_INDEX_LOCK:
        _NAME_INDEX_CACHE[key] = snapshot
        _NAME_INDEX_CACHE.move_to_end(key)
        while len(_NAME_INDEX_CACHE) > _NAME_INDEX_CACHE_LIMIT:
            _NAME_INDEX_CACHE.popitem(last=False)
    return snapshot


def _complete_name_mentions(query: str, key: str, node: dict) -> list[tuple[int, int]]:
    """Full declared names only; punctuation deletion must not turn fragments into identities."""
    aliases = node.get('aliases') or []
    if isinstance(aliases, str):
        aliases = [aliases]
    text = query.lower()
    text_len = len(text)
    spans = []
    for name in [node.get('title'), strip_prefix(key), *aliases]:
        name = str(name or '').lower()
        name_len = len(name)
        if name_len < 2:
            continue
        pos = 0
        while True:
            start = text.find(name, pos)
            if start == -1:
                break
            end = start + name_len
            if _word_char(name[0]) and start and _word_char(text[start - 1]):
                pos = start + 1
                continue
            if _word_char(name[-1]) and end < text_len and _word_char(text[end]):
                pos = start + 1
                continue
            pos = end
            spans.append((start, end))
    return spans


def _confident_name_mentions(text, key, node):
    text = text.lower()
    # A full CJK name embedded in a longer topical word is recall evidence, not a single anchor.
    for start, end in _complete_name_mentions(text, key, node):
        left = (start == 0 or not text[start - 1].isalnum()
                or text[:start].endswith(('关于', '介绍', '请问')))
        right = (end == len(text) or not text[end].isalnum()
                 or text[end:].startswith(('的', '是', '何时', '什么时候', '如何', '是否',
                                           '有哪些', '首次', '首发', '发布', '成立')))
        if start < end and text[start].isascii() and text[end - 1].isascii():
            return True
        if left and right:
            return True
    return False


CANDIDATE_DEPTH = 25


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        log.warning("Ignoring unparsable %s=%r", name, raw)
        return default
    if value < 1:
        log.warning("%s must be >= 1; using %d", name, default)
        return default
    return value


def _edition_publication_request(query):
    """Parse only a whole, explicitly numbered single-entity publication question."""
    match = re.fullmatch(
        r'\s*(?P<entity>(?P<stem>.+?)\s*第(?P<number>[^版\s]+)版)\s*(?:的\s*)?'
        r'(?:发布日期|发布时间|首次发布日期|何时发布|什么时候发布)[?？。.!！]?\s*', query,
    )
    if match is None:
        return None
    number = match['number']
    if not re.fullmatch(r'[1-9][0-9]*', number):
        digits = '零一二三四五六七八九'
        if not re.fullmatch(r'[一二三四五六七八九]|十[一二三四五六七八九]?|[二三四五六七八九]十[一二三四五六七八九]?', number):
            return None
        if '十' in number:
            tens, units = number.split('十')
            number = str((digits.index(tens) if tens else 1) * 10 + (digits.index(units) if units else 0))
        else:
            number = str(digits.index(number))
    return match['stem'].lower(), number, match.span('entity')


def _declared_edition_spans(request, key, node):
    """Use the supplied request span, backed by an existing complete numbered declaration."""
    if str(node.get('type') or '').lower() not in ('concept', 'product', 'standard'):
        return []
    aliases = node.get('aliases') or []
    if isinstance(aliases, str):
        aliases = [aliases]
    stem, number, span = request
    for name in [node.get('title'), strip_prefix(key), *aliases]:
        declared = re.fullmatch(r'(.+?)[\s_-]+([1-9][0-9]*)', str(name or '').lower())
        if declared is not None and declared[1] == stem and declared[2] == number:
            return [span]
    return []


def _fact_entity_context(query, domain=None, cluster=None):
    """Resolve only an unambiguous in-scope directory identity, never a search ranking."""
    edition_qualified = re.search(r'第[^版]*版', query) is not None
    edition = _edition_publication_request(query) if edition_qualified else None
    # Unknown versions and compound questions cannot authorize a generic stem anchor.
    if edition_qualified and edition is None:
        return None
    if edition is not None:
        start, end = edition[2]
        # RQA-REV-001: Unicode lower can expand characters; literal matches use
        # lower-query offsets, while the parser's public span stays in original text.
        edition = (edition[0], edition[1],
                   (len(query[:start].lower()), len(query[:end].lower())))
    catalog, _ = read_catalog()
    if catalog is None:
        return None
    matcher_fn = getattr(catalog, 'match_name_entries', None)
    if callable(matcher_fn):
        rows = matcher_fn(query, edition=edition)
        close_rows = lambda: None
    else:
        reader = getattr(catalog, 'iter_name_fields', None)
        if reader is None:
            return None
        rows = reader()
        close_rows = rows.close
    matches = {}
    limit = _env_positive_int('VECTOR_LAKE_CANDIDATE_DEPTH', CANDIDATE_DEPTH)
    candidates: list[tuple[str, list[tuple[int, int]]]] = []
    try:
        for key, node in rows:
            runtime.checkpoint()
            if domain and canonical_domain(node.get('domain')).lower() != canonical_domain(domain).lower():
                continue
            if cluster and str(node.get('topic_cluster') or '').lower() != cluster.lower():
                continue
            spans = _complete_name_mentions(query, key, node)
            if edition is not None:
                spans = [span for span in spans if span == edition[2]]
                spans += _declared_edition_spans(edition, key, node)
            if not spans:
                continue
            candidates.append((key, spans))
    finally:
        close_rows()
    if not candidates:
        return None
    full_map = catalog.nodes_by_key([key for key, _ in candidates])
    count = 0
    for key, spans in candidates:
        full = full_map.get(key)
        if full is None:
            continue
        count += 1
        if count > limit:
            return None
        identity = str(full.get('id') or key)
        if identity not in matches:
            matches[identity] = ((key, full), set())
        matches[identity][1].update(spans)
    # Only fully embedded mentions can be shadowed. Equal spans, partial overlap,
    # or a second independent occurrence must retain ambiguity (RQ05/RQ07/RQ08/RQ09).
    survivors = []
    for identity, (candidate, spans) in matches.items():
        if not all(any(other != identity and left <= start and end <= right
                       and (left < start or end < right)
                       for other, (_, outer_spans) in matches.items() for left, right in outer_spans)
                   for start, end in spans):
            survivors.append(candidate)
    if len(survivors) != 1:
        return None
    match = survivors[0]
    return match if edition is not None or _confident_name_mentions(query, *match) else None


def _memory_matches_entity(memory, entity):
    if entity is None or str(memory.get('memory_type', 'fact')).lower() != 'fact':
        return True
    key, node = entity
    source = str(memory.get('source_page') or '').replace('\\', '/').rsplit('/', 1)[-1]
    if source.lower().endswith('.md'):
        source = source[:-3]
    if source == key:
        return True
    subjects = memory.get('subject_entity_ids') or []
    if isinstance(subjects, list) and node.get('id') and node['id'] in subjects:
        return True
    return _confident_name_mentions(str(memory.get('text') or ''), key, node)


class _SqliteCatalog:
    """Node and edge accessors over the SQLite projection."""

    source = "projection"

    def nodes_by_key(self, keys) -> dict[str, dict]:
        return nodes_by_key(keys)

    def iter_name_fields(self):
        """Stream the current directory's identity metadata without retaining a second index."""
        cursor = get_connection().execute(
            "SELECT node_key, node_id, title, type, status, domain, topic_cluster, "
            "json_quote(json_extract(node_json, '$.aliases')) FROM page_index_nodes ORDER BY node_key"
        )
        try:
            for key, node_id, title, kind, status, domain, cluster, aliases in cursor:
                yield key, dict(id=node_id, title=title, type=kind, status=status, domain=domain,
                                topic_cluster=cluster, aliases=json.loads(aliases) if aliases else [])
        finally:
            cursor.close()

    def match_name_entries(self, query: str, edition=None):
        """Return candidate ``(key, node)`` entries in ``node_key`` order without scanning regexes."""
        conn = get_connection()
        if conn.in_transaction:
            rows = self.iter_name_fields()
            try:
                return list(rows)
            finally:
                rows.close()
        snapshot = _sqlite_name_index_snapshot()
        if snapshot is None:
            rows = self.iter_name_fields()
            try:
                return list(rows)
            finally:
                rows.close()
        entries, matcher, edition_map = snapshot
        if matcher is None:
            return entries
        try:
            ordinals = set(matcher.match_ordinals(query.lower()))
        except UnicodeEncodeError:
            return entries
        if edition is not None:
            ordinals.update(edition_map.get((edition[0], edition[1]), ()))
        if not ordinals:
            return []
        return [entries[idx] for idx in sorted(ordinals)]

    def filter_fields(self, keys) -> dict[str, dict]:
        return filter_fields(keys)

    def adjacency(self) -> dict[str, list[tuple[str, float]]]:
        return adjacency()

    def adjacency_readonly(self):
        return adjacency_readonly()

    def scoped_adjacency(self, domain="", cluster="") -> ScopedAdjacency:
        with _adjacency_lock:
            conn = get_connection()
            # A caller-owned transaction may contain uncommitted projection rows.
            # It must not populate the process cache, even if later rolled back.
            if conn.in_transaction:
                return _freeze_adjacency(self._build_scoped_adjacency(conn, domain, cluster))
            with read_snapshot():
                state = conn.execute("SELECT * FROM page_index_state WHERE singleton=1").fetchone()
                if state is None:
                    return _freeze_adjacency(self._build_scoped_adjacency(conn, domain, cluster))
                key = ("projection", _scope_source_identity(), tuple(state), _normalized_scope(domain, cluster))
                return _scoped_adjacency(key, lambda: self._build_scoped_adjacency(conn, domain, cluster))

    @staticmethod
    def _build_scoped_adjacency(conn, domain, cluster):
        conn.create_function('vl_page_scope_domain', 1, lambda value: canonical_domain(value).lower(), deterministic=True)
        conn.create_function('vl_page_scope_cluster', 1, lambda value: str(value or '').lower(), deterministic=True)
        table: dict[str, list[tuple[str, float]]] = {}
        for source, target, weight in conn.execute(
            "SELECT e.source_key, e.target_key, e.weight FROM page_index_edges e "
            "JOIN page_index_nodes s ON s.node_key=e.source_key "
            "JOIN page_index_nodes t ON t.node_key=e.target_key "
            "WHERE (? = '' OR (vl_page_scope_domain(s.domain) = ? AND vl_page_scope_domain(t.domain) = ?)) "
            "AND (? = '' OR (vl_page_scope_cluster(s.topic_cluster) = ? AND vl_page_scope_cluster(t.topic_cluster) = ?)) ORDER BY e.sequence",
            (domain, canonical_domain(domain).lower(), canonical_domain(domain).lower(), cluster, cluster.lower(), cluster.lower()),
        ):
            table.setdefault(source, []).append((target, float(weight)))
            table.setdefault(target, []).append((source, float(weight)))
        return table

    def node_summary_lines(self, limit: int = 50) -> list[str]:
        return node_summary_lines(limit)


class _FileCatalog:
    """Node and edge accessors built from ``index.json`` itself.

    The file is the sovereign artifact, so it can always answer a read: a reader
    that finds the projection behind does not have to take the write lock to
    rebuild it in order to return results that the file already contains -- and
    contains more up to date.

    Built per request and dropped with it.  The module docstring's objection to
    parsing the whole file stands (169 MB / ~1.9 s on the live corpus), but the
    alternative for a stale projection was no answer at all, and caching the
    object graph in a long-lived server is the cost this projection exists to
    avoid.  The edge walk is lazy: queries whose top hits produce no seeds never
    pay for it.
    """

    source = "index.json"

    def __init__(self, index_data: dict):
        nodes = index_data.get("nodes") or {}
        self._nodes = {str(key): node for key, node in nodes.items()}
        self._weighted_edges = index_data.get("weighted_edges")
        self._adjacency: dict[str, list[tuple[str, float]]] | None = None
        self._name_snapshot = None
        # The parsed catalog owns one file generation. A token (not id(self))
        # avoids recycled identities without retaining the whole catalog in the LRU.
        self._scope_identity = (_scope_source_identity(), object())
        self._scope_fields = {key: (canonical_domain(node.get("domain")).lower(),
                                    str(node.get("topic_cluster") or "").lower())
                              for key, node in self._nodes.items()}

    def nodes_by_key(self, keys) -> dict[str, dict]:
        ordered = [str(key) for key in keys]
        return {key: self._nodes[key] for key in ordered if key in self._nodes}

    def iter_name_fields(self):
        for key in sorted(self._nodes):
            node = self._nodes[key]
            yield key, {field: node.get(field) for field in
                        ('id', 'title', 'type', 'status', 'domain', 'topic_cluster', 'aliases')}

    def match_name_entries(self, query: str, edition=None):
        if self._name_snapshot is None:
            self._name_snapshot = _build_name_index_snapshot(list(self.iter_name_fields()))
        entries, matcher, edition_map = self._name_snapshot
        if matcher is None:
            return entries
        try:
            ordinals = set(matcher.match_ordinals(query.lower()))
        except UnicodeEncodeError:
            return entries
        if edition is not None:
            ordinals.update(edition_map.get((edition[0], edition[1]), ()))
        if not ordinals:
            return []
        return [entries[idx] for idx in sorted(ordinals)]

    def filter_fields(self, keys) -> dict[str, dict]:
        ordered = [str(key) for key in keys]
        return {
            key: {name: (self._nodes[key] or {}).get(name) for name in FILTER_FIELDS}
            for key in ordered
            if key in self._nodes
        }

    def adjacency(self) -> dict[str, list[tuple[str, float]]]:
        if self._adjacency is None:
            table: dict[str, list[tuple[str, float]]] = {}
            for edge in self._weighted_edges or []:
                source = str(edge.get("source") or "")
                target = str(edge.get("target") or "")
                weight = float(edge.get("weight", 1.0) or 0.0)
                table.setdefault(source, []).append((target, weight))
                table.setdefault(target, []).append((source, weight))
            self._adjacency = table
        return self._adjacency

    def scoped_adjacency(self, domain="", cluster="") -> ScopedAdjacency:
        scope = _normalized_scope(domain, cluster)
        with _adjacency_lock:
            return _scoped_adjacency((self.source, self._scope_identity, scope),
                                     lambda: self._build_scoped_adjacency(scope))

    def _build_scoped_adjacency(self, scope):
        has_domain, domain, has_cluster, cluster = scope
        visible = {key for key, (node_domain, node_cluster) in self._scope_fields.items()
                   if (not has_domain or node_domain == domain)
                   and (not has_cluster or node_cluster == cluster)}
        table = {}
        for edge in self._weighted_edges or []:
            source = str(edge.get("source") or "")
            target = str(edge.get("target") or "")
            weight = float(edge.get("weight", 1.0) or 0.0)
            # Preserve file-catalog key order and empty visible adjacency rows,
            # without retaining a second, full adjacency for a scoped request.
            if source in visible and target in visible:
                table.setdefault(source, []).append((target, weight))
                table.setdefault(target, []).append((source, weight))
        return table

    def node_summary_lines(self, limit: int = 50) -> list[str]:
        return [
            f"[{self._nodes[key].get('type') or '?'}] {self._nodes[key].get('title') or key}"
            for key in sorted(self._nodes)[: int(limit)]
        ]


class ProjectionNote(str):
    """Enriched note string carrying machine-readable projection status."""

    def __new__(cls, text: str, *, is_degraded: bool = True, source: str = "index.json", reason: str | None = None):
        instance = super().__new__(cls, text)
        instance.is_degraded = is_degraded
        instance.source = source
        instance.reason = reason
        return instance


def _fallback_note(served_from_cache_for: float | None = None) -> ProjectionNote:
    note = (
        "page index projection is behind index.json; node and edge reads fell back to "
        "index.json itself (results are current; the outbox consumer rebuilds the projection)"
    )
    if served_from_cache_for is not None:
        # Say which file the answer came from, not just that a fallback is in play: inside the
        # re-parse window this is the parse of an *earlier* stamp.
        note += (f"; served from the cached parse of an earlier stamp ({served_from_cache_for:.0f} s "
                 "old) to keep a busy index.json rewrite from re-parsing the whole file on every "
                 "query")
    marker = projection_stale()
    reason = None
    if marker is not None:
        reason = marker.get("reason")
        note += f"; last writer-reported refresh failure: {reason}"
    return ProjectionNote(note, is_degraded=True, source="index.json", reason=reason)


# One cached fallback catalog, keyed by the ``index.json`` stamp.
#
# A stale projection makes every read parse the whole file (169 MB / 1.9 s on the
# live corpus, plus a 1.6 M-edge adjacency when seeds exist).  The stamp is
# exactly the granularity at which that parse stops being valid, so caching on it
# is enough to make a stale window cheap for repeated queries.  Deliberately a
# single entry rather than an LRU: the module's objection to holding the parsed
# object graph in a long-lived process stands, so the cache is bounded to one and
# dropped the moment the projection can answer again.
#
# The stamp alone is not enough while a writer is active: every page commit rewrites
# ``index.json``, so every stamp move makes the *next* reader pay for the whole parse
# again -- measured 408 ms for the live 12.7 MB file.  ``VECTOR_LAKE_FALLBACK_REPARSE_SECONDS``
# bounds that: set above 0, a re-parse is rate limited and the previous parse keeps
# answering inside the window, with the note saying which stamp answered.  It defaults
# to 0 (re-parse on every stamp move) because that is the contract the suite pins:
# ``test_a_changed_index_json_invalidates_the_cached_catalog`` and
# ``test_stale_projection_is_served_from_index_json`` both state that an edited file wins
# on the next read.  Trading that away is an operator decision, not a side effect of a fix.
_CATALOG_CACHE: dict[str, object] = {"key": None, "catalog": None, "at": 0.0}
_CATALOG_LOCK = threading.Lock()


def _fallback_reparse_seconds() -> float:
    try:
        return max(0.0, float(os.environ.get("VECTOR_LAKE_FALLBACK_REPARSE_SECONDS", "0")))
    except ValueError:
        return 0.0


def _catalog_cache_key():
    path = get_index_path()
    try:
        stat = path.stat()
    except OSError:
        return None
    return (str(path), stat.st_mtime_ns, stat.st_size)


def reset_catalog_cache() -> None:
    """Drop the cached fallback catalog (tests, and explicit memory release)."""
    global _NODE_JSON_CACHE_BYTES
    with _CATALOG_LOCK:
        _CATALOG_CACHE["key"] = None
        _CATALOG_CACHE["catalog"] = None
        _CATALOG_CACHE["at"] = 0.0
    with _adjacency_lock:
        _scoped_adjacencies.clear()
    with _NAME_INDEX_LOCK:
        _NAME_INDEX_CACHE.clear()
    with _NODE_JSON_LOCK:
        _NODE_JSON_CACHE.clear()
        _NODE_JSON_CACHE_BYTES = 0
        _FILTER_FIELDS_CACHE.clear()


def read_catalog():
    """Read-only node/edge source for a query, plus a note when it is a fallback.

    Never writes and never takes the write lock.  ``(None, note)`` means there was
    nothing to read at all, which callers report as the cold-start state.

    The fallback catalog is cached on the index stamp, so a request that repeats
    during a stale window does not re-parse the file.
    """
    if projection_is_current():
        # The projection can answer again: release the fallback object graph.
        # Checked lock-free first so the steady state (the common case) does not
        # take the cache lock on every query.
        if _CATALOG_CACHE["catalog"] is not None:
            reset_catalog_cache()
        return _SqliteCatalog(), None

    key = _catalog_cache_key()
    if key is None:
        return None, "no index.json to read"
    with _CATALOG_LOCK:
        if _CATALOG_CACHE["key"] == key and _CATALOG_CACHE["catalog"] is not None:
            from vector_lake import retrieval_runtime as _runtime
            _runtime.counter('catalog_cache_hit')
            return _CATALOG_CACHE["catalog"], _fallback_note()
        cached = _CATALOG_CACHE["catalog"]
        age = time.monotonic() - float(_CATALOG_CACHE.get("at") or 0.0)
        cached_key = _CATALOG_CACHE["key"]
        same_root = isinstance(cached_key, tuple) and cached_key[0] == key[0]
        if cached is not None and same_root and age < _fallback_reparse_seconds():
            return cached, _fallback_note(served_from_cache_for=age)

        from vector_lake import retrieval_runtime as _runtime
        _runtime.counter('catalog_parse')
        index_data = _load_index_json()
        if index_data is None:
            return None, "no index.json to read"
        catalog = _FileCatalog(index_data)
        _CATALOG_CACHE["key"] = key
        _CATALOG_CACHE["catalog"] = catalog
        _CATALOG_CACHE["at"] = time.monotonic()
    return catalog, _fallback_note()


_NODE_JSON_CACHE: OrderedDict[tuple, tuple[dict, int]] = OrderedDict()
_FILTER_FIELDS_CACHE: OrderedDict[tuple, dict] = OrderedDict()
_NODE_JSON_STAMP: tuple | None = None
_FILTER_FIELDS_STAMP: tuple | None = None
_NODE_JSON_LOCK = threading.RLock()
_NODE_JSON_CACHE_LIMIT = 2048
_NODE_JSON_MAX_BYTES = 16 * 1024 * 1024
_NODE_JSON_CACHE_BYTES = 0


def _read_stamp(conn) -> tuple | None:
    if conn.in_transaction:
        try:
            if not bool(conn.execute("PRAGMA query_only").fetchone()[0]):
                return None
        except Exception:
            return None
    try:
        sv = int(conn.execute("PRAGMA schema_version").fetchone()[0])
        node_rev = get_cache_revision(conn, "page_index_nodes")
        if node_rev is not None:
            return (str(get_db_path()), "rev", node_rev, sv)
        dv = int(conn.execute("PRAGMA data_version").fetchone()[0])
        return (str(get_db_path()), dv, int(conn.total_changes), sv)
    except Exception:
        return None


def nodes_by_key(keys) -> dict[str, dict]:
    """Full node dicts for ``keys``, preserving the caller's key order."""
    global _NODE_JSON_STAMP, _NODE_JSON_CACHE_BYTES
    ordered = [str(key) for key in keys]
    if not ordered:
        return {}
    conn = get_connection()
    stamp = _read_stamp(conn)
    found: dict[str, dict] = {}
    missing: list[str] = []
    if stamp is not None:
        with _NODE_JSON_LOCK:
            if _NODE_JSON_STAMP != stamp:
                _NODE_JSON_CACHE.clear()
                _NODE_JSON_CACHE_BYTES = 0
                _NODE_JSON_STAMP = stamp
            for key in ordered:
                if key in found:
                    continue
                cache_key = (stamp, key)
                cached = _NODE_JSON_CACHE.get(cache_key)
                if cached is not None:
                    _NODE_JSON_CACHE.move_to_end(cache_key)
                    found[key] = dict(cached[0])
                elif key not in missing:
                    missing.append(key)
    else:
        missing = list(dict.fromkeys(ordered))
    if missing:
        fetched: dict[str, tuple[dict, int]] = {}
        for start in range(0, len(missing), 900):
            chunk = missing[start : start + 900]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT node_key, node_json FROM page_index_nodes WHERE node_key IN ({placeholders})",
                chunk,
            ):
                k = str(row["node_key"])
                raw_json = row["node_json"]
                parsed = json.loads(raw_json)
                fetched[k] = (parsed, len(raw_json))
                found[k] = dict(parsed)
        if stamp is not None and fetched:
            with _NODE_JSON_LOCK:
                if _NODE_JSON_STAMP != stamp:
                    _NODE_JSON_CACHE.clear()
                    _NODE_JSON_CACHE_BYTES = 0
                    _NODE_JSON_STAMP = stamp
                for k, entry in fetched.items():
                    parsed, byte_len = entry
                    if byte_len > _NODE_JSON_MAX_BYTES:
                        continue
                    cache_key = (stamp, k)
                    prev = _NODE_JSON_CACHE.get(cache_key)
                    if prev is not None:
                        _NODE_JSON_CACHE_BYTES -= prev[1]
                    _NODE_JSON_CACHE[cache_key] = entry
                    _NODE_JSON_CACHE_BYTES += byte_len
                    _NODE_JSON_CACHE.move_to_end(cache_key)
                while (
                    len(_NODE_JSON_CACHE) > _NODE_JSON_CACHE_LIMIT
                    or _NODE_JSON_CACHE_BYTES > _NODE_JSON_MAX_BYTES
                ):
                    _, evicted = _NODE_JSON_CACHE.popitem(last=False)
                    _NODE_JSON_CACHE_BYTES = max(0, _NODE_JSON_CACHE_BYTES - evicted[1])
    return {key: found[key] for key in ordered if key in found}


#: The node fields the caller-visible selectors read, and the only ones a filter needs.  Keeping
#: the list next to the query is what makes "filter without parsing the node" safe: a fourth field
#: added to ``_passes_filters`` without being added here would otherwise show up as a filter that
#: silently sees ``None``, so the parity test compares this projection against the full node dicts.
FILTER_FIELDS = ("domain", "topic_cluster", "status")


def filter_fields(keys) -> dict[str, dict]:
    """The selector inputs for ``keys``: three columns, no JSON parse.

    ``nodes_by_key`` deserialises the whole node payload, which measured as the largest single
    cost of a filtered query (p95 145 ms of a 299 ms p95, 2026-09-29) even though the selectors
    read only these columns.  Returning exactly those keys keeps the two paths equal by
    construction: ``_passes_filters`` sees the same values it would have read from the JSON.
    """
    global _FILTER_FIELDS_STAMP
    ordered = [str(key) for key in keys]
    if not ordered:
        return {}
    columns = ", ".join(FILTER_FIELDS)
    conn = get_connection()
    stamp = _read_stamp(conn)
    found: dict[str, dict] = {}
    missing: list[str] = []
    if stamp is not None:
        with _NODE_JSON_LOCK:
            if _FILTER_FIELDS_STAMP != stamp:
                _FILTER_FIELDS_CACHE.clear()
                _FILTER_FIELDS_STAMP = stamp
            for key in ordered:
                if key in found:
                    continue
                cache_key = (stamp, key)
                cached = _FILTER_FIELDS_CACHE.get(cache_key)
                if cached is not None:
                    _FILTER_FIELDS_CACHE.move_to_end(cache_key)
                    found[key] = dict(cached)
                elif key not in missing:
                    missing.append(key)
    else:
        missing = list(dict.fromkeys(ordered))
    if missing:
        fetched: dict[str, dict] = {}
        for start in range(0, len(missing), 900):
            chunk = missing[start : start + 900]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT node_key, {columns} FROM page_index_nodes WHERE node_key IN ({placeholders})",
                chunk,
            ):
                k = str(row["node_key"])
                val = {name: row[name] for name in FILTER_FIELDS}
                fetched[k] = val
                found[k] = dict(val)
        if stamp is not None and fetched:
            with _NODE_JSON_LOCK:
                if _FILTER_FIELDS_STAMP != stamp:
                    _FILTER_FIELDS_CACHE.clear()
                    _FILTER_FIELDS_STAMP = stamp
                for k, val in fetched.items():
                    cache_key = (stamp, k)
                    _FILTER_FIELDS_CACHE[cache_key] = val
                    _FILTER_FIELDS_CACHE.move_to_end(cache_key)
                while len(_FILTER_FIELDS_CACHE) > _NODE_JSON_CACHE_LIMIT:
                    _FILTER_FIELDS_CACHE.popitem(last=False)
    return {key: found[key] for key in ordered if key in found}


def node_summary_lines(limit: int = 50) -> list[str]:
    conn = get_connection()
    return [
        f"[{row['type'] or '?'}] {row['title'] or row['node_key']}"
        for row in conn.execute(
            "SELECT node_key, title, type FROM page_index_nodes ORDER BY node_key LIMIT ?",
            (int(limit),),
        )
    ]


# --- adjacency --------------------------------------------------------------

_adjacency_lock = threading.RLock()
_adjacency: dict = {"stamp": None, "frozen": None, "generation": 0}
_scoped_adjacencies: OrderedDict = OrderedDict()


def _scope_source_identity():
    path = get_db_path().resolve()
    try:
        stat = path.stat()
        database_identity = (str(path), stat.st_dev, stat.st_ino)
    except FileNotFoundError:
        database_identity = (str(path), None, None)
    return (str(get_index_path().resolve()), database_identity)


def _normalized_scope(domain, cluster):
    # An explicitly blank/whitespace domain is not the unfiltered scope.
    return (bool(domain), canonical_domain(domain).lower(), bool(cluster), str(cluster or "").lower())


def _freeze_adjacency(table) -> ScopedAdjacency:
    return MappingProxyType({key: tuple(neighbors) for key, neighbors in table.items()})


def _scoped_adjacency(key, build) -> ScopedAdjacency:
    """Called under the adjacency lock; cached snapshots never escape mutable."""
    if key in _scoped_adjacencies:
        _scoped_adjacencies.move_to_end(key)
        return _scoped_adjacencies[key][0]
    from vector_lake import retrieval_runtime as _runtime
    _runtime.counter('adjacency_build')
    table = _freeze_adjacency(build())
    references = sum(len(neighbors) for neighbors in table.values())
    if references <= SCOPED_ADJACENCY_REFERENCE_LIMIT:
        while _scoped_adjacencies and (
            len(_scoped_adjacencies) >= SCOPED_ADJACENCY_CACHE_LIMIT
            or references + sum(entry[1] for entry in _scoped_adjacencies.values()) > SCOPED_ADJACENCY_REFERENCE_LIMIT
        ):
            _scoped_adjacencies.popitem(last=False)
        _scoped_adjacencies[key] = (table, references)
    return table


def scoped_adjacency_is_cached(table) -> bool:
    """Whether a native prepared index may retain this bounded snapshot."""
    with _adjacency_lock:
        if _adjacency.get("frozen") is table:
            return True
        return any(entry[0] is table for entry in _scoped_adjacencies.values())


def _invalidate_adjacency() -> None:
    with _adjacency_lock:
        _adjacency["stamp"] = None
        _adjacency["frozen"] = None
        _adjacency["generation"] += 1
        _scoped_adjacencies.clear()
    with _NAME_INDEX_LOCK:
        _NAME_INDEX_CACHE.clear()


def _current_db_adjacency_sig():
    if not get_db_path().exists():
        return None
    try:
        conn = get_connection()
        state = conn.execute(
            "SELECT index_mtime, index_size, edge_count, updated_at FROM page_index_state WHERE singleton = 1"
        ).fetchone()
    except sqlite3.Error:
        return None
    if state is None:
        return (str(get_db_path()), None)
    return (str(get_db_path()), float(state[0] or 0.0), int(state[1] or 0), int(state[2] or 0), str(state[3] or ""))


def adjacency_generation() -> int:
    """Identity of the current adjacency object, for callers keying their own derived caches.

    Bumped on invalidation, cross-process state change, and whenever the table is rebuilt.
    """
    sig = _current_db_adjacency_sig()
    with _adjacency_lock:
        if sig is not None:
            prev = _adjacency.get("db_sig")
            if prev is not None and prev != sig:
                _adjacency["stamp"] = None
                _adjacency["frozen"] = None
                _adjacency["generation"] = int(_adjacency.get("generation", 0)) + 1
                _scoped_adjacencies.clear()
            _adjacency["db_sig"] = sig
        return int(_adjacency["generation"])


def _build_adjacency_table(conn) -> dict[str, list[tuple[str, float]]]:
    table: dict[str, list[tuple[str, float]]] = {}
    for source, target, weight in conn.execute(
        "SELECT source_key, target_key, weight FROM page_index_edges ORDER BY sequence"
    ):
        source = str(source)
        target = str(target)
        weight = float(weight if weight is not None else 1.0)
        table.setdefault(source, []).append((target, weight))
        table.setdefault(target, []).append((source, weight))
    return table


def adjacency() -> dict[str, list[tuple[str, float]]]:
    """Undirected weighted adjacency, identical to the ``weighted_edges`` build.

    ``ORDER BY sequence`` reproduces ``index.json``'s edge order (verified against
    the live corpus), so the two-step personalised PageRank walk -- which is
    order-sensitive for zero-mass candidates -- stays bit-identical.
    """
    conn = get_connection()
    if conn.in_transaction:
        return _build_adjacency_table(conn)
    with read_snapshot():
        stored = _stored_edge_state(conn)
        if stored is not None and stored[1]:
            stamp = ("edge_digest", str(stored[1]), int(stored[0] or 0), str(get_db_path()))
        else:
            edge_count = conn.execute("SELECT COUNT(*) FROM page_index_edges").fetchone()[0]
            stamp = (str(get_index_path()), index_file_stamp(), int(edge_count or 0), str(get_db_path()))
        with _adjacency_lock:
            if _adjacency["stamp"] == stamp and _adjacency.get("frozen") is not None:
                return {k: list(v) for k, v in _adjacency["frozen"].items()}
        from vector_lake import retrieval_runtime as _runtime
        _runtime.counter('adjacency_build')
        table = _build_adjacency_table(conn)
        frozen = _freeze_adjacency(table)
        with _adjacency_lock:
            _adjacency["stamp"] = stamp
            _adjacency["frozen"] = frozen
            _adjacency["generation"] = int(_adjacency.get("generation", 0)) + 1
            return {k: list(v) for k, v in table.items()}


def adjacency_readonly():
    """Immutable cached view of global adjacency so prepared PPR retains constant identity."""
    conn = get_connection()
    if conn.in_transaction:
        return _build_adjacency_table(conn)
    with read_snapshot():
        stored = _stored_edge_state(conn)
        if stored is not None and stored[1]:
            stamp = ("edge_digest", str(stored[1]), int(stored[0] or 0), str(get_db_path()))
        else:
            edge_count = conn.execute("SELECT COUNT(*) FROM page_index_edges").fetchone()[0]
            stamp = (str(get_index_path()), index_file_stamp(), int(edge_count or 0), str(get_db_path()))
        with _adjacency_lock:
            frozen = _adjacency.get("frozen")
            if _adjacency["stamp"] == stamp and frozen is not None:
                return frozen
        from vector_lake import retrieval_runtime as _runtime
        _runtime.counter('adjacency_build')
        table = _build_adjacency_table(conn)
        frozen = _freeze_adjacency(table)
        with _adjacency_lock:
            _adjacency["stamp"] = stamp
            _adjacency["frozen"] = frozen
            _adjacency["generation"] = int(_adjacency.get("generation", 0)) + 1
            return frozen


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()
