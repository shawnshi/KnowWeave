"""Bi-temporal operational memory time-travel & auto-supersession.

Tracks both:
- **Valid time** (``valid_from`` <= ``as_of`` < ``valid_to``): when a fact/decision/preference
  held true in the world.
- **Transaction time** (``recorded_at`` / ``created_at`` <= ``as_of``): when the system knew it.

Preserves birth timestamps (``created_at`` / ``recorded_at``) during supersession so
updating ``updated_at`` and ``valid_to`` at ``t2`` never hides a row that was active at ``t1``.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from vector_lake import ontology_registry
from vector_lake.db_store import (
    backup_database,
    get_connection,
    get_db_path,
    init_db,
    transaction,
)

_MUTABLE_MEMORY_TYPES = frozenset({"preference", "decision", "task_state"})
_EXCLUDED_NON_TEMPORAL_STATES = frozenset({"archived", "deleted"})
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TOKEN_RE = re.compile(r"[0-9a-zA-Z\u4e00-\u9fff]+")


def parse_iso_dt(value: str | datetime | None, *, end_of_day: bool = False) -> datetime | None:
    """Parse an ISO-8601 date or timestamp into a UTC-aware ``datetime``."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if _DATE_ONLY_RE.match(text):
        suffix = "T23:59:59.999999+00:00" if end_of_day else "T00:00:00+00:00"
        text = text + suffix
    elif text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _safe_json_loads(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def is_active_at(item: dict[str, Any], as_of: datetime) -> bool:
    """Return True if ``item`` was known and valid at the UTC timestamp ``as_of``."""
    target = as_of if as_of.tzinfo is not None else as_of.replace(tzinfo=timezone.utc)

    # Transaction time: never show a record that did not exist yet at as_of.
    recorded_raw = item.get("recorded_at") or item.get("created_at")
    recorded_dt = parse_iso_dt(recorded_raw)
    if recorded_dt is not None and recorded_dt > target:
        return False

    # Valid time bounds: [valid_from, valid_to).
    valid_from = parse_iso_dt(item.get("valid_from"))
    if valid_from is not None and valid_from > target:
        return False

    valid_to = parse_iso_dt(item.get("valid_to"))
    if valid_to is not None and valid_to <= target:
        return False

    state = str(item.get("validity_state") or item.get("status") or "active").strip().lower()
    if state in _EXCLUDED_NON_TEMPORAL_STATES and valid_to is None:
        return False
    # A superseded row with no valid_to timestamp cannot be proven active at as_of.
    if state == "superseded" and valid_to is None:
        return False

    return True


def record_supersession(
    conn,
    *,
    new_memory_id: str,
    memory_key: str,
    memory_type: str,
    effective_at: str | None = None,
    force: bool = False,
) -> list[str]:
    """Supersede prior active operational memory rows sharing ``(memory_type, memory_key)``.

    Stamps ``valid_to = effective_at`` and ``validity_state = 'superseded'`` on prior
    active rows while preserving their birth timestamp (``created_at`` / ``recorded_at``),
    updates ``supersedes_claim_ids`` on ``new_memory_id`` so the SQLite trigger maintains
    ``om_relation_links``, and ensures explicit ``om_relation_links`` rows exist.
    """
    mtype = str(memory_type or "").strip().lower()
    mkey = str(memory_key or "").strip()
    new_id = str(new_memory_id or "").strip()
    if not mkey or not new_id:
        return []
    if not force and mtype not in _MUTABLE_MEMORY_TYPES:
        return []

    eff_dt = parse_iso_dt(effective_at) or datetime.now(timezone.utc)
    eff_iso = eff_dt.isoformat()
    now_iso = datetime.now(timezone.utc).isoformat()

    rows = conn.execute(
        "SELECT memory_id, status, data_json, updated_at FROM operational_memory "
        "WHERE memory_type = ? AND f_memory_key = ? AND memory_id != ?",
        (mtype, mkey, new_id),
    ).fetchall()

    superseded_ids: list[str] = []
    target_refs: list[str] = []
    for row in rows:
        data = _safe_json_loads(row["data_json"])
        state = str(data.get("validity_state") or row["status"] or "active").strip().lower()
        if state in ("superseded", "archived", "expired", "deleted"):
            continue
        # Preserve original birth timestamp before bumping updated_at.
        if not data.get("created_at"):
            data["created_at"] = data.get("recorded_at") or data.get("valid_from") or row["updated_at"] or eff_iso
        if not data.get("recorded_at"):
            data["recorded_at"] = data["created_at"]
        data["valid_to"] = eff_iso
        data["validity_state"] = "superseded"
        data["superseded_by"] = new_id
        data["status"] = "superseded"

        conn.execute(
            "UPDATE operational_memory SET status = 'superseded', data_json = ?, updated_at = ? "
            "WHERE memory_id = ?",
            (json.dumps(data, ensure_ascii=False), now_iso, row["memory_id"]),
        )
        superseded_ids.append(row["memory_id"])
        target_refs.append(str(data.get("source_claim_id") or row["memory_id"]))

    if not target_refs:
        return []

    new_row = conn.execute(
        "SELECT data_json, updated_at FROM operational_memory WHERE memory_id = ?",
        (new_id,),
    ).fetchone()
    if new_row is not None:
        new_data = _safe_json_loads(new_row["data_json"])
        new_data.setdefault("created_at", eff_iso)
        new_data.setdefault("recorded_at", new_data["created_at"])
        new_data.setdefault("valid_from", eff_iso)
        existing_sup = [str(x) for x in (new_data.get("supersedes_claim_ids") or []) if x]
        for ref in target_refs:
            if ref not in existing_sup:
                existing_sup.append(ref)
        new_data["supersedes_claim_ids"] = existing_sup
        conn.execute(
            "UPDATE operational_memory SET data_json = ?, updated_at = ? WHERE memory_id = ?",
            (json.dumps(new_data, ensure_ascii=False), now_iso, new_id),
        )

    for ref in target_refs:
        conn.execute(
            "INSERT OR IGNORE INTO om_relation_links (memory_id, relation, target_claim_id) "
            "VALUES (?, 'supersedes_claim_ids', ?)",
            (new_id, ref),
        )

    return superseded_ids


def _item_terms(item: dict[str, Any]) -> str:
    parts = [
        str(item.get("memory_key") or ""),
        str(item.get("summary") or ""),
        str(item.get("content") or ""),
        str(item.get("text") or ""),
        str(item.get("claim_text") or ""),
        str(item.get("title") or ""),
    ]
    return " ".join(parts).lower()


def _matches_scope(item: dict[str, Any], *, domain: str | None, cluster: str | None) -> bool:
    if domain:
        want = ontology_registry.canonical_domain(domain)
        got_raw = str(item.get("domain") or "").strip()
        if got_raw:
            if ontology_registry.canonical_domain(got_raw) != want:
                return False
        else:
            cats = item.get("categories") or []
            if isinstance(cats, list) and cats:
                if want not in {ontology_registry.canonical_domain(str(c)) for c in cats}:
                    return False
            else:
                return False
    if cluster:
        want_c = str(cluster).strip()
        got_c = str(item.get("topic_cluster") or item.get("cluster") or "").strip()
        if got_c != want_c:
            return False
    return True


def _open_readonly_connection() -> sqlite3.Connection | None:
    """Open the SQLite database strictly read-only (``?mode=ro``) with zero DDL/WAL side effects."""
    db_path = get_db_path()
    if not db_path.exists():
        return None
    uri = "file:" + str(db_path).replace("\\", "/") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _resolve_valid_to(old_data: dict[str, Any], rep_data: dict[str, Any], rep_updated_at: str | None) -> str | None:
    """Derive a deterministic ``valid_to`` timestamp for a superseded memory row."""
    for field in ("valid_from", "temporal_anchor"):
        raw = rep_data.get(field)
        if raw and parse_iso_dt(raw) is not None:
            return str(raw).strip()

    rep_created = rep_data.get("created_at")
    old_created_dt = parse_iso_dt(old_data.get("created_at"))
    rep_created_dt = parse_iso_dt(rep_created)
    if rep_created_dt is not None and (old_created_dt is None or rep_created_dt > old_created_dt):
        return str(rep_created).strip()

    if rep_updated_at and parse_iso_dt(rep_updated_at) is not None:
        return str(rep_updated_at).strip()
    if rep_created and parse_iso_dt(rep_created) is not None:
        return str(rep_created).strip()
    return None


def backfill_bitemporal_supersessions(
    conn=None,
    *,
    dry_run: bool = True,
    create_backup: bool = True,
) -> dict[str, Any]:
    """Backfill ``valid_to`` and ``supersedes_claim_ids`` for historical superseded memories.

    - Dry-run (default) opens SQLite via ``?mode=ro`` with zero DDL or WAL writes.
    - When ``dry_run=False`` and ``create_backup=True``, creates and verifies a
      backup via :func:`vector_lake.db_store.backup_database` before any mutation.
    - Leaves ``memory_key``, ``text``, ``source_page``, and ``updated_at`` untouched
      so ``trg_om_rel_links_update`` populates ``om_relation_links`` without firing
      ``trg_om_gram_dirty_update``.
    - Orphaned superseded rows (missing replacement) are reported and left untouched.
    """
    own_conn = conn is None
    close_ro = False
    backup_path: str | None = None

    if own_conn:
        if dry_run:
            conn = _open_readonly_connection()
            if conn is None:
                return {
                    "dry_run": True,
                    "backup_path": None,
                    "total_superseded": 0,
                    "matched_with_replacement": 0,
                    "orphaned_without_replacement": 0,
                    "already_populated": 0,
                    "would_update_superseded_rows": 0,
                    "would_update_replacement_rows": 0,
                    "would_create_relation_links": 0,
                    "updated_superseded_rows": 0,
                    "updated_replacement_rows": 0,
                    "created_relation_links": 0,
                    "om_relation_links_total": 0,
                    "gram_dirty_docs": 0,
                }
            close_ro = True
        else:
            init_db()
            if create_backup:
                backup_path = backup_database()
            conn = get_connection()

    try:
        if not _table_exists(conn, "operational_memory"):
            return {
                "dry_run": bool(dry_run),
                "backup_path": backup_path,
                "total_superseded": 0,
                "matched_with_replacement": 0,
                "orphaned_without_replacement": 0,
                "already_populated": 0,
                "would_update_superseded_rows": 0,
                "would_update_replacement_rows": 0,
                "would_create_relation_links": 0,
                "updated_superseded_rows": 0,
                "updated_replacement_rows": 0,
                "created_relation_links": 0,
                "om_relation_links_total": 0,
                "gram_dirty_docs": 0,
            }

        sup_rows = conn.execute(
            "SELECT "
            "  m.memory_id AS old_id, m.data_json AS old_json, m.updated_at AS old_updated_at, "
            "  r.memory_id AS rep_id, r.data_json AS rep_json, r.updated_at AS rep_updated_at "
            "FROM operational_memory m "
            "LEFT JOIN operational_memory r ON r.memory_id = json_extract(m.data_json, '$.superseded_by') "
            "WHERE lower(COALESCE(json_extract(m.data_json, '$.validity_state'), '')) = 'superseded' "
            "ORDER BY m.memory_id ASC"
        ).fetchall()

        matched = 0
        orphaned = 0
        already_populated = 0
        old_updates: list[tuple[str, str]] = []
        rep_data_map: dict[str, dict[str, Any]] = {}
        rep_new_refs: dict[str, list[str]] = defaultdict(list)

        for row in sup_rows:
            rep_id = row["rep_id"]
            if not rep_id:
                orphaned += 1
                continue
            matched += 1
            old_id = str(row["old_id"])
            old_data = _safe_json_loads(row["old_json"])
            rep_data = rep_data_map.get(rep_id)
            if rep_data is None:
                rep_data = _safe_json_loads(row["rep_json"])
                rep_data_map[rep_id] = rep_data

            old_changed = False
            if not old_data.get("valid_to"):
                resolved_to = _resolve_valid_to(old_data, rep_data, row["rep_updated_at"])
                if resolved_to:
                    if not old_data.get("created_at"):
                        old_data["created_at"] = (
                            old_data.get("recorded_at")
                            or old_data.get("valid_from")
                            or row["old_updated_at"]
                            or resolved_to
                        )
                    old_data.setdefault("recorded_at", old_data["created_at"])
                    old_data["valid_to"] = resolved_to
                    old_changed = True
            if old_changed:
                old_updates.append((json.dumps(old_data, ensure_ascii=False), old_id))

            target_ref = str(old_data.get("source_claim_id") or old_id).strip()
            existing_refs = {str(x) for x in (rep_data.get("supersedes_claim_ids") or []) if x}
            pending_refs = rep_new_refs[rep_id]
            rep_needs_ref = bool(target_ref and target_ref not in existing_refs and target_ref not in pending_refs)
            if rep_needs_ref:
                pending_refs.append(target_ref)

            if not old_changed and not rep_needs_ref:
                already_populated += 1

        rep_updates: list[tuple[str, str]] = []
        would_create_links = 0
        for rep_id, new_refs in rep_new_refs.items():
            if not new_refs:
                continue
            rep_data = rep_data_map[rep_id]
            merged = [str(x) for x in (rep_data.get("supersedes_claim_ids") or []) if x]
            merged.extend(new_refs)
            rep_data["supersedes_claim_ids"] = merged
            would_create_links += len(new_refs)
            rep_updates.append((json.dumps(rep_data, ensure_ascii=False), rep_id))

        updated_old = 0
        updated_rep = 0
        if not dry_run and (old_updates or rep_updates):
            def _apply() -> None:
                if old_updates:
                    conn.executemany(
                        "UPDATE operational_memory SET data_json = ? WHERE memory_id = ?",
                        old_updates,
                    )
                if rep_updates:
                    conn.executemany(
                        "UPDATE operational_memory SET data_json = ? WHERE memory_id = ?",
                        rep_updates,
                    )

            if own_conn:
                with transaction():
                    _apply()
            else:
                _apply()
            updated_old = len(old_updates)
            updated_rep = len(rep_updates)

        om_rel_total = (
            int(conn.execute("SELECT COUNT(*) FROM om_relation_links").fetchone()[0] or 0)
            if _table_exists(conn, "om_relation_links")
            else 0
        )
        gram_dirty = (
            int(conn.execute("SELECT COUNT(*) FROM operational_memory_gram_dirty").fetchone()[0] or 0)
            if _table_exists(conn, "operational_memory_gram_dirty")
            else 0
        )

        return {
            "dry_run": bool(dry_run),
            "backup_path": backup_path,
            "total_superseded": len(sup_rows),
            "matched_with_replacement": matched,
            "orphaned_without_replacement": orphaned,
            "already_populated": already_populated,
            "would_update_superseded_rows": len(old_updates),
            "would_update_replacement_rows": len(rep_updates),
            "would_create_relation_links": would_create_links,
            "updated_superseded_rows": updated_old,
            "updated_replacement_rows": updated_rep,
            "created_relation_links": 0 if dry_run else would_create_links,
            "om_relation_links_total": om_rel_total,
            "gram_dirty_docs": gram_dirty,
        }
    finally:
        if close_ro:
            conn.close()


def query_memory_as_of(
    query: str,
    *,
    as_of: str | datetime,
    domain: str | None = None,
    cluster: str | None = None,
    memory_types: list[str] | None = None,
    top_k: int = 10,
) -> list[dict[str, Any]]:
    """Return operational memory records that were active at ``as_of``."""
    as_of_dt = parse_iso_dt(as_of, end_of_day=True)
    if as_of_dt is None:
        raise ValueError(f"Invalid as_of timestamp: {as_of!r}")
    if top_k <= 0:
        raise ValueError("top_k must be positive")

    conn = _open_readonly_connection()
    if conn is None:
        return []

    try:
        if not _table_exists(conn, "operational_memory"):
            return []

        params: list[Any] = []
        where = ""
        if memory_types:
            allowed = [str(t).strip().lower() for t in memory_types if str(t).strip()]
            if allowed:
                ph = ",".join("?" for _ in allowed)
                where = f"WHERE m.memory_type IN ({ph})"
                params.extend(allowed)

        has_join = _table_exists(conn, "operational_memory_index") and _table_exists(conn, "page_index_nodes")
        if has_join:
            rows = conn.execute(
                "SELECT m.memory_id, m.memory_type, m.score, m.status, m.data_json, m.updated_at, "
                "COALESCE(NULLIF(i.memory_domain, ''), NULLIF(p1.domain, ''), NULLIF(p2.domain, ''), '') AS joined_domain, "
                "COALESCE(NULLIF(i.memory_cluster, ''), NULLIF(p1.topic_cluster, ''), NULLIF(p2.topic_cluster, ''), '') AS joined_cluster "
                "FROM operational_memory m "
                "LEFT JOIN operational_memory_index i ON i.memory_id = m.memory_id "
                "LEFT JOIN page_index_nodes p1 ON p1.node_key = i.page_key "
                "LEFT JOIN page_index_nodes p2 ON p2.node_key = REPLACE(i.page_key, '.md', '') "
                f"{where}",
                params,
            ).fetchall()
        else:
            plain_where = where.replace("m.memory_type", "memory_type")
            rows = conn.execute(
                "SELECT memory_id, memory_type, score, status, data_json, updated_at, "
                "'' AS joined_domain, '' AS joined_cluster "
                f"FROM operational_memory {plain_where}",
                params,
            ).fetchall()

        q_text = str(query or "").strip().lower()
        q_tokens = [tok for tok in _TOKEN_RE.findall(q_text) if tok]

        results: list[tuple[float, dict[str, Any]]] = []
        for row in rows:
            item = _safe_json_loads(row["data_json"])
            item.setdefault("memory_id", row["memory_id"])
            item.setdefault("memory_type", row["memory_type"])
            item.setdefault("status", row["status"])
            item.setdefault("updated_at", row["updated_at"])
            if not str(item.get("domain") or "").strip() and row["joined_domain"]:
                item["domain"] = row["joined_domain"]
            if not str(item.get("topic_cluster") or item.get("cluster") or "").strip() and row["joined_cluster"]:
                item["topic_cluster"] = row["joined_cluster"]
            if not _matches_scope(item, domain=domain, cluster=cluster):
                continue
            if not is_active_at(item, as_of_dt):
                continue

            haystack = _item_terms(item)
            if q_tokens:
                hits = sum(1 for tok in q_tokens if tok in haystack)
                if hits == 0 and q_text not in haystack:
                    continue
                overlap = hits / len(q_tokens)
                phrase_bonus = 0.25 if q_text in haystack else 0.0
            else:
                overlap = 1.0
                phrase_bonus = 0.0

            base_score = float(row["score"] or item.get("memory_score") or item.get("authority_score") or 0.5)
            rank_score = overlap + phrase_bonus + min(max(base_score, 0.0), 1.0) * 0.2
            item["as_of"] = as_of_dt.isoformat()
            item["as_of_state"] = "active_at_snapshot"
            item["as_of_rank_score"] = round(rank_score, 6)
            results.append((rank_score, item))

        results.sort(key=lambda pair: (-pair[0], str(pair[1].get("memory_id") or "")))
        return [item for _, item in results[:top_k]]
    finally:
        conn.close()
