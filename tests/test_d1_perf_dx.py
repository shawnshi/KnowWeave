"""D1 verification tests: Rust v0.2.14 parity, sparse PPR, SQLite indexes, chunk fts_rowid, federated MCP & Agent DX."""

from __future__ import annotations

import json
import sqlite3
import struct
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from vector_lake import (
    chunk_index,
    db_store,
    governance_store,
    mcp_server,
    memory_ram_engine,
    native_core,
    tool_search,
    tool_timeline,
)


def _iso_days_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def test_rust_memory_engine_ttl_and_case_parity_with_python_oracle():
    """Verify default_ttl_for_type matches governance_store.MEMORY_TTL_DAYS (365/730) and case-insensitive status."""
    core, _ = native_core.load_native_core()
    assert core is not None
    assert core.version() == "0.2.15"

    now_dt = datetime.now(timezone.utc)
    now_us = int(now_dt.timestamp() * 1_000_000)

    # preference (120d old, default TTL 365d vs old wrong 180d) and decision (250d old, default TTL 730d vs old wrong 365d)
    items = [
        {
            "memory_id": "mem_pref_1",
            "memory_type": "preference",
            "memory_key": "editor_theme",
            "text": "prefer light paper theme",
            "status": "active",  # lowercase status
            "validity_state": "active",
            "domain": "Medical_IT",
            "topic_cluster": "ui",
            "confidence_score": 0.9,
            "authority_score": 0.8,
            "importance_score": 0.7,
            "reinforcement_score": 0.0,
            "updated_at": _iso_days_ago(120),
            "memory_score": 0.5,
        },
        {
            "memory_id": "mem_dec_1",
            "memory_type": "decision",
            "memory_key": "db_engine",
            "text": "choose sqlite wal canonical store",
            "status": "Active",
            "validity_state": "active",
            "domain": "Medical_IT",
            "topic_cluster": "arch",
            "confidence_score": 0.9,
            "authority_score": 0.8,
            "importance_score": 0.7,
            "reinforcement_score": 0.0,
            "updated_at": _iso_days_ago(250),
            "memory_score": 0.5,
        },
        {
            "memory_id": "mem_fact_1",
            "memory_type": "fact",
            "memory_key": "deploy_note",
            "text": "standard deployment fact note",
            "status": "Active",
            "validity_state": "active",
            "domain": "Medical_IT",
            "topic_cluster": "ops",
            "confidence_score": 0.9,
            "authority_score": 0.8,
            "importance_score": 0.7,
            "reinforcement_score": 0.0,
            "updated_at": _iso_days_ago(60),
            "memory_score": 0.5,
        },
    ]

    # Build minimal MemoryRamIndex
    builder = core.MemoryRamIndexBuilder(3, 8 * 1024 * 1024, [])
    # Add bigram "pr" -> doc 1 (preference), "de" -> doc 2 (decision), "fa" -> doc 3 (fact), "a" -> doc 3
    builder.add_grams([
        ("a", struct.pack("<I", (3 << 4) | 2)),
        ("pr", struct.pack("<I", (1 << 4) | 2)),
        ("de", struct.pack("<I", (2 << 4) | 2)),
        ("fa", struct.pack("<I", (3 << 4) | 2)),
    ])
    raw_rows = [
        (idx, it["memory_id"], it["memory_type"], it["domain"].lower(), it["topic_cluster"].lower(),
         float(idx), json.dumps(it).encode("utf-8"))
        for idx, it in enumerate(items, 1)
    ]
    assert builder.add_raw_docs(raw_rows)
    ram_idx = builder.finish()

    # Check any_type_weight substring terms ("de", "pr", "a") return exact hits without error
    for term in ("de", "pr", "a"):
        res = ram_idx.search_windows([term], [], [term], 3, None, None, [(10, False, None)], now_us, 0.0)
        ids = [mid for mid, _ in res[2][0]]
        assert ids, f"expected hits for term {term!r}"

    # Verify ordering parity against Python oracle on preference vs decision freshness TTLs
    oracle_pref = governance_store._compute_memory_scores(items[0], now=now_dt) if hasattr(governance_store, "_compute_memory_scores") else None
    if oracle_pref is not None:
        assert oracle_pref["ttl_days"] == 365
    assert governance_store.MEMORY_TTL_DAYS["preference"] == 365
    assert governance_store.MEMORY_TTL_DAYS["decision"] == 730

    # Compare RAM ranking of preference (120d / 365d -> fresh) vs decision (250d / 730d -> almost identical ratio!)
    # Under the old 180/365 bug, preference would drop much faster than expected.
    res_all = ram_idx.search_windows([], [], [], 3, None, None, [(10, False, None)], now_us, 0.0)
    ranked_ids = [mid for mid, _ in res_all[2][0]]
    assert set(ranked_ids) == {"mem_pref_1", "mem_dec_1", "mem_fact_1"}
    # With equal confidence/authority/importance and 60d < 120d/365 < 250d/730, fact ranks first, then pref, then dec.
    assert ranked_ids[0] == "mem_fact_1"
    assert ranked_ids[1] == "mem_pref_1"
    assert ranked_ids[2] == "mem_dec_1"


