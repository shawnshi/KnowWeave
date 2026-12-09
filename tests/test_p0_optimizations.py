"""Regression tests for Phase 1 (P0) performance, memory, and disk I/O optimizations.

Runnable standalone via ``python tests/test_p0_optimizations.py`` (no pytest required).
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vector_lake import (
    db_store,
    governance_store as store,
    memory_gram_index,
    memory_ram_engine,
    page_index_projection as pip,
    page_ram_engine,
    projection_registry,
    retrieval_runtime as rt,
    runtime_health,
    template_loader,
    tool_search,
    tool_timeline,
    wiki_utils,
)


@contextmanager
def _hermetic_env():
    prev_dir = os.environ.get("VECTOR_LAKE_MEMORY_DIR")
    prev_ledger = os.environ.get("VECTOR_LAKE_SEARCH_LEDGER")
    with tempfile.TemporaryDirectory(prefix="kw_p0_test_") as tmp:
        mem = Path(tmp) / "MEMORY"
        (mem / "wiki" / ".meta").mkdir(parents=True)
        (mem / "raw").mkdir(parents=True)
        os.environ["VECTOR_LAKE_MEMORY_DIR"] = str(mem)
        os.environ["VECTOR_LAKE_SEARCH_LEDGER"] = "0"
        db_store.close_connection()
        wiki_utils.reset_memory_dir_cache()
        pip.reset_catalog_cache()
        pip._invalidate_adjacency()
        memory_ram_engine.clear()
        page_ram_engine.clear()
        rt.clear_source_cache()
        tool_timeline.invalidate_timeline_parity_cache()
        try:
            yield mem
        finally:
            db_store.close_connection()
            memory_ram_engine.clear()
            page_ram_engine.clear()
            rt.clear_source_cache()
            tool_timeline.invalidate_timeline_parity_cache()
            pip.reset_catalog_cache()
            pip._invalidate_adjacency()
            if prev_dir is None:
                os.environ.pop("VECTOR_LAKE_MEMORY_DIR", None)
            else:
                os.environ["VECTOR_LAKE_MEMORY_DIR"] = prev_dir
            if prev_ledger is None:
                os.environ.pop("VECTOR_LAKE_SEARCH_LEDGER", None)
            else:
                os.environ["VECTOR_LAKE_SEARCH_LEDGER"] = prev_ledger
            wiki_utils.reset_memory_dir_cache()


def test_om_upsert_preserves_rowid_and_avoids_dirty_poison():
    with _hermetic_env():
        db_store.init_db()
        conn = db_store.get_connection()
        rec = {
            "memory_id": "mem_1",
            "memory_type": "fact",
            "memory_key": "k1",
            "text": "电子病历六级评级要求",
            "source_page": "Concept_EMR.md",
            "validity_state": "active",
            "status": "Active",
            "memory_score": 0.75,
            "ttl_days": 365.0,
            "updated_at": "2026-12-09T00:00:00+00:00",
        }
        with db_store.transaction():
            store._upsert_operational_memory_records([rec])
            conn.execute("DELETE FROM operational_memory_gram_dirty")
        rowid_before = conn.execute(
            "SELECT rowid FROM operational_memory WHERE memory_id = 'mem_1'"
        ).fetchone()[0]

        # Identical upsert -> no-op, no dirty row
        with db_store.transaction():
            store._upsert_operational_memory_records([rec])
        assert conn.execute("SELECT COUNT(*) FROM operational_memory_gram_dirty").fetchone()[0] == 0

        # Non-text bookkeeping update (validity_state / memory_score / status) -> preserves rowid, no dirty row
        rec_meta = dict(rec, validity_state="superseded", memory_score=0.12)
        with db_store.transaction():
            store._upsert_operational_memory_records([rec_meta])
        rowid_after = conn.execute(
            "SELECT rowid FROM operational_memory WHERE memory_id = 'mem_1'"
        ).fetchone()[0]
        assert rowid_after == rowid_before
        assert conn.execute("SELECT COUNT(*) FROM operational_memory_gram_dirty").fetchone()[0] == 0

        # Text change -> triggers dirty row while still preserving rowid
        rec_text = dict(rec_meta, text="电子病历七级评级新要求")
        with db_store.transaction():
            store._upsert_operational_memory_records([rec_text])
        rowid_text = conn.execute(
            "SELECT rowid FROM operational_memory WHERE memory_id = 'mem_1'"
        ).fetchone()[0]
        assert rowid_text == rowid_before
        assert conn.execute("SELECT COUNT(*) FROM operational_memory_gram_dirty").fetchone()[0] == 1


def test_cache_revisions_isolate_unrelated_writes():
    with _hermetic_env() as mem:
        db_store.init_db()
        conn = db_store.get_connection()
        idx_path = mem / "wiki" / "index.json"
        idx_path.write_text('{"nodes": {}, "weighted_edges": []}', encoding="utf-8")
        st = idx_path.stat()
        with db_store.transaction():
            node = {
                "id": "vendor_win",
                "title": "卫宁健康",
                "type": "vendor",
                "status": "Active",
                "domain": "Medical_IT",
                "topic_cluster": "his",
                "aliases": [],
            }
            conn.execute(
                "INSERT INTO page_index_nodes (node_key, node_id, title, type, status, domain, topic_cluster, node_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("Vendor_Win", "vendor_win", "卫宁健康", "vendor", "Active", "Medical_IT", "his", json.dumps(node)),
            )
            conn.execute(
                "INSERT OR REPLACE INTO page_index_state (singleton, index_mtime, index_size, node_count, edge_count, updated_at) "
                "VALUES (1, ?, ?, 1, 0, '2026-12-09T00:00:00Z')",
                (st.st_mtime, st.st_size),
            )
            conn.execute(
                "INSERT INTO entities (entity_id, canonical_name, data_json) VALUES (?, ?, ?)",
                ("Vendor_Win", "卫宁健康", json.dumps({"page_key": "Vendor_Win"})),
            )
            c1 = {
                "claim_type": "timeline-event",
                "temporal_anchor": "2026-05-01",
                "action": "Release",
                "sentiment": "positive",
                "subject_entity_ids": ["Vendor_Win"],
                "source_ids": ["Source_S1"],
            }
            conn.execute(
                "INSERT INTO claims (claim_id, claim_text, status, data_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                ("cl_1", "卫宁健康发布新产品", "active", json.dumps(c1), "2026-05-01"),
            )
        tool_timeline.rebuild_timeline_events_from_claims(dry_run=False)
        tool_timeline.invalidate_timeline_parity_cache()

        # Populate caches
        catalog = pip._SqliteCatalog()
        assert [k for k, _ in catalog.match_name_entries("关于卫宁健康")] == ["Vendor_Win"]
        assert catalog.nodes_by_key(["Vendor_Win"])["Vendor_Win"]["title"] == "卫宁健康"
        assert "卫宁健康" in tool_timeline.search_timeline_events(entity_name="卫宁健康", limit=5)
        assert tool_timeline._FP_PREFETCH_CACHE.get("event_rows") is None
        assert tool_timeline._FP_PREFETCH_CACHE.get("entity_rows") is None
        node_rev_before = db_store.get_cache_revision(conn, "page_index_nodes")
        tl_rev_before = db_store.get_cache_revision(conn, "timeline")

        # Simulate an external writer committing to an unrelated table (jobs)
        ext = sqlite3.connect(str(db_store.get_db_path()), timeout=5.0)
        try:
            ext.execute(
                "INSERT INTO jobs (job_id, task_type, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                ("job_ext_1", "ingest", "queued", "2026-12-09T00:00:00Z", "2026-12-09T00:00:00Z"),
            )
            ext.commit()
        finally:
            ext.close()

        # Cache revisions for page_index_nodes and timeline must NOT have moved
        assert db_store.get_cache_revision(conn, "page_index_nodes") == node_rev_before
        assert db_store.get_cache_revision(conn, "timeline") == tl_rev_before
        snap_before = next(iter(pip._NAME_INDEX_CACHE.values()))
        assert [k for k, _ in catalog.match_name_entries("关于卫宁健康")] == ["Vendor_Win"]
        assert next(iter(pip._NAME_INDEX_CACHE.values())) is snap_before
        assert "卫宁健康" in tool_timeline.search_timeline_events(entity_name="卫宁健康", limit=5)

        # Direct SQL mutation on page_index_nodes MUST bump revision and invalidate immediately
        with db_store.transaction():
            node2 = dict(node, id="vendor_new", title="东软集团")
            conn.execute(
                "INSERT INTO page_index_nodes (node_key, node_id, title, type, status, domain, topic_cluster, node_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("Vendor_New", "vendor_new", "东软集团", "vendor", "Active", "Medical_IT", "his", json.dumps(node2)),
            )
        assert [k for k, _ in catalog.match_name_entries("东软集团HIS")] == ["Vendor_New"]


def test_timeline_v2_ppr_positive_only_and_bin_codec():
    from vector_lake import native_core

    core, _ = native_core.load_native_core()
    if core is None:
        return
    rows = [
        ("e1", "2026-06-01", "Release", "卫宁健康发布WiNEX新版本", "Vendor_Win", "卫宁健康", "Source_1.md"),
        ("e2", "2026-05", "Observation", "东软集团中标三甲医院HIS", "Vendor_Neusoft", "东软集团", "Source_2.md"),
        ("e3", None, "Release", "未知日期发布记录", "Vendor_Other", "其他厂商", "Source_3.md"),
    ]
    idx = core.TimelineRamIndex(rows, True)
    assert idx.len() == 3
    cjk_hits = idx.query(entity_name="卫宁", limit=10)
    assert len(cjk_hits) == 1 and cjk_hits[0][3] == "Vendor_Win"
    rel_hits = idx.query(action="Release", limit=10)
    assert len(rel_hits) == 2 and rel_hits[0][0] == "2026-06-01" and rel_hits[1][0] is None
    like_hits = idx.query(entity_name="%WiNEX%", limit=10)
    assert len(like_hits) == 1 and like_hits[0][3] == "Vendor_Win"

    with tempfile.TemporaryDirectory(prefix="kw_snap_") as tmp:
        snap = Path(tmp) / "tl.bin"
        stamp = b"stamp-v2"
        idx.save_snapshot(str(snap), stamp)
        assert core.TimelineRamIndex.load_snapshot(str(snap), b"wrong-stamp") is None
        loaded = core.TimelineRamIndex.load_snapshot(str(snap), stamp)
        assert loaded is not None and loaded.len() == 3
        assert loaded.query(entity_name="东软", action="Observation", limit=5) == idx.query(
            entity_name="东软", action="Observation", limit=5
        )

    # PPR positive_only parity
    adj = {
        "A": [("B", 1.0)],
        "B": [("A", 1.0)],
        "Isolated": [("Other", 1.0)],
        "Other": [("Isolated", 1.0)],
    }
    ppr_idx = core.PprIndex(adj)
    full = core.prepared_personalized_pagerank(ppr_idx, ["A"], 0.85, 2, False)
    pos = core.prepared_personalized_pagerank(ppr_idx, ["A"], 0.85, 2, True)
    assert pos == [(k, v) for k, v in full if v > 0.0]


def test_polling_precheck_relation_links_and_Housekeeping():
    with _hermetic_env() as mem:
        db_store.init_db()
        conn = db_store.get_connection()

        # Verify read-only polling pre-check does NOT acquire BEGIN IMMEDIATE when empty
        ext = sqlite3.connect(str(db_store.get_db_path()), timeout=0.2)
        try:
            ext.execute("BEGIN IMMEDIATE")
            t0 = time.perf_counter()
            assert db_store.claim_mutation_outbox(limit=10) == []
            assert db_store.claim_pending_jobs(limit=10) == []
            assert db_store.claim_subagent_jobs(limit=10) == []
            assert (time.perf_counter() - t0) < 1.0
        finally:
            ext.rollback()
            ext.close()

        # Verify relation links triggers & orphan check
        with db_store.transaction():
            conn.execute(
                "INSERT INTO claims (claim_id, claim_text, status, data_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                (
                    "c_base",
                    "base",
                    "active",
                    json.dumps({"page_key": "Concept_Base", "claim_type": "fact"}),
                    "2026-12-09T00:00:00Z",
                ),
            )
            conn.execute(
                "INSERT INTO claims (claim_id, claim_text, status, data_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                (
                    "c_child",
                    "child",
                    "active",
                    json.dumps({"page_key": "Concept_Child", "claim_type": "fact", "supersedes": ["c_base"]}),
                    "2026-12-09T00:00:00Z",
                ),
            )
        links = conn.execute(
            "SELECT source_id, relation, target_id FROM claim_relation_links WHERE source_id = 'c_child'"
        ).fetchall()
        assert [(r[0], r[1], r[2]) for r in links] == [("c_child", "supersedes", "c_base")]
        try:
            store._validate_claim_relation_delta([], {"c_base"}, {"Concept_Base"})
            raise AssertionError("Expected orphan relation error")
        except ValueError as exc:
            assert "supersedes" in str(exc) and "c_child" in str(exc)

        # Verify wal_autocheckpoint restoration on exception inside gram rebuild
        prev_ac = conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0]
        orig_extract = memory_gram_index.extract_grams
        try:
            with db_store.transaction():
                conn.execute(
                    "INSERT INTO operational_memory (memory_id, memory_type, score, status, ttl, data_json, updated_at) "
                    "VALUES ('m_boom', 'fact', 0.5, 'Active', 365, ?, '2026-12-09T00:00:00Z')",
                    (json.dumps({"memory_id": "m_boom", "text": "测试异常恢复", "source_page": "Concept_Base.md"}),),
                )
            memory_gram_index.extract_grams = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom"))
            try:
                memory_gram_index.rebuild_memory_gram_index()
            except RuntimeError:
                pass
            assert conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == prev_ac
        finally:
            memory_gram_index.extract_grams = orig_extract

        # Verify load_config & read_template caching + mtime invalidation
        cfg_file = mem / "config.json"
        cfg_file.write_text('{"target_directories": ["notes/"]}', encoding="utf-8")
        c1 = wiki_utils.load_config(repo_root=mem)
        c1["target_directories"].append("mutated_by_caller/")
        c2 = wiki_utils.load_config(repo_root=mem)
        assert c2["target_directories"] == ["notes/"]
        st_old = cfg_file.stat()
        cfg_file.write_text('{"target_directories": ["updated/"]}', encoding="utf-8")
        os.utime(cfg_file, ns=(st_old.st_atime_ns, st_old.st_mtime_ns + 2_000_000))
        assert wiki_utils.load_config(repo_root=mem)["target_directories"] == ["updated/"]

        tpl_dir = mem / "templates"
        tpl_dir.mkdir(parents=True)
        tpl = tpl_dir / "sample.md"
        tpl.write_text("v1", encoding="utf-8")
        assert template_loader.read_template("sample.md", root=mem) == "v1"
        st_tpl = tpl.stat()
        tpl.write_text("v2-longer", encoding="utf-8")
        os.utime(tpl, ns=(st_tpl.st_atime_ns, st_tpl.st_mtime_ns + 2_000_000))
        assert template_loader.read_template("sample.md", root=mem) == "v2-longer"


def test_write_gate_and_projection_reconcile_scope():
    with _hermetic_env() as mem:
        db_store.init_db()
        idx_path = mem / "wiki" / "index.json"
        # Intentionally malformed JSON body: write_gate_only=True should only stat, not parse full index.json
        idx_path.write_text("{corrupt", encoding="utf-8")
        res = runtime_health.assess_runtime_health(write_gate_only=True)
        assert res["hard_ok"] is True

        # projection_registry.reconcile executes without error inside _COUNT_SCOPE
        rec = projection_registry.reconcile(dry_run=True)
        assert isinstance(rec, dict) and rec


if __name__ == "__main__":
    test_om_upsert_preserves_rowid_and_avoids_dirty_poison()
    print("PASS test_om_upsert_preserves_rowid_and_avoids_dirty_poison")
    test_cache_revisions_isolate_unrelated_writes()
    print("PASS test_cache_revisions_isolate_unrelated_writes")
    test_timeline_v2_ppr_positive_only_and_bin_codec()
    print("PASS test_timeline_v2_ppr_positive_only_and_bin_codec")
    test_polling_precheck_relation_links_and_Housekeeping()
    print("PASS test_polling_precheck_relation_links_and_Housekeeping")
    test_write_gate_and_projection_reconcile_scope()
    print("PASS test_write_gate_and_projection_reconcile_scope")
    print("ALL P0 OPTIMIZATION TESTS PASSED")
