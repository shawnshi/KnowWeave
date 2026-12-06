"""Regression suite verifying invariant-audit fixes across Subsystems A-E."""
from __future__ import annotations

import json
import math
import os
import sqlite3
from pathlib import Path
from unittest import mock

import pytest

from vector_lake import (
    claim_extractor,
    db_store,
    embedding_scheduler,
    governance_store,
    host_env,
    indexer,
    ingest_execution,
    ingest_worker,
    link_resolution,
    mutation_coordinator,
    outbox_retention,
    page_index_projection,
    projection_registry,
    purpose_contract,
    runtime_health,
    schema_validator,
    scoped_memory_search,
    tool_delete,
    tool_entity_dedup,
    tool_gc,
    tool_ingest,
    tool_memory,
    tool_rename,
    tool_search,
    tool_timeline,
    two_stage_index,
    wiki_utils,
)


def _valid_frontmatter(**overrides) -> dict:
    fm = {
        "id": "concept_test",
        "title": "Test Concept",
        "type": "concept",
        "domain": "General",
        "status": "Active",
        "epistemic-status": "seed",
        "categories": ["System_Architecture"],
        "updated": "2026-07-13T00:00:00+00:00",
        "sources": ["raw/test.pdf"],
        "strategic_scope": "core",
        "evidence_tier": "primary",
    }
    fm.update(overrides)
    return fm


# ---------------------------------------------------------------------------
# Subsystem A: Security, Scope Isolation, Escaping & Normalization
# ---------------------------------------------------------------------------


def test_schema_validator_normalizes_hyphens_and_rejects_bool_tension_intensity():
    with pytest.raises(schema_validator.SchemaViolationException):
        schema_validator.validate_schema(
            _valid_frontmatter(type="task-state"),
            "Body text.",
            "Task_Sample.md",
        )

    with pytest.raises(schema_validator.SchemaViolationException):
        schema_validator.validate_schema(
            _valid_frontmatter(tension_edges=[{"target": "Concept_Peer", "intensity": True}]),
            "Body text.",
            "Concept_Test.md",
        )


