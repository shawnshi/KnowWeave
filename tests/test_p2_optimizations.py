"""Regression tests for Phase 3 (P2) fast codec/checksum, lazy MCP/tools loading, async search_ledger, and RAM direct score.

Runnable standalone via ``python tests/test_p2_optimizations.py`` (no pytest required).
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vector_lake import (
    db_store,
    ledger_retention,
    native_core,
    ram_candidate_index,
    search_ledger,
    tools,
    two_stage_index,
    wiki_utils,
)


@contextmanager
def _hermetic_env():
    prev_dir = os.environ.get("VECTOR_LAKE_MEMORY_DIR")
    prev_ledger = os.environ.get("VECTOR_LAKE_SEARCH_LEDGER")
    prev_async = os.environ.get("VECTOR_LAKE_SEARCH_LEDGER_ASYNC")
    prev_direct = os.environ.get("VECTOR_LAKE_RAM_DIRECT_SCORE")
    prev_vindex = os.environ.get("VECTOR_LAKE_VECTOR_INDEX")
    with tempfile.TemporaryDirectory(prefix="kw_p2_test_") as tmp:
        mem = Path(tmp) / "MEMORY"
        (mem / "wiki" / ".meta").mkdir(parents=True)
        (mem / "raw").mkdir(parents=True)
        os.environ["VECTOR_LAKE_MEMORY_DIR"] = str(mem)
        os.environ["VECTOR_LAKE_SEARCH_LEDGER"] = "0"
        os.environ["VECTOR_LAKE_SEARCH_LEDGER_ASYNC"] = "0"
        db_store.close_connection()
        wiki_utils.reset_memory_dir_cache()
        two_stage_index.invalidate_status_cache()
        ram_candidate_index.clear()
        try:
            yield mem
        finally:
            search_ledger.flush()
            db_store.close_connection()
            two_stage_index.invalidate_status_cache()
            ram_candidate_index.clear()
            for key, val in (
                ("VECTOR_LAKE_MEMORY_DIR", prev_dir),
                ("VECTOR_LAKE_SEARCH_LEDGER", prev_ledger),
                ("VECTOR_LAKE_SEARCH_LEDGER_ASYNC", prev_async),
                ("VECTOR_LAKE_RAM_DIRECT_SCORE", prev_direct),
                ("VECTOR_LAKE_VECTOR_INDEX", prev_vindex),
            ):
                if val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = val
            wiki_utils.reset_memory_dir_cache()


def _verify_vlk2_file(snap_path: Path, loader_fn, stamp: bytes) -> None:
    raw = snap_path.read_bytes()
    assert raw[:4] == b"VLK3", f"expected VLK3 header, got {raw[:4]!r}"

    # Bit-flip inside payload must fail checksum
    corrupted = bytearray(raw)
    corrupted[len(raw) - 12] ^= 0x55
    snap_path.write_bytes(bytes(corrupted))
    assert loader_fn(str(snap_path), stamp) is None

    # Legacy VLKB and VLK2 magics must be rejected
    for bad_magic in (b"VLKB", b"VLK2"):
        legacy = bad_magic + raw[4:]
        snap_path.write_bytes(legacy)
        assert loader_fn(str(snap_path), stamp) is None

    # Restored file loads cleanly
    snap_path.write_bytes(raw)
    assert loader_fn(str(snap_path), stamp) is not None


def test_vlk2_snapshot_checksum_and_legacy_rejection() -> None:
    core, _ = native_core.load_native_core()
    assert core is not None
    assert native_core.EXPECTED_CORE_VERSION == "0.2.15"

    with tempfile.TemporaryDirectory(prefix="kw_vlk2_") as tmp:
        d = Path(tmp)
        stamp = b"vlk2_test_stamp"

        # 1. PageRamIndex
        p_idx = core.PageRamIndex(
            [("Concept_A", "Alpha", "Sum", "Body with alpha token " * 8, "general", "ops", False, True)],
            use_porter=False,
        )
        p_path = d / "page.bin"
        p_idx.save_snapshot(str(p_path), stamp)
        _verify_vlk2_file(p_path, core.PageRamIndex.load_snapshot, stamp)

        # 2. MemoryRamIndex
        payload = json.dumps({"confidence": 0.9, "updated_at": "2026-12-01T00:00:00+00:00", "validity": "active"}).encode()
        mb = core.MemoryRamIndexBuilder(8, 8 * 1024 * 1024, [])
        mb.add_grams([("al", struct.pack("<I", (1 << 4) | 1))])
        mb.add_raw_docs([(1, "mem_1", "fact", "general", "ops", 10.0, payload)])
        m_idx = mb.finish()
        m_path = d / "memory.bin"
        m_idx.save_snapshot(str(m_path), stamp)
        _verify_vlk2_file(m_path, core.MemoryRamIndex.load_snapshot, stamp)

        # 3. TimelineRamIndex
        t_idx = core.TimelineRamIndex(
            [("ev_1", "2026-12-01", "Release", "Alpha released", '["entity_1"]', "concept_a", "Alpha")],
            False,
        )
        t_path = d / "timeline.bin"
        t_idx.save_snapshot(str(t_path), stamp)
        _verify_vlk2_file(t_path, core.TimelineRamIndex.load_snapshot, stamp)


def test_tools_lazy_loading_and_mcp_cold_import() -> None:
    assert set(tools._LAZY_EXPORTS.keys()) == set(tools.__all__)
    assert callable(tools.search_vector_lake)
    assert callable(tools.doctor_vector_lake)
    assert "search_vector_lake" in dir(tools)

    probe = (
        "import json, sys; "
        "import vector_lake.mcp_server as m; "
        "names = m.registered_tool_names(); "
        "igraph_loaded = 'igraph' in sys.modules; "
        "leiden_loaded = 'leidenalg' in sys.modules; "
        "from vector_lake import tools; "
        "assert callable(tools.search_vector_lake); "
        "assert callable(tools.doctor_vector_lake); "
        "print(json.dumps({'tool_count': len(names), 'igraph': igraph_loaded, 'leidenalg': leiden_loaded}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["tool_count"] == 27, data
    assert data["igraph"] is False
    assert data["leidenalg"] is False


def test_search_ledger_sync_and_async() -> None:
    with _hermetic_env():
        os.environ["VECTOR_LAKE_SEARCH_LEDGER"] = "1"
        os.environ["VECTOR_LAKE_SEARCH_LEDGER_ASYNC"] = "0"
        assert search_ledger.async_enabled() is False

        search_ledger.record("sync query", mode="page", top_k=3, returned=[{"page_key": "Concept_A", "origin": "fts"}])
        raw_sync = search_ledger.ledger_path().read_text(encoding="utf-8").strip().splitlines()
        assert len(raw_sync) == 1

        # Async buffered mode batches writes and entries() auto-flushes
        os.environ["VECTOR_LAKE_SEARCH_LEDGER_ASYNC"] = "1"
        assert search_ledger.async_enabled() is True
        for i in range(15):
            search_ledger.record(f"async query {i}", mode="page", top_k=5, returned=[])
        assert search_ledger.flush(timeout=2.0) is True
        all_rows = search_ledger.entries()
        assert len(all_rows) == 16

        # Queue-full fail-open path increments _SKIPPED_WRITES without raising
        import queue as _q
        before_skipped = search_ledger.observation_status()["skipped_writes"]
        saved_q = search_ledger._ASYNC_QUEUE
        try:
            full_q = _q.Queue(maxsize=1)
            full_q.put_nowait((search_ledger.ledger_path(), "{}\n"))
            with search_ledger._ASYNC_LOCK:
                search_ledger._ASYNC_QUEUE = full_q
                search_ledger._PENDING_COUNT += 1
            search_ledger.record("overflow query", mode="page", top_k=1, returned=[])
            assert search_ledger.observation_status()["skipped_writes"] >= before_skipped + 1
        finally:
            with search_ledger._ASYNC_LOCK:
                search_ledger._ASYNC_QUEUE = saved_q
                search_ledger._PENDING_COUNT = 0
                search_ledger._PENDING_COND.notify_all()


def test_ram_direct_score_opt_in_and_parity() -> None:
    with _hermetic_env():
        db_store.init_db()
        conn = db_store.get_connection()
        dim = 3072

        def unit_vec(hot_idx: int) -> bytes:
            vec = [0.0] * dim
            vec[hot_idx] = 0.8
            vec[(hot_idx + 1) % dim] = 0.6
            return struct.pack(f"<{dim}f", *vec)

        with db_store.transaction():
            conn.execute(
                "INSERT OR REPLACE INTO vec_embedding_projection (id, model, dimension, written_at) "
                "VALUES (1, 'test-emb', ?, '2026-12-01T00:00:00+00:00')",
                (dim,),
            )
            for idx in range(6):
                conn.execute(
                    "INSERT INTO vec_embeddings (page_key, embedding) VALUES (?, ?)",
                    (f"Concept_Vec_{idx}", unit_vec(idx * 10)),
                )
            two_stage_index.build(conn)

        state = two_stage_index.status(conn)
        assert state is not None
        qblob = unit_vec(20)

        os.environ["VECTOR_LAKE_VECTOR_INDEX"] = "ram"
        os.environ["VECTOR_LAKE_RAM_DIRECT_SCORE"] = "0"
        sql_res = two_stage_index.search(conn, qblob, 4, state=state)

        os.environ["VECTOR_LAKE_RAM_DIRECT_SCORE"] = "1"
        ram_res = two_stage_index.search(conn, qblob, 4, state=state)

        assert [k for k, _ in ram_res] == [k for k, _ in sql_res]
        assert ram_res[0][0] == "Concept_Vec_2"
        for (_, d_ram), (_, d_sql) in zip(ram_res, sql_res):
            assert abs(d_ram - d_sql) < 1e-5


def test_ledger_plan_zero_after_compaction() -> None:
    with _hermetic_env():
        db_store.init_db()
        conn = db_store.get_connection()
        cs = {
            "change_set_id": "cs_p2",
            "idempotency_key": "k_p2",
            "status": "published",
            "proposed_claims": [{"claim_id": "c1", "claim_text": "alpha"}],
        }
        job_payload = {
            "filepath": "D:/MEMORY/raw/article/a.md",
            "canonical_name": "Concept_A",
            "instructions": "Huge instructions " * 100,
        }
        with db_store.transaction():
            conn.execute(
                "INSERT INTO change_sets (change_set_id, data_json, updated_at) VALUES ('cs_p2', ?, '2026-12-01T00:00:00Z')",
                (json.dumps(cs),),
            )
            conn.execute(
                "INSERT INTO jobs (job_id, task_type, payload, status, created_at, updated_at) "
                "VALUES ('j_p2', 'ingest', ?, 'finalized', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')",
                (json.dumps(job_payload),),
            )
        assert ledger_retention.plan_ledger_compaction(conn)["compactable_jobs"] == 1
        ledger_retention.prune_ledger_bloat(conn, dry_run=False, batch_size=10)
        after = ledger_retention.plan_ledger_compaction(conn)
        assert after["compactable_change_sets"] == 0
        assert after["compactable_jobs"] == 0


def main() -> int:
    tests = [
        test_vlk2_snapshot_checksum_and_legacy_rejection,
        test_tools_lazy_loading_and_mcp_cold_import,
        test_search_ledger_sync_and_async,
        test_ram_direct_score_opt_in_and_parity,
        test_ledger_plan_zero_after_compaction,
    ]
    for fn in tests:
        fn()
        print(f"PASS: {fn.__name__}")
    print("ALL P2 OPTIMIZATION TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