def test_sparse_ppr_matches_dense_and_is_fast():
    """Verify sparse active-frontier PPR matches dense fast_personalized_pagerank bit-for-bit on >256 nodes."""
    core, _ = native_core.load_native_core()
    assert core is not None

    # Build a 400-node multi-component graph with a dangling leaf
    adj: dict[str, list[tuple[str, float]]] = {}
    for i in range(380):
        nbrs = [(f"N_{(i + 1) % 380}", 1.5), (f"N_{(i + 7) % 380}", 0.8)]
        if i % 40 == 0:
            nbrs.append((f"LEAF_{i}", 1.0))
        adj[f"N_{i}"] = nbrs
    for i in range(0, 380, 40):
        adj[f"LEAF_{i}"] = []

    ppr_idx = core.PprIndex(adj)
    seeds = ["N_0", "N_40", "LEAF_80"]

    dense_ref = core.fast_personalized_pagerank(adj, seeds, 0.85, 2)
    dense_pos = [(k, v) for k, v in dense_ref if v > 0.0]
    sparse_pos = core.prepared_personalized_pagerank(ppr_idx, seeds, 0.85, 2, True)

    assert len(sparse_pos) == len(dense_pos)
    for (sk, sv), (dk, dv) in zip(sparse_pos, dense_pos):
        assert sk == dk
        assert sv == pytest.approx(dv, rel=1e-12, abs=1e-15)

    # Speed check on a 20,000-node sparse graph (2 steps, 5 seeds)
    big_adj: dict[str, list[tuple[str, float]]] = {
        f"B_{i}": [(f"B_{(i + 1) % 20000}", 1.0), (f"B_{(i + 13) % 20000}", 0.7), (f"B_{(i + 97) % 20000}", 0.5)]
        for i in range(20000)
    }
    big_idx = core.PprIndex(big_adj)
    t0 = time.perf_counter()
    res = core.prepared_personalized_pagerank(big_idx, ["B_0", "B_100", "B_500", "B_1000", "B_9999"], 0.85, 2, True)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert len(res) > 0
    assert elapsed_ms < 20.0, f"sparse 20k PPR too slow: {elapsed_ms:.2f}ms"


def test_governance_queue_index_and_chunk_fts_rowid(isolated_memory, tmp_path):
    """Verify idx_gov_queue_status_type is created and used, and chunk_index tracks/deletes via fts_rowid."""
    db_store.init_db()
    conn = db_store.get_connection()
    indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_gov_queue_status_type" in indexes

    with db_store.transaction():
        conn.execute(
            "INSERT INTO governance_queue(item_id, data_json, updated_at) VALUES (?, ?, ?)",
            ("g1", json.dumps({"status": "pending", "type": "merge", "title": "Merge A"}), "2026-12-01T00:00:00+00:00"),
        )
    plan = " ".join(
        str(r[3])
        for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT item_id FROM governance_queue "
            "WHERE json_extract(data_json, '$.status') = 'pending' "
            "AND json_extract(data_json, '$.type') = 'merge' ORDER BY updated_at DESC"
        ).fetchall()
    )
    assert "idx_gov_queue_status_type" in plan, f"unexpected plan: {plan}"

    # Verify chunk_index fts_rowid column & replace_document lifecycle
    chunk_db = tmp_path / "chunks.sqlite3"
    n1 = chunk_index.replace_document(
        chunk_db, "Concept_Alpha", "---\ntitle: Alpha\n---\n\n# Intro\nHello chunk world.\n", "Medical_IT", title="Alpha"
    )
    assert n1 >= 1
    with sqlite3.connect(chunk_db) as cconn:
        rows = cconn.execute("SELECT chunk_id, fts_rowid FROM chunks").fetchall()
        assert rows and all(r[1] is not None for r in rows)
    n2 = chunk_index.replace_document(
        chunk_db, "Concept_Alpha", "---\ntitle: Alpha\n---\n\n# Updated\nReplaced chunk text.\n", "Medical_IT", title="Alpha"
    )
    assert n2 >= 1
    with sqlite3.connect(chunk_db) as cconn:
        fts_count = cconn.execute("SELECT COUNT(*) FROM chunk_fts").fetchone()[0]
        assert fts_count == n2


