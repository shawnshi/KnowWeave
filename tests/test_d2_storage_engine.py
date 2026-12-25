"""D2 verification tests: VLK3 64-bit codec, mutable delta MemoryRamIndex, CompactVectorIndex (SQ8+bits),
change_log(commit_seq), incremental edge diffing, hot-JSON offload, and storage compactor.
"""

from __future__ import annotations

import json
import struct
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from vector_lake import (
    db_store,
    governance_store,
    indexer,
    memory_gram_index,
    memory_ram_engine,
    mutation_coordinator,
    native_core,
    page_index_projection,
    storage_compactor,
    two_stage_index,
    vector_ram_engine,
)


def _norm_vec_bytes(arr: np.ndarray) -> bytes:
    v = arr.astype(np.float32)
    n = float(np.linalg.norm(v))
    if n > 0:
        v = v / n
    return v.tobytes()


def test_vlk3_codec_and_compact_vector_snapshot_roundtrip(tmp_path):
    core, _ = native_core.load_native_core()
    assert core is not None
    assert core.version() == "0.2.15"

    dim = 128
    rng = np.random.default_rng(7)
    builder = core.CompactVectorIndexBuilder(dim, 8 * 1024 * 1024)
    rows = [
        (f"Concept_V{i}", _norm_vec_bytes(rng.standard_normal(dim)), "medical_it", "ai", False)
        for i in range(40)
    ]
    assert builder.add_batch(rows)
    idx = builder.finish()
    assert len(idx) == 40
    assert idx.dim() == dim

    snap = tmp_path / "vec_v3.bin"
    stamp = b"test_vec_stamp"
    idx.save_snapshot(str(snap), stamp)
    raw = snap.read_bytes()
    assert raw[:4] == b"VLK3"

    # Reject legacy VLK2/VLKB and corrupted checksum
    for magic in (b"VLK2", b"VLKB"):
        snap.write_bytes(magic + raw[4:])
        assert core.CompactVectorIndex.load_snapshot(str(snap), stamp) is None
    corrupted = bytearray(raw)
    corrupted[-10] ^= 0xFF
    snap.write_bytes(bytes(corrupted))
    assert core.CompactVectorIndex.load_snapshot(str(snap), stamp) is None

    snap.write_bytes(raw)
    loaded = core.CompactVectorIndex.load_snapshot(str(snap), stamp)
    assert loaded is not None and len(loaded) == 40
    q = _norm_vec_bytes(rng.standard_normal(dim))
    assert loaded.search(q, 5, 32) == idx.search(q, 5, 32)


def test_compact_vector_index_accuracy_savings_and_scope_prefilter():
    core, _ = native_core.load_native_core()
    assert core is not None

    dim = 3072
    n = 1000
    rng = np.random.default_rng(42)
    mat = rng.standard_normal((n, dim)).astype(np.float32)
    mat /= np.linalg.norm(mat, axis=1, keepdims=True)

    builder = core.CompactVectorIndexBuilder(dim, 32 * 1024 * 1024)
    domains = ["medical_it", "policy_and_governance", "artificial_intelligence"]
    rows = []
    for i in range(n):
        dom = domains[i % 3]
        hist = (i % 10 == 0)
        rows.append((f"Node_{i:04d}", mat[i].tobytes(), dom, f"c{i % 2}", hist))
    assert builder.add_batch(rows)
    idx = builder.finish()

    # Memory savings: float32 for 1000x3072 is ~11.72 MiB; SQ8+bits must be < 4.5 MiB
    f32_bytes = n * dim * 4
    assert idx.ram_bytes() < 4.5 * 1024 * 1024, f"too large: {idx.ram_bytes()}"
    assert f32_bytes / idx.ram_bytes() > 2.8

    # Recall@10 across 10 planted near-neighbor queries
    hits = 0
    total = 0
    for q_idx in range(10):
        q = mat[q_idx] + rng.normal(0, 0.05, size=dim).astype(np.float32)
        q /= np.linalg.norm(q)
        dists = np.linalg.norm(mat - q, axis=1)
        exact_top10 = {f"Node_{i:04d}" for i in np.argsort(dists)[:10]}
        got = idx.search(q.tobytes(), 10, 384, None, None, True)
        got_keys = {k for k, _ in got}
        hits += len(exact_top10 & got_keys)
        total += 10
    recall = hits / total
    assert recall >= 0.90, f"Compact SQ8 recall@10 too low: {recall:.3f}"

    # Strict domain & history pre-filtering
    scoped = idx.search(mat[0].tobytes(), 15, 64, ["medical_it"], None, False)
    assert scoped
    for key, _ in scoped:
        num = int(key.split("_")[1])
        assert num % 3 == 0, f"domain leak: {key}"
        assert num % 10 != 0, f"history leak: {key}"


