"""Lossless ledger compaction for published change sets and terminal ingest jobs."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import sqlite3

COMPACTABLE_CHANGE_SET_FIELDS = (
    "proposed_entities",
    "proposed_claims",
    "proposed_evidence",
    "proposed_source_updates",
    "proposed_edges",
)

TERMINAL_JOB_STATUSES = ("completed", "finalized", "superseded", "cancelled")

HEAVY_JOB_PAYLOAD_KEYS = (
    "instructions",
    "integration_candidates",
    "prompt",
    "raw_content",
    "source_content",
    "candidate_context",
    "existing_pages",
)


def compact_change_set_payload(change_set: dict) -> tuple[dict, bool]:
    """Return a compacted manifest copy for published change sets without mutating input.

    Preserves ``status``, ``idempotency_key``, ``change_set_id``, ``origin``, timestamps,
    ``summary``, ``affected_ids``, ``affected_pages``, and ``write_contract`` while replacing
    already-materialized canonical arrays with a compact SHA-256 + record_counts manifest.
    """
    if not isinstance(change_set, dict):
        return change_set, False
    if str(change_set.get("status") or "").lower() != "published":
        return change_set, False

    present_heavy = [k for k in COMPACTABLE_CHANGE_SET_FIELDS if k in change_set]
    if not present_heavy:
        return change_set, False

    stripped = {k: change_set[k] for k in present_heavy}
    stripped_blob = json.dumps(
        stripped, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    digest = hashlib.sha256(stripped_blob).hexdigest()
    record_counts = {
        k: len(val) if isinstance(val, (list, dict)) else 1
        for k, val in stripped.items()
    }

    compacted = {
        k: v for k, v in change_set.items() if k not in COMPACTABLE_CHANGE_SET_FIELDS
    }
    compacted["manifest_version"] = 2
    compacted["payload"] = {
        "available": False,
        "codec": "compacted-published-sha256-v1",
        "raw_bytes": len(stripped_blob),
        "record_counts": record_counts,
        "sha256": digest,
        "stored_bytes": 0,
    }
    return compacted, True


def compact_terminal_job_payload(payload: dict) -> tuple[dict, bool]:
    """Strip bulky prompt/instruction blobs from a terminal job payload without mutating input.

    Preserves ``filepath``, ``canonical_name``, ``hash``, ``source_hash``, ``source_read_path``,
    ``source_projection_hash``, ``ingest_contract_version``, ``controlled_recompile``, and all
    other small audit/provenance fields required by ``author_facet`` and ``controlled_recompile``.
    """
    if not isinstance(payload, dict):
        return payload, False

    present_heavy = [k for k in HEAVY_JOB_PAYLOAD_KEYS if k in payload]
    if not present_heavy:
        return payload, False

    existing_meta = payload.get("_compacted_keys")
    compacted_meta = dict(existing_meta) if isinstance(existing_meta, dict) else {}
    for key in present_heavy:
        raw = json.dumps(
            payload[key], ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        compacted_meta[key] = {
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }

    compacted = {k: v for k, v in payload.items() if k not in HEAVY_JOB_PAYLOAD_KEYS}
    compacted["_compacted_keys"] = compacted_meta
    return compacted, True


def _change_set_compactable_predicate() -> str:
    checks = " OR ".join(
        f'instr(data_json, \'"{field}"\') > 0' for field in COMPACTABLE_CHANGE_SET_FIELDS
    )
    return (
        f"json_extract(data_json, '$.status') = 'published' "
        f"AND instr(data_json, '\"manifest_version\"') = 0 AND ({checks})"
    )


def _jobs_compactable_predicate() -> tuple[str, tuple[str, ...]]:
    placeholders = ",".join("?" for _ in TERMINAL_JOB_STATUSES)
    checks = " OR ".join(
        f'instr(payload, \'"{field}"\') > 0' for field in HEAVY_JOB_PAYLOAD_KEYS
    )
    return (
        f"status IN ({placeholders}) AND instr(payload, '\"_compacted_keys\"') = 0 AND ({checks})",
        TERMINAL_JOB_STATUSES,
    )


def plan_ledger_compaction(conn: sqlite3.Connection | None = None) -> dict:
    """Return read-only counts and byte totals of compactable ledger rows."""
    from vector_lake import db_store

    connection = conn or db_store.get_connection()
    cs_pred = _change_set_compactable_predicate()
    cs_row = connection.execute(
        f"SELECT COUNT(*), COALESCE(SUM(length(CAST(data_json AS BLOB))), 0) "
        f"FROM change_sets WHERE {cs_pred}"
    ).fetchone()

    jobs_pred, jobs_params = _jobs_compactable_predicate()
    jobs_row = connection.execute(
        f"SELECT COUNT(*), COALESCE(SUM(length(CAST(payload AS BLOB))), 0) "
        f"FROM jobs WHERE {jobs_pred}",
        jobs_params,
    ).fetchone()

    return {
        "compactable_change_sets": int(cs_row[0] or 0) if cs_row else 0,
        "compactable_change_sets_bytes": int(cs_row[1] or 0) if cs_row else 0,
        "compactable_jobs": int(jobs_row[0] or 0) if jobs_row else 0,
        "compactable_jobs_bytes": int(jobs_row[1] or 0) if jobs_row else 0,
    }


@contextmanager
def _maybe_db_transaction(conn: sqlite3.Connection):
    from vector_lake import db_store

    if conn is db_store.get_connection() and not conn.in_transaction:
        with db_store.transaction():
            yield
    elif not conn.in_transaction:
        with conn:
            yield
    else:
        yield


def prune_ledger_bloat(
    conn: sqlite3.Connection | None = None,
    *,
    dry_run: bool = True,
    batch_size: int = 1000,
) -> dict:
    """Losslessly compact published ``change_sets`` and terminal ``jobs`` payloads in batches."""
    from vector_lake import db_store

    connection = conn or db_store.get_connection()
    if dry_run:
        plan = plan_ledger_compaction(connection)
        plan["applied"] = False
        return plan

    batch = max(1, int(batch_size))
    cs_pred = _change_set_compactable_predicate()
    jobs_pred, jobs_params = _jobs_compactable_predicate()

    cs_compacted = 0
    cs_bytes_before = 0
    cs_bytes_after = 0
    jobs_compacted = 0
    jobs_bytes_before = 0
    jobs_bytes_after = 0

    last_cs_rowid = 0
    while True:
        rows = connection.execute(
            f"SELECT rowid, change_set_id, data_json FROM change_sets "
            f"WHERE rowid > ? AND {cs_pred} ORDER BY rowid LIMIT ?",
            (last_cs_rowid, batch),
        ).fetchall()
        if not rows:
            break
        updates: list[tuple[str, str]] = []
        for row in rows:
            last_cs_rowid = int(row[0])
            raw_text = row[2]
            if not isinstance(raw_text, str) or not raw_text:
                continue
            try:
                parsed = json.loads(raw_text)
            except (TypeError, ValueError):
                continue
            compacted, changed = compact_change_set_payload(parsed)
            if not changed:
                continue
            new_text = json.dumps(compacted, ensure_ascii=False)
            cs_bytes_before += len(raw_text.encode("utf-8"))
            cs_bytes_after += len(new_text.encode("utf-8"))
            updates.append((new_text, str(row[1])))
        if updates:
            with _maybe_db_transaction(connection):
                connection.executemany(
                    "UPDATE change_sets SET data_json = ? WHERE change_set_id = ?",
                    updates,
                )
            cs_compacted += len(updates)

    last_job_rowid = 0
    while True:
        rows = connection.execute(
            f"SELECT rowid, job_id, payload FROM jobs "
            f"WHERE rowid > ? AND {jobs_pred} ORDER BY rowid LIMIT ?",
            (last_job_rowid, *jobs_params, batch),
        ).fetchall()
        if not rows:
            break
        updates = []
        for row in rows:
            last_job_rowid = int(row[0])
            raw_text = row[2]
            if not isinstance(raw_text, str) or not raw_text:
                continue
            try:
                parsed = json.loads(raw_text)
            except (TypeError, ValueError):
                continue
            compacted, changed = compact_terminal_job_payload(parsed)
            if not changed:
                continue
            new_text = json.dumps(compacted, ensure_ascii=False)
            jobs_bytes_before += len(raw_text.encode("utf-8"))
            jobs_bytes_after += len(new_text.encode("utf-8"))
            updates.append((new_text, str(row[1])))
        if updates:
            with _maybe_db_transaction(connection):
                connection.executemany(
                    "UPDATE jobs SET payload = ? WHERE job_id = ?",
                    updates,
                )
            jobs_compacted += len(updates)

    return {
        "applied": True,
        "change_sets_compacted": cs_compacted,
        "change_sets_bytes_before": cs_bytes_before,
        "change_sets_bytes_after": cs_bytes_after,
        "jobs_compacted": jobs_compacted,
        "jobs_bytes_before": jobs_bytes_before,
        "jobs_bytes_after": jobs_bytes_after,
    }