def test_wiki_filename_canonical_source_and_host_env_boundaries(tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        wiki_utils.validate_wiki_filename("Log.md")
    assert wiki_utils.validate_wiki_filename("Source_a.md") is None
    assert wiki_utils.canonical_source_name("raw/a.pdf") == "Source_a.md"
    assert wiki_utils.canonical_source_name("...") != "Source_.md"

    monkeypatch.setenv("VECTOR_LAKE_PAYLOAD_ROOT", str(Path("/").resolve()))
    with pytest.raises(host_env.PayloadRootError):
        host_env.payload_root_from_env()

    home_dir = Path("~").expanduser().resolve()
    assert host_env.is_within_host_home(home_dir / ".codex" / "example.txt") is True


def test_format_memory_result_escapes_xml_and_rerank_ignores_blank_tokens(monkeypatch):
    mem = {
        "memory_id": "m1",
        "memory_type": "fact'&\"type",
        "validity_state": "active",
        "scope_domain": "General",
        "scope_cluster": "<cluster>",
        "source_page": "Source_<A>",
        "retrieval_score": 0.9,
        "text": "Value < 5 & > 1",
    }
    xml = tool_search._format_memory_result(mem, as_xml=True, index=0)
    assert "Type='fact&#x27;&amp;&quot;type'" in xml
    assert "Source='Source_&lt;A&gt;'" in xml
    assert ">Value &lt; 5 &amp; &gt; 1" in xml

    monkeypatch.setattr(tool_search, "HAVE_CORE", False)
    ranked = tool_search._rerank_candidates_locally(
        "   \t\n  ",
        [(0.4, {"page_key": "A", "title": "A", "summary": "x"}), (0.9, {"page_key": "B", "title": "B", "summary": "y"})],
    )
    assert [item[1]["page_key"] for item in ranked] == ["A", "B"]


# ---------------------------------------------------------------------------
# Subsystem B: Rust Core Parity, Fallbacks & Two-Stage Drift Check
# ---------------------------------------------------------------------------


def test_native_core_nan_dangling_ppr_rrf_and_markdown_fixes():
    vector_lake_core = pytest.importorskip("vector_lake_core")

    with pytest.raises(ValueError):
        vector_lake_core.fast_bm25_rerank(["alpha"], [["alpha", "beta"]], [1.0, 2.0])

    ranks = vector_lake_core.fast_bm25_rerank(["alpha"], [["alpha", "beta"], ["alpha"]], [0.4, 0.9])
    assert len(ranks) == 2

    scores = vector_lake_core.fast_personalized_pagerank(
        {"a": [("b", 1.0), ("c", float("nan")), ("d", -5.0)], "b": []},
        ["a"],
        alpha=0.85,
    )
    assert all(math.isfinite(v) and v >= 0.0 for _, v in scores)

    with pytest.raises(ValueError):
        vector_lake_core.fast_reciprocal_rank_fusion([["a"]], k=-1)

    dedup_rrf = dict(vector_lake_core.fast_reciprocal_rank_fusion([["a", "a", "b"]], k=60))
    single_rrf = dict(vector_lake_core.fast_reciprocal_rank_fusion([["a", "b"]], k=60))
    assert dedup_rrf["a"] == pytest.approx(single_rrf["a"])

    links = vector_lake_core.fast_extract_wikilinks("See [[Outer [[Inner]]]] and [[Valid Target|Alias]].")
    assert ("Valid Target", "Alias") in links


def test_scoped_memory_search_respects_lowered_index_limit_and_status_drift(isolated_memory, monkeypatch):
    db_store.init_db()
    conn = db_store.get_connection()

    # Non-ASCII cased terms bypass RAM engine cleanly and return None for SQLite path
    assert scoped_memory_search._index_views(["straße"], [(5, False, ("fact",))], None, None, 100) is None

    monkeypatch.setattr(scoped_memory_search, "MAX_INDEX_CANDIDATES", 10)
    assert scoped_memory_search.MAX_INDEX_CANDIDATES < scoped_memory_search._DEFAULT_MAX_INDEX_CANDIDATES

    import struct

    emb_blob = struct.pack("<3072f", 1.0, *([0.0] * 3071))
    with db_store.transaction():
        conn.execute(
            "INSERT OR REPLACE INTO vec_embedding_projection (id, model, dimension, written_at) VALUES (1, 'test-model', 3072, '2026-07-13T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO vec_embeddings (page_key, embedding) VALUES (?, ?)",
            ("Concept_Real", emb_blob),
        )
        two_stage_index.build(conn)
    assert two_stage_index.status(conn) is not None
    # Equal-count key drift must invalidate status() -> None
    with db_store.transaction():
        conn.execute(f"UPDATE {two_stage_index.FLOAT_TABLE} SET page_key = 'Concept_Ghost'")
    assert two_stage_index.status(conn) is None


# ---------------------------------------------------------------------------
# Subsystem C: Governance, Purpose Contract, Claim Extraction & Memory Pages
# ---------------------------------------------------------------------------


def test_purpose_contract_strict_bool_and_eof_frontmatter(isolated_memory):
    with pytest.raises(purpose_contract.PurposeContractError):
        purpose_contract.validate_purpose_contract({
            "purpose_version": "1.0",
            "intent_keywords": ["x"],
            "scope": {"core": ["x"], "edge": [], "excluded": [], "marketing_noise": []},
            "synthesis_policy": {"min_distinct_sources": True, "min_tension_intensity": 0.5},
        })

    parsed = purpose_contract._parse_frontmatter("---\npurpose_version: '1.0'\n---")
    assert parsed["purpose_version"] == "1.0"


def test_claim_extractor_nested_parens_calendar_and_section_2_insertion(isolated_memory):
    db_store.init_db()
    (isolated_memory / "purpose.md").write_text(
        "---\npurpose_version: '12.0'\nintent_keywords: [test]\nscope:\n  core: [test]\n  edge: [edge]\n"
        "  excluded: [excluded]\n  marketing_noise: [noise]\nevidence_tiers:\n  primary: Primary\n"
        "sir_registry:\n  - id: SIR_TEST\n    status: active\n    review_after: 2099-01-01\n    signal_keywords: [test]\n"
        "synthesis_policy:\n  min_distinct_sources: 2\n  min_tension_intensity: 0.5\n---\nPurpose.\n",
        encoding="utf-8",
    )
    body = (
        "## 1. 编译事实 (Compiled Facts)\n"
        "- Static note\n\n"
        "## 2. 证据时间线 (Evidence Timeline - WRITE MODEL)\n"
        "- [2026-07-13] [Observation] Existing claim\n\n"
        "## Notes\n"
        "Trailing note.\n"
    )
    pref_path = isolated_memory / "wiki" / "Concept_UserPreferences.md"
    pref_path.write_text(
        "---\nid: operational-memory-preference\ntitle: User Preferences\ntype: concept\nmemory_type: preference\n"
        "domain: System\nstatus: Active\nepistemic-status: evergreen\ncategories: [System_Architecture]\n"
        "updated: 2026-07-13T00:00:00+00:00\nsources: [Source_Operational-Memory]\nstrategic_scope: core\nevidence_tier: primary\n---\n"
        + body,
        encoding="utf-8",
    )
    msg = tool_memory.update_operational_memory("preference", "Prefer concise diffs")
    assert "Concept_UserPreferences.md" in msg
    updated = pref_path.read_text(encoding="utf-8")
    sec2 = updated.split("## 2. 证据时间线")[1].split("## Notes")[0]
    assert "Prefer concise diffs" in sec2

    raw_md = (
        "---\nid: concept_cal\ntitle: Cal\ntype: concept\ndomain: General\nstatus: Active\n"
        "epistemic-status: seed\ncategories: [System_Architecture]\nupdated: 2026-07-13T00:00:00+00:00\n"
        "sources: []\nstrategic_scope: core\nevidence_tier: primary\n---\n"
        "## 1. 编译事实 (Compiled Facts)\n"
        "- summary: First paragraph point\n"
        "- summary: Second distinct point\n\n"
        "## 2. 证据时间线 (Evidence Timeline - WRITE MODEL)\n"
        "- [2026-02-29] [Observation] Valid fact about Foo (Source: [[Source_A (2026)]]).\n"
    )
    extracted = claim_extractor.extract_page_objects(
        "Concept_Cal.md",
        *wiki_utils.split_frontmatter(raw_md),
    )
    claims = extracted["claims"]
    summary_ids = [c["claim_id"] for c in claims if "point" in c["claim_text"]]
    assert len(set(summary_ids)) == len(summary_ids)
    # Invalid leap day 2026-02-29 must not validate as 2026-02-29 temporal anchor
    assert all(c.get("temporal_anchor") != "2026-02-29" for c in claims)


def test_governance_ttl_fallback_and_non_finite_guard():
    assert governance_store._float_or_zero(True) == 0.0
    assert governance_store._float_or_zero(float("nan")) == 0.0

    mem = governance_store._memory_object_from_claim({
        "claim_id": "c_ttl",
        "claim_text": "Operational policy detail",
        "claim_type": "fact",
        "ttl_days": 0,
        "updated_at": "2026-07-13T00:00:00+00:00",
        "epistemic_status": "verified",
    })
    assert mem["ttl_days"] > 0
    assert mem["validity_state"] != "expired"


# ---------------------------------------------------------------------------
# Subsystem D: Outbox Retention, Cascade Delete, Timeline & Projection Ordering
# ---------------------------------------------------------------------------


def test_outbox_retention_and_projection_order_and_cascade_prefix_isolation(isolated_memory):
    assert "failed" not in outbox_retention.TERMINAL_STATES
    pilot_names = [p.name for p in projection_registry.PILOTS]
    assert pilot_names.index("page_projection") < pilot_names.index("vectors")

    db_store.init_db()
    conn = db_store.get_connection()
    with db_store.transaction():
        conn.execute(
            "INSERT INTO entities (entity_id, data_json, updated_at) VALUES (?, ?, ?)",
            ("entity_a", json.dumps({"entity_id": "entity_a", "page_key": "Concept_A", "type": "concept"}), "2026-07-13T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO entities (entity_id, data_json, updated_at) VALUES (?, ?, ?)",
            ("entity_ab", json.dumps({"entity_id": "entity_ab", "page_key": "Concept_A_Extended", "type": "concept"}), "2026-07-13T00:00:00+00:00"),
        )
    db_store.delete_node_cascade("Concept_A")
    remaining = {r[0] for r in conn.execute("SELECT f_page_key FROM entities").fetchall()}
    assert remaining == {"Concept_A_Extended"}

    claim = {
        "claim_id": "c_t1",
        "claim_text": "Canonical description",
        "claim_type": "timeline-event",
        "temporal_anchor": "2026-07-13",
        "subject_entity_ids": [],
        "source_ids": [],
    }
    with db_store.transaction():
        conn.execute(
            "INSERT INTO claims (claim_id, claim_text, status, data_json, updated_at) VALUES (?, ?, 'active', ?, ?)",
            ("c_t1", "Canonical description", json.dumps(claim), "2026-07-13T00:00:00+00:00"),
        )
    tool_timeline.rebuild_timeline_events_from_claims(dry_run=False)
    with db_store.transaction():
        conn.execute("UPDATE timeline_events SET description = 'Stale different description'")
    th = tool_timeline.timeline_projection_health()
    assert th["payload_mismatches"] == 1
    assert set(tool_timeline.timeline_projection_parity()) == {"canonical", "projection", "missing", "extra"}


# ---------------------------------------------------------------------------
# Subsystem E: Dedup, Scheduler, Breaker, Worker, Admission, GC/Delete/Rename, Health
# ---------------------------------------------------------------------------


def test_indexer_dedup_and_scheduler_budget_and_rate_limiter(isolated_memory):
    assert indexer.TYPE_AFFINITY["concept"]["event"] == indexer.TYPE_AFFINITY["event"]["concept"] == 1.2
    assert tool_entity_dedup._norm_conflicts_short_symbols("c", "c", "C++", "C#") is True

    clamped, tokens = embedding_scheduler.clamp_to_token_budget("x" * 100, 0)
    assert len(clamped) >= 1 and tokens >= 1

    db_store.init_db()
    limiter = embedding_scheduler.MinuteRateLimiter(embedding_scheduler.EmbeddingRateConfig())
    with db_store.transaction():
        limiter.conn = db_store.get_connection()
        wait = limiter.reserve(10, durable=False)
        assert wait is None or wait >= 0.0


def test_ingest_circuit_delay_monotonic_and_worker_orphan_cleanup(isolated_memory, tmp_path, monkeypatch):
    state_file = tmp_path / "breaker.json"
    breaker = ingest_execution.BackendCircuit(state_file, "codex", "cmd")
    assert breaker.delay(12.0) == 12.0

    # Pre-mark DispatchClaimLost -> created subagent task packet must be unlinked cleanly
    removed_packets = []
    monkeypatch.setattr(ingest_worker, "_runner_paused_or_open", lambda: None)
    monkeypatch.setattr(ingest_worker, "_ingest_finalization_proven", lambda *a, **k: False)
    monkeypatch.setattr(ingest_worker, "claim_pending_jobs", lambda limit=5, lease_seconds=120: [{
        "job_id": "job-lost-1",
        "task_type": "ingest",
        "payload": json.dumps({"filepath": str(isolated_memory / "raw" / "note.md"), "hash": "h", "canonical_name": "Source_note.md", "instructions": "do"}),
        "lease_until": "2099-01-01T00:00:00+00:00",
        "updated_at": "2026-07-13T00:00:00+00:00",
    }])
    monkeypatch.setattr(tool_ingest, "requeue_legacy_ingest_jobs", lambda: 0)
    monkeypatch.setattr(tool_ingest, "refresh_ingest_dispatch_payload", lambda p: p)
    monkeypatch.setattr(ingest_worker, "build_output_contract", lambda: {})
    monkeypatch.setattr(ingest_worker, "_subagent_ingest_prompt", lambda instr: instr)
    monkeypatch.setattr(ingest_worker, "create_subagent_task", lambda *a, **k: tmp_path / "orphan_pkt.json")
    monkeypatch.setattr(
        ingest_worker,
        "mark_job_awaiting_subagent",
        mock.Mock(side_effect=ingest_worker.DispatchClaimLost("lost")),
    )
    from vector_lake import subagent_handoff

    monkeypatch.setattr(subagent_handoff, "remove_subagent_task", lambda p: removed_packets.append(p))
    ingest_worker.process_jobs()
    assert removed_packets == [str(tmp_path / "orphan_pkt.json")]

    db_store.init_db()
    raw = isolated_memory / "raw" / "note.md"
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_text("# Note\nSome content for ingest.", encoding="utf-8")
    payload = {
        "filepath": str(raw),
        "hash": "legacy-hash",
        "canonical_name": "Source_note.md",
        "instructions": "old",
    }
    job_id = db_store.enqueue_job("ingest", payload)
    conn = db_store.get_connection()
    with db_store.transaction():
        conn.execute(
            "UPDATE jobs SET status='failed', retries=? WHERE job_id=?",
            (db_store.MAX_INGEST_ATTEMPTS, job_id),
        )
    # Terminal failed jobs (retries >= MAX_INGEST_ATTEMPTS) must NOT be resurrected by legacy requeue
    assert tool_ingest.requeue_legacy_ingest_jobs() == 0


def test_gc_strips_inbound_wikilinks_and_rename_single_quote_isolation(isolated_memory):
    db_store.init_db()
    peer = isolated_memory / "wiki" / "Concept_Peer.md"
    orphan = isolated_memory / "wiki" / "Vendor_Gone.md"
    (isolated_memory / "wiki").mkdir(parents=True, exist_ok=True)

    peer.write_text(
        "---\nid: entity_peer\ntitle: Peer\ntype: concept\ndomain: General\nstatus: Active\n"
        "epistemic-status: seed\ncategories: [System_Architecture]\nupdated: 2026-07-13T00:00:00+00:00\n"
        "sources: []\nstrategic_scope: core\nevidence_tier: primary\n---\n"
        "Link to [[Vendor_Gone|Acme Vendor]] and `[keep [[Vendor_Gone]] in code]`.\n",
        encoding="utf-8",
    )
    cleaned = tool_gc._strip_deleted_wikilinks(peer.read_text(encoding="utf-8"), {"Vendor_Gone"})
    assert "Acme Vendor" in cleaned
    assert "`[keep [[Vendor_Gone]] in code]`" in cleaned
    assert cleaned.count("[[Vendor_Gone") == 1

    replaced = tool_rename._replace_resolved_links(
        "Here's an unmatched ' quote.\nNow [[Concept_Old]] works cleanly.\n",
        "Concept_Old",
        "Concept_New",
        "Old",
        {"concept_old": "Concept_Old", "old": "Concept_Old"},
        {"old": "Concept_Old"},
    )
    assert "[[Concept_New" in replaced


def test_delete_canonical_only_and_runtime_health_guards(isolated_memory, monkeypatch):
    db_store.init_db()
    raw_dir = isolated_memory / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw = raw_dir / "gone.md"
    raw.write_text("# Gone", encoding="utf-8")
    conn = db_store.get_connection()
    with db_store.transaction():
        conn.execute(
            "INSERT INTO entities (entity_id, data_json, updated_at) VALUES (?, ?, ?)",
            (
                "entity_source_gone",
                json.dumps({
                    "entity_id": "entity_source_gone",
                    "page_key": "Source_gone",
                    "type": "source",
                    "sources": ["raw/gone.md"],
                }),
                "2026-07-13T00:00:00+00:00",
            ),
        )
    report = tool_delete.delete_source(str(raw), dry_run=True)
    assert "Source_gone.md (canonical-only)" in report

    monkeypatch.setenv("VECTOR_LAKE_OUTBOX_MAX_BACKLOG", "not-an-int")
    health = runtime_health.assess_runtime_health()
    assert any("invalid_env_int:VECTOR_LAKE_OUTBOX_MAX_BACKLOG" in w for w in health["warnings"])

    monkeypatch.setattr(db_store, "get_db_path", mock.Mock(side_effect=RuntimeError("boom")))
    err_health = runtime_health.assess_runtime_health()
    assert err_health["ok"] is False
    assert err_health["hard_ok"] is False
    assert err_health["degraded"] == []


@pytest.mark.skipif(os.name != "nt", reason="Windows-only owned admission/reader contract")
def test_source_binding_admission_recovery_rollback_and_archived_revoke(tmp_path):
    import hashlib
    from vector_lake import query_evidence as evidence
    from vector_lake import source_binding_admission as admission
    from vector_lake import source_binding_record as records

    root = tmp_path / "MEMORY"
    meta = root / "wiki" / ".meta"
    meta.mkdir(parents=True)
    ref = "raw/人工智能/src.md"
    raw_file = root / "raw" / "人工智能" / "src.md"
    raw_file.parent.mkdir(parents=True)
    raw_bytes = b"# Synthetic Source\nSome binding evidence.\n"
    raw_file.write_bytes(raw_bytes)
    key = "Source_archived-revoke"
    domain = "Artificial_Intelligence"
    source = {
        "entity_id": "ent-src-archived",
        "id": "src-archived",
        "page_key": key,
        "canonical_name": key + ".md",
        "type": "source",
        "status": "Active",
        "domain": domain,
        "topic_cluster": "Synth",
        "sources": [ref],
        "source_hash": None,
        "source_frontmatter": None,
    }
    db_path = meta / "vector_lake.db"
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            "CREATE TABLE entities(entity_id TEXT PRIMARY KEY,data_json TEXT,"
            "f_page_key TEXT GENERATED ALWAYS AS (json_extract(data_json,'$.page_key')) STORED);"
            "CREATE TABLE page_index_nodes(node_key TEXT PRIMARY KEY,domain TEXT,topic_cluster TEXT);"
            "CREATE TABLE jobs(job_id TEXT PRIMARY KEY,task_type TEXT,payload TEXT,status TEXT,"
            "retries INTEGER DEFAULT 0,error_msg TEXT,created_at TEXT,updated_at TEXT,available_at TEXT,"
            "lease_until TEXT,lease_owner TEXT,lease_token TEXT,lease_generation INTEGER DEFAULT 0,"
            "idempotency_key TEXT,task_packet_path TEXT,completed_at TEXT,result_json TEXT);"
        )
        conn.execute("INSERT INTO entities(entity_id,data_json) VALUES (?,?)", (source["entity_id"], json.dumps(source)))
        conn.execute("INSERT INTO page_index_nodes VALUES (?,?,?)", (key, domain, "Synth"))

    target = admission.BindingTarget(key, domain, ref, hashlib.sha256(raw_bytes).hexdigest())
    host = admission.SourceBindingAdmissionHost(
        root, {"exclude_paths": [], "supported_extensions": [".md"]}, (target,), owner_scope_sha256="c" * 64
    )
    prepared = host.prepare(key, domain)

    # 1. Pre-commit failure (triggered via CHECK/trigger or simulated failure inside transaction): unlink recovery file
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TRIGGER abort_complete BEFORE UPDATE ON jobs BEGIN SELECT RAISE(ABORT, 'fail_precommit'); END")
    before_files = set(meta.iterdir())
    with pytest.raises(Exception):
        host.admit(prepared)
    after_files = set(meta.iterdir())
    assert [p for p in after_files - before_files if p.name.startswith("source-binding-before-")] == []

    # 2. Drop trigger, admit cleanly, then verify _source(..., allow_archived=True) resolves Archived record
    #    and revoke() succeeds when PreparedAdmission/receipt match that archived canonical entity
    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TRIGGER abort_complete")
    admitted = host.admit(prepared)
    assert admitted["status"] == "admitted"

    archived_source = dict(source, status="Archived")
    archived_fp = records.record_fingerprint(archived_source)
    archived_target = admission.BindingTarget(key, domain, ref, hashlib.sha256(raw_bytes).hexdigest())
    archived_prepared = admission.PreparedAdmission(archived_target, archived_fp, "c" * 64)
    archived_host = admission.SourceBindingAdmissionHost(
        root, {"exclude_paths": [], "supported_extensions": [".md"]}, (archived_target,), owner_scope_sha256="c" * 64
    )
    archived_job_id = records.receipt_job_id(key, domain, archived_fp)
    archived_receipt = {
        "schema_version": 1,
        "kind": records.KIND,
        "node_key": key,
        "domain": domain,
        "source_record_sha256": archived_fp,
        "raw_reference": ref,
        "raw_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "owner_scope_sha256": "c" * 64,
        "receipt_job_id": archived_job_id,
        "admitted_at": "2026-07-13T00:00:00+00:00",
        "raw_size": len(raw_bytes),
        "binding_scope": records.BINDING_SCOPE,
        "recovery_sha256": "a" * 64,
    }
    archived_receipt_sha = hashlib.sha256(records.canonical_bytes(archived_receipt)).hexdigest()
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE entities SET data_json=? WHERE entity_id=?", (json.dumps(archived_source), source["entity_id"]))
        conn.execute(
            "INSERT INTO jobs (job_id,task_type,payload,status,retries,error_msg,created_at,updated_at,available_at,lease_generation,completed_at,result_json) "
            "VALUES (?,?,?,?,0,'',?,?,?,1,?,?)",
            (
                archived_job_id,
                records.KIND,
                records.canonical_bytes({k: archived_receipt[k] for k in ("schema_version", "kind", "node_key", "domain", "source_record_sha256", "raw_reference", "raw_sha256", "owner_scope_sha256")}).decode(),
                "completed",
                "2026-07-13T00:00:00+00:00",
                "2026-07-13T00:00:00+00:00",
                "2026-07-13T00:00:00+00:00",
                "2026-07-13T00:00:00+00:00",
                records.canonical_bytes(archived_receipt).decode(),
            ),
        )
    revoked = archived_host.revoke(archived_prepared, expected_receipt_sha256=archived_receipt_sha)
    assert revoked["status"] == "revoked"

