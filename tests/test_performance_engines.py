"""Differential parity and cache-safety tests for NameMatcherIndex, MemoryRamIndex, and _PPR_INDEX LRU.

Supports both ``pytest`` execution and standalone execution (``python tests/test_performance_engines.py``)
with hermetic isolated temporary MEMORY directories.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vector_lake import db_store, governance_store as store, memory_gram_index, memory_ram_engine
from vector_lake import page_index_projection as pip, page_ram_engine, retrieval_runtime as rt
from vector_lake import runtime_health, scoped_retrieval_index as sri, tool_ingest, tool_search, tool_timeline, wiki_utils


@contextmanager
def _hermetic_env():
    prev_dir = os.environ.get("VECTOR_LAKE_MEMORY_DIR")
    prev_ram = os.environ.get("VECTOR_LAKE_MEMORY_RAM_MAX_BYTES")
    prev_backend = os.environ.get("VECTOR_LAKE_MEMORY_SEARCH")
    with tempfile.TemporaryDirectory(prefix="kw_perf_test_") as tmp:
        mem = Path(tmp) / "MEMORY"
        (mem / "wiki" / ".meta").mkdir(parents=True)
        (mem / "raw").mkdir(parents=True)
        os.environ["VECTOR_LAKE_MEMORY_DIR"] = str(mem)
        os.environ.pop("VECTOR_LAKE_MEMORY_RAM_MAX_BYTES", None)
        os.environ.pop("VECTOR_LAKE_MEMORY_SEARCH", None)
        db_store.close_connection()
        wiki_utils.reset_memory_dir_cache()
        pip.reset_catalog_cache()
        pip._invalidate_adjacency()
        memory_ram_engine.clear()
        page_ram_engine.clear()
        rt.clear_source_cache()
        tool_ingest.clear_ingest_caches()
        tool_timeline.invalidate_timeline_parity_cache()
        try:
            yield mem
        finally:
            db_store.close_connection()
            memory_ram_engine.clear()
            page_ram_engine.clear()
            rt.clear_source_cache()
            tool_ingest.clear_ingest_caches()
            tool_timeline.invalidate_timeline_parity_cache()
            pip.reset_catalog_cache()
            pip._invalidate_adjacency()
            if prev_dir is None:
                os.environ.pop("VECTOR_LAKE_MEMORY_DIR", None)
            else:
                os.environ["VECTOR_LAKE_MEMORY_DIR"] = prev_dir
            if prev_ram is None:
                os.environ.pop("VECTOR_LAKE_MEMORY_RAM_MAX_BYTES", None)
            else:
                os.environ["VECTOR_LAKE_MEMORY_RAM_MAX_BYTES"] = prev_ram
            if prev_backend is None:
                os.environ.pop("VECTOR_LAKE_MEMORY_SEARCH", None)
            else:
                os.environ["VECTOR_LAKE_MEMORY_SEARCH"] = prev_backend
            wiki_utils.reset_memory_dir_cache()


def _regex_complete_name_mentions(query: str, key: str, node: dict) -> list[tuple[int, int]]:
    aliases = node.get("aliases") or []
    if isinstance(aliases, str):
        aliases = [aliases]
    text = query.lower()
    spans = []
    for name in [node.get("title"), pip.strip_prefix(key), *aliases]:
        name = str(name or "").lower()
        if len(name) < 2:
            continue

        def word_char(char):
            return (char.isalnum() or char == "_") and not ("\u4e00" <= char <= "\u9fff")

        for match in re.finditer(re.escape(name), text):
            start, end = match.span()
            if word_char(name[0]) and start and word_char(text[start - 1]):
                continue
            if word_char(name[-1]) and end < len(text) and word_char(text[end]):
                continue
            spans.append((start, end))
    return spans


def _seed_page(conn, key: str, title: str, kind: str = "concept", domain: str = "Medical_IT",
               cluster: str = "core", aliases=None) -> None:
    node = {
        "id": key.lower(),
        "title": title,
        "type": kind,
        "status": "Active",
        "domain": domain,
        "topic_cluster": cluster,
        "aliases": aliases or [],
    }
    conn.execute(
        "INSERT OR REPLACE INTO page_index_nodes "
        "(node_key, node_id, title, type, status, domain, topic_cluster, node_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (key, node["id"], title, kind, "Active", domain, cluster, json.dumps(node, ensure_ascii=False)),
    )


def _seed_memory(conn, memory_id: str, text: str, source_page: str, **extra) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    payload = {
        "memory_id": memory_id,
        "memory_type": extra.pop("memory_type", "fact"),
        "memory_key": extra.pop("memory_key", memory_id),
        "text": text,
        "source_page": source_page,
        "validity_state": extra.pop("validity_state", "active"),
        "updated_at": extra.pop("updated_at", now_iso),
        "confidence": extra.pop("confidence", 0.85),
        "authority_score": extra.pop("authority_score", 0.72),
        "importance_score": extra.pop("importance_score", 0.6),
        "reinforcement_count": extra.pop("reinforcement_count", 1),
        "evidence_ids": extra.pop("evidence_ids", ["ev_1"]),
        "verified_evidence_ids": extra.pop("verified_evidence_ids", ["ev_1"]),
        "evidence_support": extra.pop("evidence_support", "verified"),
    }
    if "memory_score" in extra:
        payload["memory_score"] = extra.pop("memory_score")
    payload.update(extra)
    conn.execute(
        "INSERT OR REPLACE INTO operational_memory "
        "(memory_id, memory_type, score, status, ttl, data_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            memory_id,
            payload["memory_type"],
            float(payload.get("memory_score") or 0.7),
            payload.get("status", "Active"),
            float(payload.get("ttl_days") or 365.0),
            json.dumps(payload, ensure_ascii=False),
            payload["updated_at"],
        ),
    )


def test_name_matcher_parity_and_invalidation(isolated_memory=None):
    ctx = _hermetic_env() if isolated_memory is None else _noop_ctx()
    with ctx as mem:
        db_store.init_db()
        conn = db_store.get_connection()
        idx_path = (mem or wiki_utils.get_memory_dir()) / "wiki" / "index.json"
        idx_path.write_text('{"nodes": {}, "weighted_edges": []}', encoding="utf-8")
        st = idx_path.stat()
        with db_store.transaction():
            _seed_page(conn, "Product_DRG_2", "医保支付标准 2", kind="standard", aliases=["DRG分组规范 2"])
            _seed_page(conn, "Vendor_Winning", "卫宁健康", kind="vendor", aliases=["Winning Health", "Win"])
            _seed_page(conn, "Concept_Emr", "电子病历", kind="concept", aliases=["EMR", "电子病历系统"])
            _seed_page(conn, "Concept_Emr_Level", "电子病历系统应用水平分级评价", kind="concept")
            _seed_page(conn, "Concept_AI", "医疗人工智能", kind="concept", aliases=["AI"])
            _seed_page(conn, "Concept_Sigma", "İnfoTech", kind="concept")
            conn.execute(
                "INSERT OR REPLACE INTO page_index_state "
                "(singleton, index_mtime, index_size, node_count, edge_count, updated_at) "
                "VALUES (1, ?, ?, 6, 0, '2026-12-04T00:00:00Z')",
                (st.st_mtime, st.st_size),
            )

        catalog = pip._SqliteCatalog()
        queries = [
            "医保支付标准 第2版 发布日期",
            "关于卫宁健康的评价",
            "Winning Health 和 WinRate 对比",
            "电子病历系统应用水平分级评价六级",
            "请问İnfoTech的架构",
            "AI在医院的应用",
            "没有任何实体命中的查询",
        ]
        for query in queries:
            # 1. Exact span parity against regex oracle
            for key, node in catalog.iter_name_fields():
                assert pip._complete_name_mentions(query, key, node) == _regex_complete_name_mentions(query, key, node)

            # 2. _name_entry_candidates parity: matcher vs full iter_name_fields scan
            matched_keys = [
                k for k, n in catalog.match_name_entries(query)
                if pip._complete_name_mentions(query, k, n)
            ]
            oracle_keys = [
                k for k, n in catalog.iter_name_fields()
                if pip._complete_name_mentions(query, k, n)
            ]
            assert matched_keys == oracle_keys, f"mismatch for {query!r}: {matched_keys} vs {oracle_keys}"

        # 3. Direct SQL mutation without page_index_state change must invalidate cache
        with db_store.transaction():
            _seed_page(conn, "Vendor_NewCorp", "东软集团", kind="vendor")
        matched_after = [
            k for k, n in catalog.match_name_entries("东软集团的HIS系统")
            if pip._complete_name_mentions("东软集团的HIS系统", k, n)
        ]
        assert matched_after == ["Vendor_NewCorp"]

        # 4. Edition publication query resolution
        ctx_ed = pip._fact_entity_context("医保支付标准 第2版 发布日期")
        assert ctx_ed is not None and ctx_ed[0] == "Product_DRG_2"


def test_memory_ram_engine_oracle_parity(isolated_memory=None):
    ctx = _hermetic_env() if isolated_memory is None else _noop_ctx()
    with ctx as mem:
        db_store.init_db()
        conn = db_store.get_connection()
        idx_path = (mem or wiki_utils.get_memory_dir()) / "wiki" / "index.json"
        idx_path.write_text('{"nodes": {}, "weighted_edges": []}', encoding="utf-8")
        st = idx_path.stat()
        now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
        old_iso = (now - timedelta(days=90)).isoformat()
        recent_iso = (now - timedelta(days=2)).isoformat()
        future_iso = (now + timedelta(days=10)).isoformat()
        past_iso = (now - timedelta(days=1)).isoformat()

        with db_store.transaction():
            _seed_page(conn, "Vendor_Winning", "卫宁健康", kind="vendor", domain="Medical_IT", cluster="his")
            _seed_page(conn, "Concept_AI", "医疗人工智能", kind="concept", domain="Artificial_Intelligence", cluster="agents")
            _seed_page(conn, "Concept_Gen", "通用知识", kind="concept", domain="General", cluster="other")

            # Normal active facts, decisions, preferences, task_states
            _seed_memory(conn, "m1", "卫宁健康 发布新一代 drgs 医保控费系统", "Vendor_Winning.md",
                         memory_type="fact", subject_entity_ids=["vendor_winning"], updated_at=recent_iso)
            _seed_memory(conn, "m2", "医院 drgs 支付改革核心在于病案首页质量", "Concept_Gen.md",
                         domain="Medical_IT", memory_type="decision", updated_at=old_iso)
            # Duplicate display payload for _display_groups aggregation
            _seed_memory(conn, "m2_dup", "医院 drgs 支付改革核心在于病案首页质量", "Concept_Gen.md",
                         domain="Medical_IT", memory_type="decision", updated_at=old_iso)
            # Superseded history row
            _seed_memory(conn, "m3_hist", "卫宁健康 旧版 HIS 架构", "Vendor_Winning.md",
                         validity_state="superseded", updated_at=old_iso)
            # Unrelated fact mentioning another page, plus fact mentioning target in text only
            _seed_memory(conn, "m4_text", "调研报告指出 卫宁健康 的云HIS市占率领先", "Concept_Gen.md",
                         domain="Medical_IT", updated_at=recent_iso)
            _seed_memory(conn, "m5_decoy", "无关厂商的 drg 控费产品", "Concept_Gen.md",
                         domain="Medical_IT", updated_at=recent_iso)
            # AI domain row
            _seed_memory(conn, "m6_ai", "医疗人工智能 Agent 编排实践", "Concept_AI.md",
                         memory_type="preference", updated_at=recent_iso)
            # Legacy row without confidence whose status='deprecated' (must flip to expired + rescore)
            conn.execute(
                "INSERT INTO operational_memory (memory_id, memory_type, score, status, ttl, data_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "m7_legacy_dep", "fact", 0.9, "deprecated", 365.0,
                    json.dumps({
                        "memory_id": "m7_legacy_dep", "memory_type": "fact", "memory_key": "m7",
                        "text": "卫宁健康 历史废止条目 drgs", "source_page": "Vendor_Winning.md",
                        "status": "deprecated", "validity_state": "active", "memory_score": 0.9,
                        "updated_at": old_iso,
                    }, ensure_ascii=False),
                    old_iso,
                ),
            )
            # Dynamic time-bounded row (valid_to in past -> dynamic_docs Python evaluation)
            _seed_memory(conn, "m8_dyn", "卫宁健康 限时测试活动", "Vendor_Winning.md",
                         valid_to=past_iso, updated_at=recent_iso)
            _seed_memory(conn, "m9_future", "卫宁健康 未来生效条目", "Vendor_Winning.md",
                         valid_from=future_iso, updated_at=recent_iso)
            # Escaped JSON strings (quotes, newlines, backslashes) must deserialize identically
            _seed_memory(conn, "m10_esc", '卫宁健康 "引号"\n换行\\反斜杠 drgs', "Vendor_Winning.md",
                         updated_at=recent_iso)
            expected_doc_count = conn.execute("SELECT COUNT(*) FROM operational_memory").fetchone()[0]
            conn.execute(
                "INSERT OR REPLACE INTO page_index_state "
                "(singleton, index_mtime, index_size, node_count, edge_count, updated_at) "
                "VALUES (1, ?, ?, 3, 0, '2026-12-04T00:00:00Z')",
                (st.st_mtime, st.st_size),
            )

        sri.apply(conn)
        assert memory_gram_index.rebuild_memory_gram_index().startswith("Rebuilt")
        assert memory_gram_index.gram_index_usable() is True

        def compare(query, domain=None, cluster=None, include_history=False, display_groups=False, memory_types=None):
            os.environ.pop("VECTOR_LAKE_MEMORY_RAM_MAX_BYTES", None)
            os.environ["VECTOR_LAKE_MEMORY_SEARCH"] = "gram"
            memory_ram_engine.clear()
            scope_q = query if query.strip() else "placeholder"
            with rt.request_scope(scope_q, top_k=10):
                fast = store.search_operational_memory(
                    query, top_k=10, memory_types=memory_types, include_history=include_history,
                    domain=domain, cluster=cluster, _now=now, _display_groups=display_groups,
                )

            # Reference oracle: legacy full scan
            os.environ["VECTOR_LAKE_MEMORY_SEARCH"] = "legacy"
            os.environ["VECTOR_LAKE_MEMORY_RAM_MAX_BYTES"] = "0"
            with rt.request_scope(scope_q, top_k=10):
                oracle = store.search_operational_memory(
                    query, top_k=10, memory_types=memory_types, include_history=include_history,
                    domain=domain, cluster=cluster, _now=now, _display_groups=display_groups,
                )

            assert [(m["memory_id"], m["retrieval_score"], m["validity_state"]) for m in fast] == \
                   [(m["memory_id"], m["retrieval_score"], m["validity_state"]) for m in oracle], (
                f"Parity mismatch for q={query!r}, domain={domain!r}, hist={include_history}, dg={display_groups}:\n"
                f"fast={[m['memory_id'] for m in fast]}\noracle={[m['memory_id'] for m in oracle]}"
            )
            if display_groups:
                assert [len(m.get("_display_members") or []) for m in fast] == \
                       [len(m.get("_display_members") or []) for m in oracle]

        # Exercise short terms, long terms ('drg' matching 'drgs'), domain alias ('HIT' -> Medical_IT),
        # cluster, single-entity alignment ('卫宁健康'), memory_type ('fact'), empty query, history, display_groups.
        for q in ("drg", "卫宁健康", "关于卫宁健康的评价", "fact", "医疗人工智能 Agent", ""):
            for dom in (None, "Medical_IT", "HIT"):
                for hist in (False, True):
                    for dg in (False, True):
                        compare(q, domain=dom, include_history=hist, display_groups=dg)
        compare("drg", domain="Medical_IT", cluster="his")

        if memory_ram_engine.load_native_core()[0] is not None:
            os.environ.pop("VECTOR_LAKE_MEMORY_RAM_MAX_BYTES", None)
            os.environ["VECTOR_LAKE_MEMORY_SEARCH"] = "gram"
            memory_ram_engine.clear()
            with rt.request_scope("drg", top_k=5):
                store.search_operational_memory("drg", top_k=5, _now=now)
            assert memory_ram_engine.status()["doc_count"] == expected_doc_count

        # Dual-window packet parity
        os.environ.pop("VECTOR_LAKE_MEMORY_RAM_MAX_BYTES", None)
        os.environ["VECTOR_LAKE_MEMORY_SEARCH"] = "gram"
        with rt.request_scope("卫宁健康 drg", top_k=10):
            fast_act, fast_hist = store.search_memory_packet_views("卫宁健康 drg", domain="Medical_IT", _display_groups=True)
        os.environ["VECTOR_LAKE_MEMORY_RAM_MAX_BYTES"] = "0"
        os.environ["VECTOR_LAKE_MEMORY_SEARCH"] = "legacy"
        with rt.request_scope("卫宁健康 drg", top_k=10):
            ora_act, ora_hist = store.search_memory_packet_views("卫宁健康 drg", domain="Medical_IT", _display_groups=True)
        assert [m["memory_id"] for m in fast_act] == [m["memory_id"] for m in ora_act]
        assert [m["memory_id"] for m in fast_hist] == [m["memory_id"] for m in ora_hist]

        # Test budget=0 & transaction isolation
        os.environ.pop("VECTOR_LAKE_MEMORY_RAM_MAX_BYTES", None)
        os.environ["VECTOR_LAKE_MEMORY_SEARCH"] = "gram"
        conn.execute("BEGIN")
        try:
            assert memory_ram_engine.search_memory_ram(conn, ["drg"], [(5, False, None)]) is None
        finally:
            conn.rollback()

        os.environ["VECTOR_LAKE_MEMORY_RAM_MAX_BYTES"] = "10"  # too tiny -> graceful None
        memory_ram_engine.clear()
        assert memory_ram_engine.search_memory_ram(conn, ["drg"], [(5, False, None)]) is None

        # Test data_version / dirty invalidation on write
        os.environ.pop("VECTOR_LAKE_MEMORY_RAM_MAX_BYTES", None)
        memory_ram_engine.clear()
        if memory_ram_engine.load_native_core()[0] is not None:
            assert memory_ram_engine.search_memory_ram(conn, ["drg"], [(5, False, None)]) is not None
            with db_store.transaction():
                _seed_memory(conn, "m10_new", "新增 drg 条目", "Concept_Gen.md")
            assert memory_ram_engine.search_memory_ram(conn, ["drg"], [(5, False, None)]) is None
        else:
            assert memory_ram_engine.search_memory_ram(conn, ["drg"], [(5, False, None)]) is None


def test_ppr_index_multi_slot_lru_and_compat():
    if not tool_search.HAVE_CORE:
        return
    prev = dict(tool_search._PPR_INDEX)
    try:
        tool_search._PPR_INDEX.clear()
        tool_search._PPR_INDEX.update({"generation": None, "adj": None, "index": None})
        adj1 = {"a": [("b", 1.0)], "b": [("a", 1.0)]}
        adj2 = {"c": [("d", 1.0)], "d": [("c", 1.0)]}
        idx1 = tool_search._ppr_index(adj1, 1)
        idx2 = tool_search._ppr_index(adj2, 1)
        assert tool_search._ppr_index(adj1, 1) is idx1  # second domain did not evict first!
        assert tool_search._ppr_index(adj2, 1) is idx2
        assert isinstance(tool_search._PPR_INDEX["entries"], OrderedDict)
        assert len(tool_search._PPR_INDEX["entries"]) == 2
        # Generation change evicts old generation
        idx1_g2 = tool_search._ppr_index(adj1, 2)
        assert idx1_g2 is not idx1
        assert len(tool_search._PPR_INDEX["entries"]) == 1
    finally:
        tool_search._PPR_INDEX.clear()
        tool_search._PPR_INDEX.update(prev)


@contextmanager
def _noop_ctx():
    yield


def test_timeline_ram_index_parity_snapshot_and_monkeypatch():
    with _hermetic_env() as mem:
        db_store.init_db()
        conn = db_store.get_connection()
        with db_store.transaction():
            conn.execute(
                "INSERT INTO entities (entity_id, canonical_name, data_json) VALUES (?, ?, ?)",
                ("Vendor_A", "医惠科技", json.dumps({"page_key": "Vendor_A"})),
            )
            c1 = {"claim_type": "timeline-event", "temporal_anchor": "2026-03-10", "action": "Release", "sentiment": "positive", "subject_entity_ids": ["Vendor_A"], "source_ids": ["Source_S1"]}
            c2 = {"claim_type": "timeline-event", "temporal_anchor": "2026-01", "action": "Observation", "sentiment": "neutral", "subject_entity_ids": ["Vendor_A"], "source_ids": ["Source_S2"]}
            conn.execute("INSERT INTO claims (claim_id, claim_text, status, data_json, updated_at) VALUES (?, ?, ?, ?, ?)", ("cl_1", "发布新一代HIS", "active", json.dumps(c1), "2026-03-11"))
            conn.execute("INSERT INTO claims (claim_id, claim_text, status, data_json, updated_at) VALUES (?, ?, ?, ?, ?)", ("cl_2", "一月调研报告", "active", json.dumps(c2), "2026-02-01"))
        tool_timeline.rebuild_timeline_events_from_claims(dry_run=False)
        tool_timeline.invalidate_timeline_parity_cache()

        ram_unscoped = tool_timeline.search_timeline_events(limit=10)
        ram_entity = tool_timeline.search_timeline_events(entity_name="医惠", limit=10)
        ram_action = tool_timeline.search_timeline_events(action="Release", limit=10)

        core, _ = memory_ram_engine.load_native_core()
        if core is not None and hasattr(core, "TimelineRamIndex"):
            snap_file = mem / "wiki" / ".meta" / ".cache" / "timeline_ram_v1.bin"
            assert snap_file.is_file()
            # Corrupt snapshot must fall back cleanly and rebuild
            snap_file.write_bytes(b"corrupted-snapshot")
            tool_timeline.invalidate_timeline_parity_cache()
            assert tool_timeline.search_timeline_events(limit=10) == ram_unscoped

            # Unpatched parity must fail cleanly if canonical claims diverge while monkeypatching fingerprint
            orig_fp = tool_timeline._timeline_claims_fingerprint
            try:
                tool_timeline.invalidate_timeline_parity_cache()
                tool_timeline._timeline_claims_fingerprint = lambda _conn=None: "constant-fake-fp"
                with db_store.transaction():
                    conn.execute("DELETE FROM timeline_events WHERE claim_id = 'cl_1'")
                degraded_out = tool_timeline.search_timeline_events(limit=10)
                assert degraded_out.startswith("[DEGRADED]")
                canonical_body = degraded_out.split("\n\n", 1)[1]
                assert canonical_body == ram_unscoped
                assert tool_timeline.search_timeline_events(entity_name="医惠", limit=10).split("\n\n", 1)[1] == ram_entity
                assert tool_timeline.search_timeline_events(action="Release", limit=10).split("\n\n", 1)[1] == ram_action
            finally:
                tool_timeline._timeline_claims_fingerprint = orig_fp


def test_memory_ram_snapshot_and_payload_cache_invalidation():
    core, _ = memory_ram_engine.load_native_core()
    if core is None or not hasattr(core.MemoryRamIndex, "load_snapshot"):
        return
    with _hermetic_env() as mem:
        db_store.init_db()
        conn = db_store.get_connection()
        idx_path = mem / "wiki" / "index.json"
        idx_path.write_text('{"nodes": {}, "weighted_edges": []}', encoding="utf-8")
        with db_store.transaction():
            _seed_page(conn, "Vendor_Win", "卫宁健康", domain="Medical_IT", cluster="his")
            _seed_memory(conn, "m1", "卫宁健康 发布云HIS", "Vendor_Win.md", memory_type="fact")
        assert memory_gram_index.rebuild_memory_gram_index().startswith("Rebuilt")

        res1 = memory_ram_engine.search_memory_ram(conn, ["卫宁", "云his"], [(5, False, None)])
        assert res1 is not None and [x["memory_id"] for x in res1[0]] == ["m1"]
        snap_file = mem / "wiki" / ".meta" / ".cache" / "memory_ram_v1.bin"
        assert snap_file.is_file()

        # Reload from binary snapshot & verify corrupted snapshot recovery
        memory_ram_engine.clear()
        res2 = memory_ram_engine.search_memory_ram(conn, ["卫宁", "云his"], [(5, False, None)])
        assert res2 is not None and [x["memory_id"] for x in res2[0]] == ["m1"]
        snap_file.write_bytes(b"VLKB-bad-payload")
        memory_ram_engine.clear()
        res3 = memory_ram_engine.search_memory_ram(conn, ["卫宁", "云his"], [(5, False, None)])
        assert res3 is not None and [x["memory_id"] for x in res3[0]] == ["m1"]

        # Same-count in-place payload UPDATE must invalidate payload_cache
        with db_store.transaction():
            raw_updated = json.dumps({
                "memory_id": "m1", "memory_type": "fact", "memory_key": "m1",
                "text": "卫宁健康 发布云HIS V2升级版", "source_page": "Vendor_Win.md",
                "validity_state": "active", "updated_at": "2026-12-05T00:00:00Z",
                "confidence": 0.9, "authority_score": 0.8, "importance_score": 0.7,
                "reinforcement_count": 2, "evidence_ids": ["ev_1"],
            }, ensure_ascii=False)
            conn.execute("UPDATE operational_memory SET data_json = ? WHERE memory_id = 'm1'", (raw_updated,))
            conn.execute("DELETE FROM operational_memory_gram_dirty")
        res4 = memory_ram_engine.search_memory_ram(conn, ["卫宁", "云his"], [(5, False, None)])
        assert res4 is not None and "V2升级版" in res4[0][0]["text"]


def test_page_ram_index_bm25_rescue_scope_and_snapshot():
    core, _ = memory_ram_engine.load_native_core()
    if core is None or not hasattr(core, "PageRamIndex"):
        return
    with _hermetic_env() as mem:
        db_store.init_db()
        conn = db_store.get_connection()
        idx_path = mem / "wiki" / "index.json"
        idx_path.write_text('{"nodes": {}, "weighted_edges": []}', encoding="utf-8")
        st = idx_path.stat()
        with db_store.transaction():
            _seed_page(conn, "Concept_A", "电子病历评级", domain="Medical_IT", cluster="emr")
            _seed_page(conn, "Concept_B", "DRG医保支付改革", domain="Medical_IT", cluster="drg")
            _seed_page(conn, "Concept_Arch", "旧版病历归档", domain="Medical_IT", cluster="emr")
            conn.execute("UPDATE page_index_nodes SET status = 'Archived' WHERE node_key = 'Concept_Arch'")
            conn.execute(
                "INSERT INTO wiki_search_index (node_key, title, summary, text) VALUES (?, ?, ?, ?)",
                ("Concept_A", "电子 病历 评级", "分级 评价 标准", "电子 病历 系统 应用 水平 分级 评价 六级"),
            )
            conn.execute(
                "INSERT INTO wiki_search_index (node_key, title, summary, text) VALUES (?, ?, ?, ?)",
                ("Concept_B", "DRG 医保 支付 改革", "医保 基金", "DRG 支付 改革 病案 首页 电子"),
            )
            conn.execute(
                "INSERT INTO wiki_search_index (node_key, title, summary, text) VALUES (?, ?, ?, ?)",
                ("Concept_Arch", "旧版 病历 归档", "历史", "电子 病历 六级 历史"),
            )
            conn.execute(
                "INSERT INTO wiki_search_index (node_key, title, summary, text) VALUES (?, ?, ?, ?)",
                ("Unjoined_Orphan", "孤立 页面", "不在节点表", "电子 病历 分级"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO page_index_state "
                "(singleton, index_mtime, index_size, node_count, edge_count, updated_at) "
                "VALUES (1, ?, ?, 3, 0, '2026-12-05T00:00:00Z')",
                (st.st_mtime, st.st_size),
            )

        # Conjunction, rescue disjunction, scope join & history filter parity vs SQLite FTS5
        for query, scope in [
            ("电子 病历 分级", None),
            ("电子 病历 分级", {"domain": "Medical_IT", "cluster": None, "include_history": False}),
            ("不存在词 病案 首页", {"domain": "HIT", "cluster": "drg", "include_history": False}),
            ("电子 病历", {"domain": None, "cluster": None, "include_history": True}),
        ]:
            with rt.request_scope(query, top_k=10):
                rt.current().fts_scope = scope
                ram_hits = tool_search._get_fts_search_results(query, limit=10)
            orig_sp = page_ram_engine.search_pages
            try:
                page_ram_engine.search_pages = lambda *a, **kw: None
                with rt.request_scope(query, top_k=10):
                    rt.current().fts_scope = scope
                    sql_hits = tool_search._get_fts_search_results(query, limit=10)
            finally:
                page_ram_engine.search_pages = orig_sp
            assert [h["node_key"] for h in ram_hits] == [h["node_key"] for h in sql_hits], f"q={query!r}, scope={scope}"

        snap_file = mem / "wiki" / ".meta" / ".cache" / "page_ram_v1.bin"
        assert snap_file.is_file()
        snap_file.write_bytes(b"corrupt")
        page_ram_engine.clear()
        assert [h["node_key"] for h in tool_search._get_fts_search_results("DRG 医保", limit=5)] == ["Concept_B"]


def test_fast_evidence_excerpt_and_read_source_lru():
    doc = (
        "---\ntitle: 测试文档\ndate: 2026-12-05\n---\n"
        "# 医院信息化\n"
        "简介段落。\u2028"
        "## 电子病历评级\r\n"
        "这里详细阐述电子病历系统功能应用水平分级评价与临床数据中心要求。\n"
        "## 风险分析\n"
        "普通说明。\n"
    )
    core, _ = memory_ram_engine.load_native_core()
    if core is not None and hasattr(core, "fast_evidence_excerpt"):
        for q, lim in [("电子病历评级 临床数据", 80), ("风险", 40), ("nomatch", 50)]:
            fast = core.fast_evidence_excerpt(doc, q, lim)
            assert fast is not None
            # Compare against pure-python path by bypassing HAVE_CORE temporarily
            orig_have = tool_search.HAVE_CORE
            try:
                tool_search.HAVE_CORE = False
                oracle = tool_search._relevant_excerpt(doc, q, lim)
            finally:
                tool_search.HAVE_CORE = orig_have
            assert fast == oracle

    with _hermetic_env() as mem:
        wiki_dir = mem / "wiki"
        sample = wiki_dir / "Source_ReadCache.md"
        sample.write_text("# Title\nFirst version body\n", encoding="utf-8")
        outside = mem.parent / "outside.md"
        outside.write_text("secret", encoding="utf-8")

        with rt.request_scope("test", top_k=5):
            assert "First version" in rt.read_source(sample, root=wiki_dir)
            before_hits = rt.counter_snapshot().get("source_cache_hit", 0)
            assert "First version" in rt.read_source(sample, root=wiki_dir)
            assert rt.counter_snapshot().get("source_cache_hit", 0) == before_hits + 1

        # Modifying mtime/content invalidates immediately
        st_old = sample.stat()
        sample.write_text("# Title\nSecond version body updated\n", encoding="utf-8")
        os.utime(sample, ns=(st_old.st_atime_ns, st_old.st_mtime_ns + 1_000_000))
        with rt.request_scope("test", top_k=5):
            assert "Second version" in rt.read_source(sample, root=wiki_dir)

        # Containment check still rejects paths outside root even if previously cached elsewhere
        with rt.request_scope("test", top_k=5):
            try:
                rt.read_source(outside, root=wiki_dir)
                raise AssertionError("Expected ValueError for path outside root")
            except ValueError:
                pass


def test_ingest_and_runtime_health_caches_invalidation():
    with _hermetic_env() as mem:
        db_store.init_db()
        conn = db_store.get_connection()
        idx_path = mem / "wiki" / "index.json"
        idx_path.write_text('{"nodes": {}, "weighted_edges": []}', encoding="utf-8")
        p1 = mem / "wiki" / "Source_One.md"
        p1.write_text("---\nsources:\n  - raw/alpha.md\ncreated: 2026-12-01\n---\nBody\n", encoding="utf-8")

        pub1 = tool_ingest.raw_publication_index()
        assert "alpha" in pub1["declared_keys"]
        p2 = mem / "wiki" / "Source_Two.md"
        p2.write_text("---\nsources:\n  - raw/beta.md\ncreated: 2026-12-02\n---\nBody\n", encoding="utf-8")
        pub2 = tool_ingest.raw_publication_index()
        assert {"alpha", "beta"} <= pub2["declared_keys"]

        with db_store.transaction():
            conn.execute(
                "INSERT INTO entities (entity_id, canonical_name, data_json) VALUES (?, ?, ?)",
                ("e1", "Target", json.dumps({"page_key": "Concept_T", "v": 1})),
            )
        v1 = store.canonical_page_versions()
        assert "Concept_T" in v1
        with db_store.transaction():
            conn.execute(
                "UPDATE entities SET data_json = ? WHERE entity_id = 'e1'",
                (json.dumps({"page_key": "Concept_T", "v": 2}),),
            )
        v2 = store.canonical_page_versions()
        assert v2["Concept_T"] != v1["Concept_T"]

        assert runtime_health.assess_runtime_health(write_gate_only=True)["hard_ok"] is True
        with db_store.transaction():
            conn.execute(
                "INSERT INTO mutation_outbox (filename, mutation_type, status, idempotency_key, payload_text, created_at) "
                "VALUES ('Source_Fail.md', 'update', 'failed', 'k_fail', 'body', '2026-12-05T00:00:00Z')"
            )
        bad = runtime_health.assess_runtime_health(write_gate_only=True)
        assert bad["hard_ok"] is False and any(i.startswith("mutation_outbox_failed:") for i in bad["issues"])


if __name__ == "__main__":
    test_name_matcher_parity_and_invalidation()
    print("PASS test_name_matcher_parity_and_invalidation")
    test_memory_ram_engine_oracle_parity()
    print("PASS test_memory_ram_engine_oracle_parity")
    test_ppr_index_multi_slot_lru_and_compat()
    print("PASS test_ppr_index_multi_slot_lru_and_compat")
    test_timeline_ram_index_parity_snapshot_and_monkeypatch()
    print("PASS test_timeline_ram_index_parity_snapshot_and_monkeypatch")
    test_memory_ram_snapshot_and_payload_cache_invalidation()
    print("PASS test_memory_ram_snapshot_and_payload_cache_invalidation")
    test_page_ram_index_bm25_rescue_scope_and_snapshot()
    print("PASS test_page_ram_index_bm25_rescue_scope_and_snapshot")
    test_fast_evidence_excerpt_and_read_source_lru()
    print("PASS test_fast_evidence_excerpt_and_read_source_lru")
    test_ingest_and_runtime_health_caches_invalidation()
    print("PASS test_ingest_and_runtime_health_caches_invalidation")
    print("ALL PERFORMANCE ENGINE TESTS PASSED")
