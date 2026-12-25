"""Dry-run-first SQLite storage auditor and compactor for KnowWeave V2 (D2)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from vector_lake import db_store, workbench_backend


def _prunable_outbox_stats(conn: sqlite3.Connection, cutoff_iso: str) -> tuple[int, int]:
    try:
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(LENGTH(payload_text)), 0) FROM mutation_outbox "
            "WHERE status IN ('completed', 'superseded') AND payload_text IS NOT NULL "
            "AND COALESCE(completed_at, created_at) < ?",
            (cutoff_iso,),
        ).fetchone()
        return int(row[0] or 0), int(row[1] or 0)
    except sqlite3.OperationalError:
        return 0, 0


def audit_storage(*, prune_outbox_days: int = 30) -> dict[str, Any]:
    """Read-only audit of SQLite bloat, freelist, duplicate vectors, and terminal rows."""
    db_path = db_store.get_db_path()
    if not db_path.exists():
        return {"exists": False, "db_bytes": 0}
    conn = db_store.get_connection()
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 0)
    page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
    freelist_pages = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=max(0, int(prune_outbox_days)))).isoformat()
    outbox_rows, outbox_bytes = _prunable_outbox_stats(conn, cutoff_iso)

    terminal_gov = 0
    try:
        terminal_gov = int(
            conn.execute(
                "SELECT COUNT(*) FROM governance_queue "
                "WHERE lower(COALESCE(json_extract(data_json, '$.status'), '')) IN ('resolved', 'superseded')"
            ).fetchone()[0]
            or 0
        )
    except sqlite3.OperationalError:
        pass

    lowercase_active = 0
    try:
        lowercase_active = int(
            conn.execute(
                "SELECT COUNT(*) FROM operational_memory WHERE status = 'active'"
            ).fetchone()[0]
            or 0
        )
    except sqlite3.OperationalError:
        pass

    dup_vec_bytes = 0
    try:
        vec_row = conn.execute(
            "SELECT COALESCE(SUM(LENGTH(embedding)), 0) FROM vec_emb_float"
        ).fetchone()
        dup_vec_bytes = int(vec_row[0] or 0)
    except sqlite3.OperationalError:
        pass

    return {
        "exists": True,
        "db_bytes": db_path.stat().st_size,
        "page_size": page_size,
        "page_count": page_count,
        "freelist_pages": freelist_pages,
        "freelist_bytes": freelist_pages * page_size,
        "prunable_outbox_rows": outbox_rows,
        "prunable_outbox_bytes": outbox_bytes,
        "terminal_governance_rows": terminal_gov,
        "lowercase_active_memory_rows": lowercase_active,
        "duplicate_vector_bytes_estimate": dup_vec_bytes,
    }


def compact_storage(
    *,
    dry_run: bool = True,
    prune_outbox_days: int = 30,
    archive_governance: bool = True,
    normalize_memory_status: bool = True,
    vacuum: bool = False,
) -> dict[str, Any]:
    """Safely compact KnowWeave SQLite storage (always creates a verified backup before apply)."""
    before = audit_storage(prune_outbox_days=prune_outbox_days)
    if dry_run:
        return {"dry_run": True, "before": before, "actions": {}}
    if not before.get("exists"):
        return {"dry_run": False, "before": before, "after": before, "actions": {}, "backup_path": None}

    # Fail closed if verified backup cannot be created.
    backup_path = db_store.backup_database()
    conn = db_store.get_connection()
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=max(0, int(prune_outbox_days)))).isoformat()
    actions: dict[str, Any] = {}

    if normalize_memory_status:
        with db_store.transaction():
            rows = conn.execute(
                "SELECT memory_id, data_json FROM operational_memory WHERE status = 'active'"
            ).fetchall()
            updates: list[tuple[str, str]] = []
            for mid, raw in rows:
                new_raw = raw
                if raw:
                    try:
                        payload = json.loads(raw)
                        if isinstance(payload, dict) and payload.get("status") == "active":
                            payload["status"] = "Active"
                            new_raw = json.dumps(payload, ensure_ascii=False)
                    except (TypeError, ValueError):
                        pass
                updates.append((new_raw, str(mid)))
            if updates:
                conn.executemany(
                    "UPDATE operational_memory SET status = 'Active', data_json = ? WHERE memory_id = ?",
                    updates,
                )
            actions["normalized_memory_status_rows"] = len(updates)

    with db_store.transaction():
        cur = conn.execute(
            "UPDATE mutation_outbox SET payload_text = NULL "
            "WHERE status IN ('completed', 'superseded') AND payload_text IS NOT NULL "
            "AND COALESCE(completed_at, created_at) < ?",
            (cutoff_iso,),
        )
        actions["pruned_outbox_payload_rows"] = int(cur.rowcount or 0)

    if archive_governance:
        arch = workbench_backend.archive_terminal_governance_items(dry_run=False, limit=50_000)
        actions["archived_governance_rows"] = int(arch.get("archived_count") or 0)

    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        pass

    if vacuum:
        conn.execute("VACUUM")
        actions["vacuumed"] = True
    else:
        actions["vacuumed"] = False

    after = audit_storage(prune_outbox_days=prune_outbox_days)
    reclaimed = max(0, int(before["db_bytes"]) - int(after["db_bytes"]))
    return {
        "dry_run": False,
        "backup_path": backup_path,
        "before": before,
        "after": after,
        "reclaimed_bytes": reclaimed,
        "actions": actions,
    }