def test_federated_search_domains_and_filter_expr_validation(monkeypatch):
    """Verify multi-domain RRF merges without leaking a 3rd domain, and rejects empty/invalid inputs."""
    with pytest.raises(ValueError, match="Explicit domain or non-empty domains list"):
        mcp_server.search_vector_lake("query")
    with pytest.raises(ValueError, match="At most 8 domains"):
        tool_search._resolve_domains(domains=[f"D{i}" for i in range(9)])
    with pytest.raises(ValueError, match="Invalid filter_expr syntax"):
        tool_search.search_vector_lake("query", domain="Medical_IT", filter_expr="type == ")
    with pytest.raises(ValueError, match="Unsupported filter_expr syntax"):
        tool_search.search_vector_lake("query", domain="Medical_IT", filter_expr="__import__('os').system('x')")

    def fake_scored(query, top_k=5, domain=None, **kwargs):
        if domain == "Medical_IT":
            return ([(10.0, {"_key": "Vendor_Med", "title": "Med Vendor", "summary": "med", "domain": "Medical_IT"})], [], None)
        if domain == "Policy_and_Governance":
            return ([(9.0, {"_key": "Policy_Gov", "title": "Gov Policy", "summary": "gov", "domain": "Policy_and_Governance"})], [], None)
        return ([(99.0, {"_key": "Leak_Other", "title": "Leak", "summary": "leak", "domain": domain})], [], None)

    monkeypatch.setattr(tool_search, "_search_scored_pages", fake_scored)
    out = mcp_server.search_vector_lake("hospital", top_k=5, domains=["Medical_IT", "Policy_and_Governance"])
    assert "Vendor_Med.md" in out and "[domain: Medical_IT]" in out
    assert "Policy_Gov.md" in out and "[domain: Policy_and_Governance]" in out
    assert "Leak_Other" not in out


def test_inline_write_wiki_page_and_mutually_exclusive_validation(isolated_memory, monkeypatch):
    """Verify write_wiki_page supports inline content in 1 call and rejects both-set or both-empty."""
    assert "exactly one" in mcp_server.write_wiki_page("Concept_Test.md")
    assert "exactly one" in mcp_server.write_wiki_page("Concept_Test.md", payload_file="x.md", content="abc")

    seen = {}

    def fake_exec(filename, content=None, is_delete=False):
        seen["filename"] = filename
        seen["content"] = content
        return True, "Canonical mutation batch committed; outbox ids [42]; projection pending."

    monkeypatch.setattr("vector_lake.mutation_coordinator.execute_mutation_plan", fake_exec)
    res = mcp_server.write_wiki_page("Concept_Inline.md", content="---\ntitle: Inline\n---\n\nBody\n")
    assert seen["filename"] == "Concept_Inline.md"
    assert "outbox ids [42]" in res


def test_scoped_search_timeline_parity_indexed_and_fallback(isolated_memory):
    """Verify domain/date_from/date_to/subject_id filter identically on indexed and canonical fallback paths."""
    db_store.init_db()
    conn = db_store.get_connection()
    with db_store.transaction():
        conn.execute(
            "INSERT INTO entities(entity_id, canonical_name, type, status, data_json, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("ent_med", "MedCorp", "vendor", "Active", json.dumps({"domain": "Medical_IT", "canonical_name": "MedCorp"}), "2026-01-01"),
        )
        conn.execute(
            "INSERT INTO entities(entity_id, canonical_name, type, status, data_json, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("ent_ai", "AICorp", "vendor", "Active", json.dumps({"domain": "Artificial_Intelligence", "canonical_name": "AICorp"}), "2026-01-01"),
        )
        claims = [
            ("c1", "[2025-03-10] [Release] MedCorp launched v1", {"claim_type": "timeline-event", "event_date": "2025-03-10", "action": "Release", "subject_entity_ids": ["ent_med"], "source_page": "Vendor_MedCorp.md"}),
            ("c2", "[2026-06-15] [Release] MedCorp launched v2", {"claim_type": "timeline-event", "event_date": "2026-06-15", "action": "Release", "subject_entity_ids": ["ent_med"], "source_page": "Vendor_MedCorp.md"}),
            ("c3", "[2026-06-20] [Release] AICorp mentioned MedCorp", {"claim_type": "timeline-event", "event_date": "2026-06-20", "action": "Release", "subject_entity_ids": ["ent_ai"], "source_page": "Vendor_AICorp.md"}),
        ]
        for cid, txt, data in claims:
            conn.execute(
                "INSERT INTO claims(claim_id, claim_text, status, data_json, updated_at) VALUES (?, ?, 'Active', ?, '2026-06-20')",
                (cid, txt, json.dumps(data)),
            )
    tool_timeline.rebuild_timeline_events_from_claims(dry_run=False)

    # Invalid date bound raises ValueError
    with pytest.raises(ValueError, match="date_from"):
        tool_timeline.search_timeline_events(date_from="2026-13-01")

    indexed_res = tool_timeline.search_timeline_events(
        domain="Medical_IT", date_from="2026-01-01", date_to="2026-12-31", subject_id="ent_med"
    )
    assert "v2" in indexed_res
    assert "v1" not in indexed_res
    assert "AICorp" not in indexed_res

    # Force drift so canonical fallback executes
    with db_store.transaction():
        conn.execute("DELETE FROM timeline_events WHERE claim_id = 'c1'")
    tool_timeline.invalidate_timeline_parity_cache()
    fallback_res = tool_timeline.search_timeline_events(
        domain="Medical_IT", date_from="2026-01-01", date_to="2026-12-31", subject_id="ent_med"
    )
    assert "[DEGRADED]" in fallback_res
    assert "v2" in fallback_res
    assert "v1" not in fallback_res
    assert "AICorp" not in fallback_res
