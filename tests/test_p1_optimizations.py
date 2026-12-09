"""Regression tests for Phase 2 (P1) RAM bounds, read paths, and lossless ledger compaction.

Runnable standalone via ``python tests/test_p1_optimizations.py`` (no pytest required).
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import struct
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vector_lake import (
    author_facet,
    db_store,
    governance_store as store,
    ledger_retention,
    memory_gram_index,
    memory_ram_engine,
    native_core,
    page_index_projection as pip,
    page_ram_engine,
    retrieval_runtime as rt,
    tool_timeline,
    two_stage_index,
    wiki_utils,
)


@contextmanager
def _hermetic_env():
    prev_dir = os.environ.get("VECTOR_LAKE_MEMORY_DIR")
    prev_ledger = os.environ.get("VECTOR_LAKE_SEARCH_LEDGER")
    prev_reclaim = os.environ.get("VECTOR_LAKE_RECLAIM_FREE_SPACE")
    with tempfile.TemporaryDirectory(prefix="kw_p1_test_") as tmp:
        mem = Path(tmp) / "MEMORY"
        (mem / "wiki" / ".meta").mkdir(parents=True)
        (mem / "raw" / "article").mkdir(parents=True)
        os.environ["VECTOR_LAKE_MEMORY_DIR"] = str(mem)
        os.environ["VECTOR_LAKE_SEARCH_LEDGER"] = "0"
        db_store.close_connection()
        wiki_utils.reset_memory_dir_cache()
        pip.reset_catalog_cache()
        pip._invalidate_adjacency()
        memory_ram_engine.clear()
        page_ram_engine.clear()
        two_stage_index.invalidate_status_cache()
        rt.clear_source_cache()
        tool_timeline.invalidate_timeline_parity_cache()
        with author_facet._lock:
            author_facet._cache.clear()
        try:
            yield mem
        finally:
            db_store.close_connection()
            memory_ram_engine.clear()
            page_ram_engine.clear()
            two_stage_index.invalidate_status_cache()
            pip.reset_catalog_cache()
            pip._invalidate_adjacency()
            rt.clear_source_cache()
            with author_facet._lock:
                author_facet._cache.clear()
            if prev_dir is None:
                os.environ.pop("VECTOR_LAKE_MEMORY_DIR", None)
            else:
                os.environ["VECTOR_LAKE_MEMORY_DIR"] = prev_dir
            if prev_ledger is None:
                os.environ.pop("VECTOR_LAKE_SEARCH_LEDGER", None)
            else:
                os.environ["VECTOR_LAKE_SEARCH_LEDGER"] = prev_ledger
            if prev_reclaim is None:
                os.environ.pop("VECTOR_LAKE_RECLAIM_FREE_SPACE", None)
            else:
                os.environ["VECTOR_LAKE_RECLAIM_FREE_SPACE"] = prev_reclaim
            wiki_utils.reset_memory_dir_cache()


def test_page_ram_builder_v2_and_budget() -> None:
    core, _ = native_core.load_native_core()
    assert core is not None
    rows = [
        (
            "Concept_Alpha",
            "Alpha Architecture",
            "Design overview for local retrieval engine",
            "This page covers bm25 conjunction ranking and disjunction rescue path.",
            "medical_it",
            "architecture",
            False,
            True,
        ),
        (
            "Concept_Beta",
            "Beta Caching",
            "Memory budget controls",
            "Bounding resident page caches prevents uncontrolled growth on windows daemons.",
            "medical_it",
            "architecture",
            False,
            True,
        ),
        (
            "Concept_Gamma",
            "Gamma Rescue",
            "Fallback rescue test",
            "Uncommon token gamma_only_kw with alpha ranking rescue behavior.",
            "general",
            "ops",
            False,
            True,
        ),
    ]
    direct = core.PageRamIndex(rows, use_porter=False)
    builder = core.PageRamIndexBuilder(use_porter=False, max_bytes=10 * 1024 * 1024)
    assert builder.add_batch(rows[:2]) is True
    assert builder.add_batch(rows[2:]) is True
    streamed = builder.finish()

    assert streamed.doc_count() == direct.doc_count() == 3
    assert streamed.term_count() == direct.term_count()
    assert streamed.ram_bytes() > 0

    for q_terms in (["alpha", "architecture"], ["alpha", "gamma_only_kw", "nonexistent_z"]):
        assert streamed.search(q_terms, 10, True, None, None, True, 16, 1500) == direct.search(
            q_terms, 10, True, None, None, True, 16, 1500
        )

    # Tiny budget triggers False from add_batch
    tiny = core.PageRamIndexBuilder(use_porter=False, max_bytes=64)
    assert tiny.add_batch(rows) is False

    # v2 snapshot roundtrip
    with tempfile.TemporaryDirectory(prefix="kw_page_snap_") as tmp:
        snap_path = str(Path(tmp) / "page_ram_v2.bin")
        stamp = b"test_page_v2_stamp"
        streamed.save_snapshot(snap_path, stamp)
        reloaded = core.PageRamIndex.load_snapshot(snap_path, stamp)
        assert reloaded is not None
        assert reloaded.ram_bytes() == streamed.ram_bytes()
        assert reloaded.search(["alpha"], 10, True, None, None, True, 16, 1500) == streamed.search(
            ["alpha"], 10, True, None, None, True, 16, 1500
        )


def test_memory_ram_v2_resolve_scope_and_sparse() -> None:
    core, _ = native_core.load_native_core()
    assert core is not None

    docs = []
    for doc_id in range(1, 300):
        dom = "Medical_IT" if doc_id % 3 == 0 else ("Policy" if doc_id % 3 == 1 else "General")
        clu = "his" if doc_id % 2 == 0 else "emr"
        payload = json.dumps(
            {
                "confidence": 0.9,
                "authority_score": 0.8,
                "base_importance_score": 0.7,
                "updated_at": "2026-12-01T00:00:00+00:00",
                "validity": "active",
                "source_page": f"Concept_{doc_id}",
            }
        ).encode("utf-8")
        docs.append((doc_id, f"mem_{doc_id}", "preference", dom, clu, 100.0 + doc_id, payload))

    # Sparse posting for a rare bigram 'zx' on doc 12 and 15
    blob_zx = b"".join(struct.pack("<I", d << 4 | 2) for d in (12, 3))  # docs 12 and 15 (delta: 12, +3)
    builder = core.MemoryRamIndexBuilder(320, 64 * 1024 * 1024, [])
    assert builder.add_grams([("zx", blob_zx)]) is True
    assert builder.add_raw_docs(docs) is True
    idx = builder.finish()
    assert idx.ram_bytes() > 0

    # O(1) resolve_scope handles duplicate/case aliases without double counting
    dom_ids, clu_id, empty, count_single = idx.resolve_scope(["medical_it"], None)
    _, _, _, count_dup = idx.resolve_scope(["Medical_IT", "medical_it", "MEDICAL_IT"], None)
    assert not empty
    assert count_dup == count_single > 0
    assert dom_ids == sorted(set(dom_ids))

    _, _, _, count_scoped = idx.resolve_scope(["Medical_IT", "Policy"], "his")
    expected_scoped = sum(1 for d in range(1, 300) if (d % 3 in (0, 1)) and (d % 2 == 0))
    assert count_scoped == expected_scoped

    # Compare sparse search_windows vs Snapshot reloaded from v2 disk file
    with tempfile.TemporaryDirectory(prefix="kw_mem_snap_") as tmp:
        snap_path = str(Path(tmp) / "memory_ram_v2.bin")
        stamp = b"test_mem_v2_stamp"
        idx.save_snapshot(snap_path, stamp)
        reloaded = core.MemoryRamIndex.load_snapshot(snap_path, stamp)
        assert reloaded is not None
        assert reloaded.ram_bytes() > 0
        assert abs(reloaded.ram_bytes() - idx.ram_bytes()) < 4096
        r1 = idx.search_windows(["zx"], [], ["zx"], 299, dom_ids, None, [(5, True, None)], 1_800_000_000_000_000, 0.1)
        r2 = reloaded.search_windows(["zx"], [], ["zx"], 299, dom_ids, None, [(5, True, None)], 1_800_000_000_000_000, 0.1)
        assert r1 == r2
        assert len(r1[2][0]) > 0


def test_python_cache_bounds_and_adjacency() -> None:
    with _hermetic_env():
        db_store.init_db()
        conn = db_store.get_connection()
        with db_store.transaction():
            for i in range(6):
                nk = f"Concept_Bound_{i}"
                conn.execute(
                    "INSERT INTO wiki_search_index (node_key, title, summary, text) VALUES (?, ?, ?, ?)",
                    (nk, f"Title {i}", "Summary", f"Unique token boundkw{i} in page body."),
                )
                conn.execute(
                    "INSERT INTO page_index_nodes (node_key, node_json, domain, topic_cluster, status) "
                    "VALUES (?, ?, 'General', 'ops', 'active')",
                    (nk, json.dumps({"title": f"Title {i}", "pad": "x" * 2048})),
                )
            conn.execute(
                "INSERT INTO page_index_edges (sequence, source_key, target_key, weight) "
                "VALUES (1, 'Concept_Bound_0', 'Concept_Bound_1', 1.0)"
            )

        # Adjacency has no duplicate "data" dict
        assert "data" not in pip._adjacency
        ro = pip.adjacency_readonly()
        mut = pip.adjacency()
        assert "data" not in pip._adjacency
        assert pip._adjacency["frozen"] is ro
        assert "Concept_Bound_1" in dict(ro["Concept_Bound_0"])
        assert isinstance(mut["Concept_Bound_0"], list)

        # _NODE_JSON_CACHE enforces byte cap
        prev_max = pip._NODE_JSON_MAX_BYTES
        try:
            pip._NODE_JSON_MAX_BYTES = 4500
            pip.reset_catalog_cache()
            pip.nodes_by_key([f"Concept_Bound_{i}" for i in range(6)])
            assert pip._NODE_JSON_CACHE_BYTES <= 4500
            assert len(pip._NODE_JSON_CACHE) <= 2
        finally:
            pip._NODE_JSON_MAX_BYTES = prev_max
            pip.reset_catalog_cache()

        # page_ram_engine streaming build + budget enforcement
        hits = page_ram_engine.search_pages(conn, ["boundkw2"], limit=5)
        assert hits is not None and hits[0]["node_key"] == "Concept_Bound_2"

        prev_page_max = page_ram_engine.DEFAULT_PAGE_RAM_MAX_BYTES
        try:
            page_ram_engine.clear()
            page_ram_engine.DEFAULT_PAGE_RAM_MAX_BYTES = 64
            assert page_ram_engine._acquire_page_index(conn) is None
        finally:
            page_ram_engine.DEFAULT_PAGE_RAM_MAX_BYTES = prev_page_max
            page_ram_engine.clear()

        # memory_ram_engine byte caps for long_term_cache & payload_cache
        snap = memory_ram_engine._RamSnapshot(
            db_identity=("t",),
            stamp=("s",),
            purpose_key=(),
            index=None,
            long_term_cache=memory_ram_engine.OrderedDict(),
            payload_cache=memory_ram_engine.OrderedDict(),
        )
        assert hasattr(snap, "long_term_cache_bytes") and hasattr(snap, "payload_cache_bytes")
        with memory_ram_engine._LOCK:
            prev_lt_max = memory_ram_engine.LONG_TERM_CACHE_MAX_BYTES
            try:
                memory_ram_engine.LONG_TERM_CACHE_MAX_BYTES = 300
                for i in range(10):
                    p = [(d, 1) for d in range(8)]
                    eb = memory_ram_engine._long_term_entry_bytes(f"term_{i}", p)
                    snap.long_term_cache[f"term_{i}"] = p
                    snap.long_term_cache_bytes += eb
                    while snap.long_term_cache_bytes > memory_ram_engine.LONG_TERM_CACHE_MAX_BYTES:
                        k, v = snap.long_term_cache.popitem(last=False)
                        snap.long_term_cache_bytes -= memory_ram_engine._long_term_entry_bytes(k, v)
                assert snap.long_term_cache_bytes <= 300
            finally:
                memory_ram_engine.LONG_TERM_CACHE_MAX_BYTES = prev_lt_max


def test_two_stage_status_cache_and_invalidation() -> None:
    with _hermetic_env():
        db_store.init_db()
        conn = db_store.get_connection()
        dim = 3072
        blob = struct.pack(f"<{dim}f", *([1.0 / (dim ** 0.5)] * dim))
        with db_store.transaction():
            conn.execute(
                "INSERT OR REPLACE INTO vec_embedding_projection (id, model, dimension, written_at) "
                "VALUES (1, 'test-emb', ?, '2026-12-01T00:00:00+00:00')",
                (dim,),
            )
            conn.execute("INSERT INTO vec_embeddings (page_key, embedding) VALUES (?, ?)", ("Concept_One", blob))
            two_stage_index.build(conn)

        s1 = two_stage_index.status(conn)
        assert s1 is not None and s1["row_count"] == 1
        # Second call hits _STATUS_CACHE without SQL query
        s2 = two_stage_index.status(conn)
        assert s2 == s1

        # Direct SQL drift invalidates cache via (dv, tc, sv)
        with db_store.transaction():
            conn.execute(f"UPDATE {two_stage_index.FLOAT_TABLE} SET page_key = 'Concept_Drift'")
        assert two_stage_index.status(conn) is None

        # Fix & rebuild, then change projection -> invalidates immediately
        with db_store.transaction():
            two_stage_index.build(conn)
        assert two_stage_index.status(conn) is not None
        db_store.record_embedding_projection("other-emb", dim)
        assert two_stage_index.status(conn) is None


def test_author_facet_index_and_narrowed_invalidation() -> None:
    with _hermetic_env() as mem:
        db_store.init_db()
        conn = db_store.get_connection()
        indexes = db_store._index_names(conn)
        assert "idx_jobs_author_facet" in indexes

        with db_store.transaction():
            conn.execute(
                "INSERT INTO jobs (job_id, task_type, payload, status, created_at, updated_at, completed_at) "
                "VALUES (?, 'ingest', ?, 'finalized', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00')",
                ("j_auth_1", json.dumps({"filepath": str(mem / "raw" / "article" / "a1.md"), "canonical_name": "Concept_A1"})),
            )
        keys1 = author_facet.author_page_keys(refresh=True)
        assert "Concept_A1" in keys1

        # Unrelated non-ingest / queued job must NOT bust cache key
        called = {"n": 0}
        orig = author_facet._latest_canonical_names
        def spy(prefixes):
            called["n"] += 1
            return orig(prefixes)
        author_facet._latest_canonical_names = spy
        try:
            with db_store.transaction():
                conn.execute(
                    "INSERT INTO jobs (job_id, task_type, payload, status, created_at, updated_at) "
                    "VALUES (?, 'maintenance', '{}', 'queued', '2026-12-02T00:00:00+00:00', '2026-12-02T00:00:00+00:00')",
                    ("j_maint_1",),
                )
            keys2 = author_facet.author_page_keys()
            assert keys2 == keys1
            assert called["n"] == 0

            # Finalized ingest job MUST invalidate and include new page
            with db_store.transaction():
                conn.execute(
                    "INSERT INTO jobs (job_id, task_type, payload, status, created_at, updated_at, completed_at) "
                    "VALUES (?, 'ingest', ?, 'finalized', '2026-12-03T00:00:00+00:00', '2026-12-03T00:00:00+00:00', '2026-12-03T00:00:00+00:00')",
                    ("j_auth_2", json.dumps({"filepath": str(mem / "raw" / "article" / "a2.md"), "canonical_name": "Concept_A2"})),
                )
            keys3 = author_facet.author_page_keys()
            assert "Concept_A2" in keys3 and called["n"] == 1
        finally:
            author_facet._latest_canonical_names = orig


def test_ledger_retention_and_auto_vacuum() -> None:
    with _hermetic_env() as mem:
        db_store.init_db()
        conn = db_store.get_connection()

        # 1. Pure helpers do not mutate input and skip pending change sets
        pending_cs = {
            "change_set_id": "cs_pend",
            "idempotency_key": "k_pend",
            "status": "pending",
            "proposed_claims": [{"claim_id": "c1", "claim_text": "hello"}],
        }
        out_p, ch_p = ledger_retention.compact_change_set_payload(pending_cs)
        assert ch_p is False and out_p is pending_cs

        pub_cs = {
            "change_set_id": "cs_pub",
            "idempotency_key": "k_pub",
            "status": "published",
            "affected_ids": ["c1"],
            "affected_pages": ["Concept_X.md"],
            "proposed_entities": [{"entity_id": "e1"}],
            "proposed_claims": [{"claim_id": "c1", "claim_text": "hello " * 100}],
            "proposed_evidence": [],
        }
        out_c, ch_c = ledger_retention.compact_change_set_payload(pub_cs)
        assert ch_c is True
        assert "proposed_claims" in pub_cs  # input unmutated
        assert "proposed_claims" not in out_c
        assert out_c["status"] == "published"
        assert out_c["idempotency_key"] == "k_pub"
        assert out_c["affected_ids"] == ["c1"]
        assert out_c["manifest_version"] == 2
        assert out_c["payload"]["record_counts"]["proposed_claims"] == 1

        # 2. Terminal job payload compaction preserves audit/provenance keys
        job_payload = {
            "filepath": str(mem / "raw" / "article" / "src.md"),
            "canonical_name": "Concept_X",
            "hash": "abc123",
            "source_hash": "def456",
            "controlled_recompile": {"sha256": "deadbeef"},
            "instructions": "Huge instructions " * 500,
            "integration_candidates": [{"page": "A", "summary": "s" * 500}],
        }
        out_j, ch_j = ledger_retention.compact_terminal_job_payload(job_payload)
        assert ch_j is True
        assert "instructions" in job_payload  # unmutated
        assert "instructions" not in out_j and "integration_candidates" not in out_j
        for keep in ("filepath", "canonical_name", "hash", "source_hash", "controlled_recompile"):
            assert out_j[keep] == job_payload[keep]
        assert "instructions" in out_j["_compacted_keys"]

        # 3. DB prune_ledger_bloat + write-path record_prepared_change_sets + terminal job update
        with db_store.transaction():
            conn.execute(
                "INSERT INTO change_sets (change_set_id, data_json, updated_at) VALUES (?, ?, '2026-12-01T00:00:00Z')",
                ("cs_pub", json.dumps(pub_cs)),
            )
            conn.execute(
                "INSERT INTO change_sets (change_set_id, data_json, updated_at) VALUES (?, ?, '2026-12-01T00:00:00Z')",
                ("cs_pend", json.dumps(pending_cs)),
            )
            conn.execute(
                "INSERT INTO jobs (job_id, task_type, payload, status, created_at, updated_at) "
                "VALUES ('j_term', 'ingest', ?, 'finalized', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
                (json.dumps(job_payload),),
            )
            conn.execute(
                "INSERT INTO jobs (job_id, task_type, payload, status, created_at, updated_at) "
                "VALUES ('j_active', 'ingest', ?, 'queued', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
                (json.dumps(job_payload),),
            )

        dry = ledger_retention.prune_ledger_bloat(conn, dry_run=True)
        assert dry["applied"] is False
        assert dry["compactable_change_sets"] == 1
        assert dry["compactable_jobs"] == 1

        res = ledger_retention.prune_ledger_bloat(conn, dry_run=False, batch_size=1)
        assert res["applied"] is True
        assert res["change_sets_compacted"] == 1
        assert res["jobs_compacted"] == 1

        # Generated virtual columns still resolve identically; pending change_set untouched
        row_pub = conn.execute("SELECT f_status, f_idempotency_key, data_json FROM change_sets WHERE change_set_id='cs_pub'").fetchone()
        assert row_pub["f_status"] == "published" and row_pub["f_idempotency_key"] == "k_pub"
        row_pend = conn.execute("SELECT data_json FROM change_sets WHERE change_set_id='cs_pend'").fetchone()
        assert "proposed_claims" in row_pend["data_json"]
        row_active = conn.execute("SELECT payload FROM jobs WHERE job_id='j_active'").fetchone()
        assert "instructions" in row_active["payload"]

        # author_facet still reads canonical_name & filepath cleanly from compacted job
        keys = author_facet.author_page_keys(refresh=True)
        assert "Concept_X" in keys

        # record_prepared_change_sets compacts published on write without mutating input
        cs_new = dict(pub_cs, change_set_id="cs_pub2", idempotency_key="k_pub2")
        assert store.record_prepared_change_sets([cs_new]) == 1
        assert "proposed_claims" in cs_new
        stored_new = json.loads(
            conn.execute("SELECT data_json FROM change_sets WHERE change_set_id='cs_pub2'").fetchone()[0]
        )
        assert "proposed_claims" not in stored_new

        # update_job_status to completed compacts payload on transition
        assert db_store.update_job_status("j_active", "completed") is True
        after_active = json.loads(conn.execute("SELECT payload FROM jobs WHERE job_id='j_active'").fetchone()[0])
        assert "instructions" not in after_active and after_active["canonical_name"] == "Concept_X"

        # 4. auto_vacuum = INCREMENTAL enabled via reclaim_free_space + mmap_size restored
        with db_store.transaction():
            conn.execute("CREATE TABLE IF NOT EXISTS _bloat_pad (id INTEGER PRIMARY KEY, body TEXT)")
            conn.executemany(
                "INSERT INTO _bloat_pad (body) VALUES (?)",
                [("z" * 4000,) for _ in range(128)],
            )
        with db_store.transaction():
            conn.execute("DROP TABLE _bloat_pad")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA mmap_size = 67108864")
        phys_before = db_store.get_db_path().stat().st_size

        os.environ["VECTOR_LAKE_RECLAIM_FREE_SPACE"] = "1"
        rec = db_store.reclaim_free_space(conn, min_free_mb=0.0, allow=True, dry_run=False)
        assert rec["vacuumed"] is True
        assert int(conn.execute("PRAGMA auto_vacuum").fetchone()[0]) == 2
        assert db_store.get_db_path().stat().st_size < phys_before
        assert int(conn.execute("PRAGMA mmap_size").fetchone()[0]) == 67108864

        # Create some freelist pages and test incremental_vacuum
        with db_store.transaction():
            conn.execute("CREATE TEMP TABLE IF NOT EXISTS _noop_marker (id INT)")  # no-op check
            conn.execute("DELETE FROM jobs")
        inc = db_store.incremental_vacuum(conn, pages=64)
        assert inc["auto_vacuum"] == 2


def main() -> int:
    tests = [
        test_page_ram_builder_v2_and_budget,
        test_memory_ram_v2_resolve_scope_and_sparse,
        test_python_cache_bounds_and_adjacency,
        test_two_stage_status_cache_and_invalidation,
        test_author_facet_index_and_narrowed_invalidation,
        test_ledger_retention_and_auto_vacuum,
    ]
    for fn in tests:
        fn()
        print(f"PASS: {fn.__name__}")
    print("ALL P1 OPTIMIZATION TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