def test_compact_vector_mode_integrated_with_two_stage_index(isolated_memory, monkeypatch):
    db_store.init_db()
    vector_ram_engine.clear()
    two_stage_index.invalidate_status_cache()
    conn = db_store.get_connection()
    dim = 3072
    rng = np.random.default_rng(123)
    with db_store.transaction():
        conn.execute(
            "INSERT OR REPLACE INTO vec_embedding_projection (id, model, dimension, written_at) "
            "VALUES (1, 'test-emb', ?, '2026-12-01T00:00:00+00:00')",
            (dim,),
        )
        vecs = []
        for i in range(25):
            v = rng.standard_normal(dim).astype(np.float32)
            v /= np.linalg.norm(v)
            vecs.append(v)
            pk = f"Concept_V{i:02d}"
            conn.execute("INSERT INTO vec_embeddings (page_key, embedding) VALUES (?, ?)", (pk, v.tobytes()))
            conn.execute(
                "INSERT INTO page_index_nodes (node_key, node_json, domain, topic_cluster, status) "
                "VALUES (?, ?, 'Medical_IT', 'ops', 'active')",
                (pk, json.dumps({"title": pk})),
            )
        two_stage_index.build(conn, shortlist=16)

    monkeypatch.setenv("VECTOR_LAKE_VECTOR_INDEX", "compact")
    state = two_stage_index.status(conn)
    assert state is not None
    got = two_stage_index.search(conn, vecs[3].tobytes(), 5, state=state)
    assert got and got[0][0] == "Concept_V03"
    assert vector_ram_engine.status()["active"] is True


