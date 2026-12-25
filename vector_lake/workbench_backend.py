"""Backend data and CAS-protected action layer for the KnowWeave MCP App Workbench."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from vector_lake import db_store, governance_service, governance_store, projection_registry
from vector_lake.native_core import EXPECTED_CORE_VERSION, native_core_status
from vector_lake.wiki_utils import (
    get_raw_dir,
    get_wiki_dir,
    is_excluded_raw_path,
    load_config,
)

MAX_BATCH_TRIAGE = 100
MAX_EXCERPT_CHARS = 4000
MAX_GRAPH_NODES = 240
NON_DESTRUCTIVE_BATCH_RESOLUTIONS = frozenset({"skip", "acknowledge"})
ALLOWED_WORKBENCH_RESOLUTIONS = frozenset({"skip", "acknowledge", "merge", "create"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_status(value: Any) -> str:
    if value is None:
        return "untyped"
    text = str(value).strip().lower()
    return text or "untyped"


def _cluster_key_for_item(item: dict[str, Any]) -> str:
    issue_type = str(item.get("type") or "unknown").strip().lower()
    source = str(item.get("source") or "").strip().lower()
    if issue_type == "community_naming":
        return "community_naming:auto"
    if issue_type == "evidence-gap":
        return "evidence-gap:cohort"
    if issue_type in {"merge", "duplicate"}:
        return f"{issue_type}:candidates"
    if issue_type == "contradiction":
        return "contradiction:conflicts"
    if source:
        return f"{issue_type}:{source[:40]}"
    return f"{issue_type}:general"


def governance_queue_summary(
    *,
    status: str = "pending",
    issue_type: str = "",
    limit: int = 60,
    offset: int = 0,
) -> dict[str, Any]:
    """Read-only indexed summary & clustering over ``governance_queue``."""
    clamped_limit = max(1, min(int(limit), 200))
    clamped_offset = max(0, int(offset))
    want_status = str(status or "").strip().lower()
    want_type = str(issue_type or "").strip().lower()

    if not db_store.get_db_path().exists():
        return {
            "counts_by_status": {},
            "counts_by_type": {},
            "clusters": [],
            "items": [],
            "total_matching": 0,
            "limit": clamped_limit,
            "offset": clamped_offset,
        }

    conn = db_store.get_connection()
    counts_by_status: dict[str, int] = {}
    counts_by_type: dict[str, int] = {}
    try:
        for row in conn.execute(
            "SELECT json_extract(data_json, '$.status') AS st, COUNT(*) "
            "FROM governance_queue GROUP BY st"
        ):
            st_key = _normalize_status(row[0])
            counts_by_status[st_key] = counts_by_status.get(st_key, 0) + int(row[1] or 0)

        type_where = ""
        type_params: list[Any] = []
        if want_status and want_status != "all":
            if want_status == "untyped":
                type_where = "WHERE json_extract(data_json, '$.status') IS NULL OR TRIM(CAST(json_extract(data_json, '$.status') AS TEXT)) = ''"
            else:
                type_where = "WHERE lower(json_extract(data_json, '$.status')) = ?"
                type_params.append(want_status)
        for row in conn.execute(
            f"SELECT json_extract(data_json, '$.type') AS ty, COUNT(*) "
            f"FROM governance_queue {type_where} GROUP BY ty",
            type_params,
        ):
            ty_key = str(row[0] or "unknown").strip().lower() or "unknown"
            counts_by_type[ty_key] = counts_by_type.get(ty_key, 0) + int(row[1] or 0)

        clauses: list[str] = []
        params: list[Any] = []
        if want_status and want_status != "all":
            if want_status == "untyped":
                clauses.append(
                    "(json_extract(data_json, '$.status') IS NULL OR TRIM(CAST(json_extract(data_json, '$.status') AS TEXT)) = '')"
                )
            else:
                clauses.append("lower(json_extract(data_json, '$.status')) = ?")
                params.append(want_status)
        if want_type and want_type != "all":
            clauses.append("lower(json_extract(data_json, '$.type')) = ?")
            params.append(want_type)

        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        total_matching = int(
            conn.execute(f"SELECT COUNT(*) FROM governance_queue {where_sql}", params).fetchone()[0] or 0
        )

        rows = conn.execute(
            f"SELECT item_id, data_json, updated_at FROM governance_queue {where_sql} "
            "ORDER BY updated_at DESC, item_id ASC LIMIT ? OFFSET ?",
            [*params, clamped_limit, clamped_offset],
        ).fetchall()
    except sqlite3.OperationalError:
        return {
            "counts_by_status": {},
            "counts_by_type": {},
            "clusters": [],
            "items": [],
            "total_matching": 0,
            "limit": clamped_limit,
            "offset": clamped_offset,
        }

    items: list[dict[str, Any]] = []
    cluster_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        try:
            payload = json.loads(row[1] or "{}")
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        item_id = str(row[0] or payload.get("item_id") or "")
        compact = {
            "item_id": item_id,
            "type": str(payload.get("type") or "unknown"),
            "status": _normalize_status(payload.get("status")),
            "title": str(payload.get("title") or item_id)[:200],
            "source": str(payload.get("source") or "")[:120],
            "description": str(payload.get("description") or "")[:320],
            "affected_pages": [str(p) for p in (payload.get("affected_pages") or [])[:8]],
            "updated_at": str(row[2] or payload.get("updated_at") or ""),
        }
        items.append(compact)
        ck = _cluster_key_for_item(compact)
        cluster_groups[ck].append(compact)

    clusters = [
        {
            "cluster_key": ck,
            "issue_type": group[0]["type"],
            "count": len(group),
            "sample_titles": [g["title"] for g in group[:3]],
            "item_ids": [g["item_id"] for g in group],
        }
        for ck, group in sorted(cluster_groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]
    return {
        "counts_by_status": dict(sorted(counts_by_status.items(), key=lambda kv: -kv[1])),
        "counts_by_type": dict(sorted(counts_by_type.items(), key=lambda kv: -kv[1])),
        "clusters": clusters,
        "items": items,
        "total_matching": total_matching,
        "limit": clamped_limit,
        "offset": clamped_offset,
    }


def _safe_read_excerpt(path: Path, root: Path, *, max_chars: int = MAX_EXCERPT_CHARS) -> tuple[str | None, str]:
    try:
        resolved_root = root.resolve()
        resolved = path.resolve()
        if not resolved.is_relative_to(resolved_root) or not resolved.is_file():
            return None, "missing"
        raw = resolved.read_bytes()
        text = raw[: max_chars * 4].decode("utf-8")
        return text[:max_chars], "ok"
    except UnicodeDecodeError:
        return None, "decode_error"
    except OSError:
        return None, "io_error"


def inspect_governance_item(item_id: str) -> dict[str, Any]:
    """Fetch one governance item with bounded wiki/raw excerpts and canonical versions."""
    target_id = str(item_id or "").strip()
    if not target_id:
        return {"ok": False, "code": "INVALID_ITEM_ID", "error": "item_id is required"}

    conn = db_store.get_connection()
    row = conn.execute(
        "SELECT item_id, data_json, updated_at FROM governance_queue WHERE item_id = ?",
        (target_id,),
    ).fetchone()
    if row is None:
        return {"ok": False, "code": "NOT_FOUND", "error": f"Governance item {target_id!r} not found"}

    try:
        payload = json.loads(row[1] or "{}")
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    affected = [str(p) for p in (payload.get("affected_pages") or [])[:8]]
    merge_cand = payload.get("merge_candidate") or {}
    if isinstance(merge_cand, dict):
        for side_key in ("left_name", "right_name"):
            val = merge_cand.get(side_key)
            if val and str(val) not in affected:
                affected.append(str(val))

    wiki_dir = get_wiki_dir()
    raw_dir = get_raw_dir()
    try:
        exclude_paths = load_config().get("exclude_paths", [])
    except RuntimeError:
        exclude_paths = []

    page_keys = [Path(p).stem for p in affected if p]
    versions = governance_store.canonical_page_versions(set(page_keys)) if page_keys else {}

    wiki_previews: list[dict[str, Any]] = []
    for name in affected[:4]:
        stem = Path(name).stem
        candidate_file = wiki_dir / (name if name.endswith(".md") else f"{name}.md")
        excerpt, read_status = _safe_read_excerpt(candidate_file, wiki_dir)
        wiki_previews.append(
            {
                "page": candidate_file.name,
                "page_key": stem,
                "canonical_version": versions.get(stem, ""),
                "file_uri": candidate_file.resolve().as_uri() if candidate_file.exists() else "",
                "read_status": read_status,
                "excerpt": excerpt or "",
            }
        )

    raw_preview = ""
    raw_uri = ""
    provenance_status = "unverified_source"
    source_path = str(payload.get("source_path") or payload.get("raw_path") or "").strip()
    if source_path:
        raw_candidate = Path(source_path)
        if not raw_candidate.is_absolute():
            raw_candidate = raw_dir / raw_candidate
        if is_excluded_raw_path(raw_candidate, exclude_paths):
            provenance_status = "excluded"
        else:
            text, status = _safe_read_excerpt(raw_candidate, raw_dir)
            if status == "ok" and text is not None:
                raw_preview = text
                raw_uri = raw_candidate.resolve().as_uri()
                provenance_status = "bound"

    return {
        "ok": True,
        "item": {
            **payload,
            "item_id": str(row[0]),
            "status": _normalize_status(payload.get("status")),
            "updated_at": str(row[2] or payload.get("updated_at") or ""),
        },
        "expected_versions": {k: v for k, v in versions.items()},
        "wiki_previews": wiki_previews,
        "raw_preview": raw_preview,
        "raw_uri": raw_uri,
        "provenance_status": provenance_status,
    }


def apply_workbench_action(
    *,
    item_ids: list[str],
    resolution: str,
    expected_versions: dict[str, str] | None = None,
    change_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply a governance action with strict batch and CAS version guards."""
    res = str(resolution or "").strip().lower()
    if res not in ALLOWED_WORKBENCH_RESOLUTIONS:
        return {
            "ok": False,
            "code": "INVALID_RESOLUTION",
            "error": f"Unsupported resolution {resolution!r}; expected {sorted(ALLOWED_WORKBENCH_RESOLUTIONS)}",
        }
    cleaned_ids = [str(i).strip() for i in (item_ids or []) if str(i).strip()]
    if not cleaned_ids:
        return {"ok": False, "code": "EMPTY_ITEMS", "error": "At least one item_id is required."}
    if len(cleaned_ids) > MAX_BATCH_TRIAGE:
        return {
            "ok": False,
            "code": "BATCH_LIMIT_EXCEEDED",
            "error": f"At most {MAX_BATCH_TRIAGE} items per call.",
        }
    if len(cleaned_ids) > 1 and res not in NON_DESTRUCTIVE_BATCH_RESOLUTIONS:
        return {
            "ok": False,
            "code": "BATCH_UNSAFE_RESOLUTION",
            "error": f"Batch resolution is allowed only for {sorted(NON_DESTRUCTIVE_BATCH_RESOLUTIONS)}.",
        }

    # Destructive / mutating single-item actions require explicit expected_versions CAS verification.
    if res in {"merge", "create"}:
        if not expected_versions or not isinstance(expected_versions, dict):
            return {
                "ok": False,
                "code": "VERSION_REQUIRED",
                "error": f"Resolution {res!r} requires explicit expected_versions for CAS verification.",
            }
        current = governance_store.canonical_page_versions(set(expected_versions.keys()))
        drifted = {
            key: {"expected": exp, "current": current.get(key, "")}
            for key, exp in expected_versions.items()
            if str(current.get(key, "")) != str(exp)
        }
        if drifted:
            return {
                "ok": False,
                "code": "VERSION_CONFLICT",
                "error": "Canonical page versions changed since item was inspected; reload before applying.",
                "drifted": drifted,
            }

    resolved: list[str] = []
    missing: list[str] = []
    errors: list[dict[str, str]] = []
    for item_id in cleaned_ids:
        try:
            out = governance_service.resolve_governance_item(
                item_id, res, change_manifest=change_manifest
            )
            if out is None:
                missing.append(item_id)
            else:
                resolved.append(item_id)
        except Exception as exc:
            errors.append({"item_id": item_id, "error": f"{type(exc).__name__}: {exc}"})

    return {
        "ok": len(errors) == 0 and len(missing) == 0,
        "resolution": res,
        "resolved": resolved,
        "missing": missing,
        "errors": errors,
    }


