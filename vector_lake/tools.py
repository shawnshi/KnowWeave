"""Lazy public tool facade for CLI and MCP surfaces (PEP 562)."""
from __future__ import annotations

import importlib

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "delete_source": ("vector_lake.tool_delete", "delete_source"),
    "doctor_vector_lake": ("vector_lake.tool_doctor", "doctor_vector_lake"),
    "debt_vector_lake": ("vector_lake.tool_debt", "debt_vector_lake"),
    "gc_vector_lake": ("vector_lake.tool_gc", "gc_vector_lake"),
    "audit_graph": ("vector_lake.tool_graph", "audit_graph"),
    "visualize_vector_lake": ("vector_lake.tool_graph", "visualize_vector_lake"),
    "lint_vector_lake": ("vector_lake.tool_lint", "lint_vector_lake"),
    "merge_suggestions_vector_lake": ("vector_lake.tool_merge", "merge_suggestions_vector_lake"),
    "check_duplicate_entity": ("vector_lake.tool_entity_dedup", "check_duplicate_entity"),
    "claim_ingest_tasks": ("vector_lake.tool_ingest", "claim_ingest_tasks"),
    "clear_abandoned_ingest_sources": ("vector_lake.tool_ingest", "clear_abandoned_ingest_sources"),
    "close_terminal_failed_ingest_jobs": ("vector_lake.tool_ingest", "close_terminal_failed_ingest_jobs"),
    "expire_ingest_tasks": ("vector_lake.tool_ingest", "expire_ingest_tasks"),
    "finalize_ingest": ("vector_lake.tool_ingest", "finalize_ingest"),
    "list_abandoned_ingest_sources": ("vector_lake.tool_ingest", "list_abandoned_ingest_sources"),
    "list_terminal_failed_ingest_jobs": ("vector_lake.tool_ingest", "list_terminal_failed_ingest_jobs"),
    "list_ingest_tasks": ("vector_lake.tool_ingest", "list_ingest_tasks"),
    "prepare_ingest_batch": ("vector_lake.tool_ingest", "prepare_ingest_batch"),
    "prepare_query_context": ("vector_lake.tool_query", "prepare_query_context"),
    "preview_query_context": ("vector_lake.tool_query", "preview_query_context"),
    "finalize_query_synthesis": ("vector_lake.tool_query", "finalize_query_synthesis"),
    "get_query_evidence": ("vector_lake.query_evidence_host", "configured_query_evidence"),
    "review_vector_lake": ("vector_lake.tool_review", "review_vector_lake"),
    "assemble_context": ("vector_lake.tool_search", "assemble_context"),
    "search_vector_lake": ("vector_lake.tool_search", "search_vector_lake"),
    "sync_vector_lake": ("vector_lake.tool_sync", "sync_vector_lake"),
    "rebuild_two_stage_vector_index": ("vector_lake.two_stage_index", "rebuild_report"),
    "trace_vector_lake": ("vector_lake.tool_trace", "trace_vector_lake"),
    "rebuild_timeline_events_from_claims": ("vector_lake.tool_timeline", "rebuild_timeline_events_from_claims"),
    "repair_timeline_projection": ("vector_lake.tool_timeline", "repair_timeline_projection"),
    "maybe_rebuild_memory_gram_index": ("vector_lake.memory_gram_index", "maybe_rebuild_memory_gram_index"),
    "memory_gram_index_report": ("vector_lake.memory_gram_index", "memory_gram_index_report"),
    "rebuild_memory_gram_index": ("vector_lake.memory_gram_index", "rebuild_memory_gram_index"),
    "canonical_backfill_missing_wiki": ("vector_lake.tool_projection", "canonical_backfill_missing_wiki"),
    "embedding_backfill_projection": ("vector_lake.tool_projection", "embedding_backfill_projection"),
    "projection_diff_report": ("vector_lake.tool_projection", "projection_diff_report"),
    "rebuild_index_projection": ("vector_lake.tool_projection", "rebuild_index_projection"),
    "restore_missing_wiki_from_canonical": ("vector_lake.tool_projection", "restore_missing_wiki_from_canonical"),
    "research_vector_lake": ("vector_lake.tool_research", "research_vector_lake"),
    "review_strategic_purpose": ("vector_lake.tool_purpose", "review_strategic_purpose"),
    "IDEMPOTENCY_TABLES": ("vector_lake.tool_maintenance", "IDEMPOTENCY_TABLES"),
    "backup_retention_report": ("vector_lake.tool_maintenance", "backup_retention_report"),
    "claim_projection_drift_report": ("vector_lake.tool_maintenance", "claim_projection_drift_report"),
    "idempotency_index_report": ("vector_lake.tool_maintenance", "idempotency_index_report"),
    "outbox_recovery": ("vector_lake.tool_maintenance", "outbox_recovery"),
    "repair_claim_pointers": ("vector_lake.tool_maintenance", "repair_claim_pointers"),
    "repair_idempotency_keys": ("vector_lake.tool_maintenance", "repair_idempotency_keys"),
    "claim_evidence_queue": ("vector_lake.evidence_gap_dispatch", "claim_evidence_queue"),
    "backfill_provenance": ("vector_lake.provenance_backfill", "backfill_provenance"),
    "revert_provenance_backfill": ("vector_lake.provenance_backfill", "revert_provenance_backfill"),
    "accept_unrecorded_provenance": ("vector_lake.provenance_legacy", "accept_unrecorded_provenance"),
    "backfill_anchors": ("vector_lake.anchor_backfill", "backfill_anchors"),
    "draft_anchors": ("vector_lake.anchor_backfill", "draft_anchors"),
}

__all__ = list(_LAZY_EXPORTS.keys())


def __getattr__(name: str):
    spec = _LAZY_EXPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = spec
    mod = importlib.import_module(mod_name)
    value = getattr(mod, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