def test_mutable_delta_memory_ram_exact_parity(isolated_memory, monkeypatch):
    """After mutating/inserting/deleting rows with dirty>0 (no gram rebuild), RAM delta stays active and exact."""
    db_store.init_db()
    memory_ram_engine.clear()
    conn = db_store.get_connection()
    now_iso = datetime.now(timezone.utc).isoformat()
    base_items = [
        ("m1", "fact", "alpha_k", "alpha hospital deployment guide", "Medical_IT", "ops", "Active"),
        ("m2", "fact", "beta_k", "beta oldterm legacy note", "Medical_IT", "ops", "Active"),
        ("m3", "fact", "gamma_k", "gamma deleteterm obsolete entry", "Medical_IT", "ops", "Active"),
        ("m4", "preference", "pref_k", "prefer concise reports", "Medical_IT", "ui", "Active"),
    ]
    with db_store.transaction():
        for mid, mt, mk, txt, dom, clu, st in base_items:
            payload = {
                "memory_id": mid,
                "memory_type": mt,
                "memory_key": mk,
                "text": txt,
                "domain": dom,
                "topic_cluster": clu,
                "status": st,
                "validity_state": "active",
                "confidence_score": 0.9,
                "authority_score": 0.8,
                "importance_score": 0.7,
                "updated_at": now_iso,
                "memory_score": 0.75,
            }
            conn.execute(
                "INSERT INTO operational_memory (memory_id, memory_type, score, data_json, updated_at, status) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (mid, mt, 0.75, json.dumps(payload), now_iso, st),
            )
    memory_gram_index.rebuild_memory_gram_index(dry_run=False)

    # Warm the clean snapshot
    monkeypatch.setenv("VECTOR_LAKE_MEMORY_RAM_MAX_DELTA_DOCS", "50")
    warm = memory_ram_engine.search_memory_ram(conn, ["alpha"], [(5, False, None)], domain="Medical_IT")
    assert warm is not None and [r["memory_id"] for r in warm[0]] == ["m1"]

    # Mutate m2 (drop oldterm -> add newdelta), delete m3 (drop deleteterm), insert m5 (newdelta)
    # WITHOUT rebuilding the gram index!
    with db_store.transaction():
        new_m2 = {
            "memory_id": "m2", "memory_type": "fact", "memory_key": "beta_k",
            "text": "beta newdelta updated note", "domain": "Medical_IT", "topic_cluster": "ops",
            "status": "Active", "validity_state": "active", "confidence_score": 0.9,
            "authority_score": 0.8, "importance_score": 0.7, "updated_at": now_iso, "memory_score": 0.75,
        }
        conn.execute("UPDATE operational_memory SET data_json = ? WHERE memory_id = 'm2'", (json.dumps(new_m2),))
        conn.execute("DELETE FROM operational_memory WHERE memory_id = 'm3'")
        new_m5 = {
            "memory_id": "m5", "memory_type": "decision", "memory_key": "dec_k",
            "text": "decision newdelta approved rollout", "domain": "Medical_IT", "topic_cluster": "ops",
            "status": "Active", "validity_state": "active", "confidence_score": 0.95,
            "authority_score": 0.9, "importance_score": 0.8, "updated_at": now_iso, "memory_score": 0.85,
        }
        conn.execute(
            "INSERT INTO operational_memory (memory_id, memory_type, score, data_json, updated_at, status) "
            "VALUES ('m5', 'decision', 0.85, ?, ?, 'Active')",
            (json.dumps(new_m5), now_iso),
        )

    # Gram index now has live dirty rows; RAM delta MUST stay active and suppress stale text!
    _, live_dirty, _ = memory_gram_index.dirty_breakdown()
    assert live_dirty > 0

    stale_old = memory_ram_engine.search_memory_ram(conn, ["oldterm"], [(5, False, None)], domain="Medical_IT")
    assert stale_old is not None and stale_old[0] == [], f"stale updated text leaked: {stale_old}"

    stale_del = memory_ram_engine.search_memory_ram(conn, ["deleteterm"], [(5, False, None)], domain="Medical_IT")
    assert stale_del is not None and stale_del[0] == [], f"deleted text leaked: {stale_del}"

    fresh = memory_ram_engine.search_memory_ram(conn, ["newdelta"], [(5, False, None)], domain="Medical_IT")
    assert fresh is not None
    assert {r["memory_id"] for r in fresh[0]} == {"m2", "m5"}
    # Higher-scored decision m5 ranks before m2
    assert fresh[0][0]["memory_id"] == "m5"