def archive_terminal_governance_items(*, dry_run: bool = True, limit: int = 5000) -> dict[str, Any]:
    """Archive terminal (resolved/superseded) rows to ``governance_queue_archive``."""
    cap = max(1, min(int(limit), 50_000))
    db_store.init_db()
    conn = db_store.get_connection()
    eligible_total = int(
        conn.execute(
            "SELECT COUNT(*) FROM governance_queue "
            "WHERE lower(COALESCE(json_extract(data_json, '$.status'), '')) IN ('resolved', 'superseded')"
        ).fetchone()[0]
        or 0
    )
    if dry_run:
        return {
            "dry_run": True,
            "eligible_count": eligible_total,
            "would_archive": min(eligible_total, cap),
            "archived_count": 0,
        }

    archived_at = _utc_now()
    with db_store.transaction():
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS governance_queue_archive (
                item_id TEXT PRIMARY KEY,
                data_json TEXT,
                updated_at TEXT,
                archived_at TEXT NOT NULL
            )
            """
        )
        rows = conn.execute(
            "SELECT item_id, data_json, updated_at FROM governance_queue "
            "WHERE lower(COALESCE(json_extract(data_json, '$.status'), '')) IN ('resolved', 'superseded') "
            "ORDER BY updated_at ASC, item_id ASC LIMIT ?",
            (cap,),
        ).fetchall()
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO governance_queue_archive (item_id, data_json, updated_at, archived_at) "
                "VALUES (?, ?, ?, ?)",
                [(r[0], r[1], r[2], archived_at) for r in rows],
            )
            conn.executemany(
                "DELETE FROM governance_queue WHERE item_id = ?",
                [(r[0],) for r in rows],
            )
    return {
        "dry_run": False,
        "eligible_count": eligible_total,
        "archived_count": len(rows),
        "remaining_eligible": max(0, eligible_total - len(rows)),
    }


def _graph_excerpt(*, domain: str = "", limit: int = 120) -> dict[str, Any]:
    cap = max(1, min(int(limit), MAX_GRAPH_NODES))
    if not db_store.get_db_path().exists():
        return {"nodes": [], "edges": [], "domains": []}
    conn = db_store.get_connection()
    try:
        domains = [
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT domain FROM page_index_nodes WHERE domain IS NOT NULL AND domain != '' ORDER BY domain LIMIT 40"
            )
        ]
        params: list[Any] = []
        where = ""
        if domain and domain.strip():
            where = "WHERE lower(domain) = ?"
            params.append(domain.strip().lower())
        node_rows = conn.execute(
            f"SELECT node_key, domain, topic_cluster, status, node_json FROM page_index_nodes {where} LIMIT ?",
            [*params, cap],
        ).fetchall()
        nodes: list[dict[str, Any]] = []
        keys: set[str] = set()
        for r in node_rows:
            nk = str(r[0])
            keys.add(nk)
            title = nk
            ntype = "concept"
            try:
                meta = json.loads(r[4] or "{}")
                title = str(meta.get("title") or nk)
                ntype = str(meta.get("type") or "concept").lower()
            except (TypeError, ValueError):
                pass
            nodes.append(
                {
                    "id": nk,
                    "title": title[:80],
                    "type": ntype,
                    "domain": str(r[1] or ""),
                    "cluster": str(r[2] or ""),
                    "status": str(r[3] or "active"),
                }
            )
        edges: list[dict[str, Any]] = []
        if keys:
            placeholders = ",".join("?" for _ in keys)
            key_list = list(keys)
            edge_rows = conn.execute(
                f"SELECT source_key, target_key, weight FROM page_index_edges "
                f"WHERE source_key IN ({placeholders}) AND target_key IN ({placeholders}) "
                f"ORDER BY weight DESC LIMIT 400",
                [*key_list, *key_list],
            ).fetchall()
            for er in edge_rows:
                edges.append(
                    {"source": str(er[0]), "target": str(er[1]), "weight": round(float(er[2] or 0.0), 3)}
                )
        return {"nodes": nodes, "edges": edges, "domains": domains}
    except sqlite3.OperationalError:
        return {"nodes": [], "edges": [], "domains": []}


def runtime_overview() -> dict[str, Any]:
    db_path = db_store.get_db_path()
    db_bytes = db_path.stat().st_size if db_path.exists() else 0
    table_counts: dict[str, int] = {}
    job_counts: dict[str, int] = {}
    if db_path.exists():
        conn = db_store.get_connection()
        for tbl in ("entities", "claims", "operational_memory", "governance_queue", "mutation_outbox", "jobs"):
            try:
                table_counts[tbl] = int(conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0] or 0)
            except sqlite3.OperationalError:
                pass
        try:
            for r in conn.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status"):
                job_counts[str(r[0] or "unknown")] = int(r[1] or 0)
        except sqlite3.OperationalError:
            pass
    return {
        "core": native_core_status(),
        "expected_core_version": EXPECTED_CORE_VERSION,
        "db_bytes": db_bytes,
        "table_counts": table_counts,
        "job_counts": job_counts,
    }


def workbench_snapshot(*, domain: str = "", limit: int = 60) -> dict[str, Any]:
    """Compact structured state delivered to the SEP-1865 KnowWeave Workbench UI."""
    try:
        projections = projection_registry.status()
    except Exception as exc:
        projections = {"error": {"state": "degraded", "repairable": False, "detail": str(exc), "authority": "runtime"}}
    return {
        "generated_at": _utc_now(),
        "runtime": runtime_overview(),
        "projections": projections,
        "governance": governance_queue_summary(status="pending", limit=min(int(limit), 100)),
        "graph": _graph_excerpt(domain=domain, limit=min(max(int(limit), 40), MAX_GRAPH_NODES)),
    }


def collect_cli_status() -> dict[str, Any]:
    """Unified read-only status summary for ``cli.py status [--json]``."""
    return {
        "runtime": runtime_overview(),
        "projections": projection_registry.status() if db_store.get_db_path().exists() else {},
        "governance": governance_queue_summary(status="pending", limit=5),
    }