def test_change_log_incremental_edge_diff_and_hot_json_offload(isolated_memory, monkeypatch):
    db_store.init_db()
    conn = db_store.get_connection()

    # 1. Incremental edge diffing updates only modified sequences
    idx_data = {
        "nodes": {
            "Concept_A": {"title": "A", "type": "concept", "domain": "General", "status": "active"},
            "Concept_B": {"title": "B", "type": "concept", "domain": "General", "status": "active"},
            "Concept_C": {"title": "C", "type": "concept", "domain": "General", "status": "active"},
        },
        "weighted_edges": [
            {"source": "Concept_A", "target": "Concept_B", "weight": 2.0},
            {"source": "Concept_A", "target": "Concept_C", "weight": 3.0},
            {"source": "Concept_B", "target": "Concept_C", "weight": 4.0},
        ],
    }
    r1 = page_index_projection.refresh_page_index_projection(idx_data, _expected_stamp=(1.0, 100))
    assert r1["edges_rewritten"] is True and r1["edges_changed"] == 3

    idx_data["weighted_edges"][1]["weight"] = 9.5
    r2 = page_index_projection.refresh_page_index_projection(idx_data, _expected_stamp=(2.0, 100))
    assert r2["edges_rewritten"] is True and r2["edges_changed"] == 1
    row = conn.execute("SELECT weight FROM page_index_edges WHERE sequence = 1").fetchone()
    assert float(row[0]) == pytest.approx(9.5)

    # 2. Monotonic change_log populated by append_change_log and mutation_coordinator
    seq0 = db_store.latest_commit_seq(conn, "wiki")
    with db_store.transaction():
        s1 = db_store.append_change_log(conn, "wiki", "Concept_A", "upsert", "h1")
        s2 = db_store.append_change_log(conn, "wiki", "Concept_B", "delete", "h2")
    assert s2 > s1 > seq0
    assert db_store.latest_commit_seq(conn, "wiki") == s2

    # 3. VECTOR_LAKE_HOT_JSON_EXPORT=0 updates SQLite without writing index.json
    index_path = isolated_memory / "wiki" / "index.json"
    assert not index_path.exists()
    monkeypatch.setenv("VECTOR_LAKE_HOT_JSON_EXPORT", "0")
    with db_store.transaction():
        conn.execute(
            "INSERT OR REPLACE INTO entities (entity_id, canonical_name, type, status, data_json, updated_at) "
            "VALUES ('ent_offload', 'Offload', 'concept', 'active', ?, '2026-12-01')",
            (json.dumps({
                "id": "ent_offload",
                "page_key": "Concept_Offload",
                "title": "Offload",
                "type": "concept",
                "domain": "General",
                "status": "active",
                "raw_text": "Hot JSON offload test body.",
            }),),
        )
    indexer.update_index_items(["Concept_Offload.md"])
    assert not index_path.exists(), "hot-JSON offload must not write index.json"
    assert conn.execute("SELECT 1 FROM page_index_nodes WHERE node_key = 'Concept_Offload'").fetchone() is not None

    # Explicit export_graph_snapshots materializes index.json on demand
    exp = indexer.export_graph_snapshots()
    assert exp["ok"] is True and Path(exp["index_path"]).is_file()


def test_storage_compactor_dry_run_and_apply_with_backup(isolated_memory):
    db_store.init_db()
    conn = db_store.get_connection()
    old_ts = (datetime.now(timezone.utc) - timedelta(days=60)).isoformat()
    with db_store.transaction():
        # Lowercase active memory
        conn.execute(
            "INSERT INTO operational_memory (memory_id, memory_type, score, data_json, updated_at, status) "
            "VALUES ('m_lc', 'fact', 0.5, ?, ?, 'active')",
            (json.dumps({"memory_id": "m_lc", "status": "active", "text": "x"}), old_ts),
        )
        # Old completed outbox with bulky payload
        conn.execute(
            "INSERT INTO mutation_outbox (filename, mutation_type, status, created_at, completed_at, payload_text) "
            "VALUES ('Concept_Old.md', 'update', 'completed', ?, ?, ?)",
            (old_ts, old_ts, "B" * 65536),
        )
        # Terminal governance row
        conn.execute(
            "INSERT INTO governance_queue (item_id, data_json, updated_at) VALUES (?, ?, ?)",
            ("gov_done", json.dumps({"status": "resolved", "type": "merge"}), old_ts),
        )

    dry = storage_compactor.compact_storage(dry_run=True, prune_outbox_days=30, vacuum=True)
    assert dry["dry_run"] is True
    assert dry["before"]["lowercase_active_memory_rows"] == 1
    assert dry["before"]["prunable_outbox_rows"] == 1
    assert dry["before"]["terminal_governance_rows"] == 1
    # Verify zero mutations on dry-run
    assert conn.execute("SELECT status FROM operational_memory WHERE memory_id = 'm_lc'").fetchone()[0] == "active"

    res = storage_compactor.compact_storage(dry_run=False, prune_outbox_days=30, vacuum=True)
    assert res["dry_run"] is False
    assert res["backup_path"] and Path(res["backup_path"]).is_file()
    assert res["actions"]["normalized_memory_status_rows"] == 1
    assert res["actions"]["pruned_outbox_payload_rows"] == 1
    assert res["actions"]["archived_governance_rows"] == 1
    assert res["actions"]["vacuumed"] is True

    assert conn.execute("SELECT status FROM operational_memory WHERE memory_id = 'm_lc'").fetchone()[0] == "Active"
    assert conn.execute("SELECT payload_text FROM mutation_outbox WHERE filename = 'Concept_Old.md'").fetchone()[0] is None
    assert conn.execute("SELECT COUNT(*) FROM governance_queue_archive").fetchone()[0] == 1
