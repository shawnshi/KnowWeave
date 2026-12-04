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
from vector_lake import page_index_projection as pip, retrieval_runtime as rt, scoped_retrieval_index as sri
from vector_lake import tool_search, wiki_utils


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
        try:
            yield mem
        finally:
            db_store.close_connection()
            memory_ram_engine.clear()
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


if __name__ == "__main__":
    test_name_matcher_parity_and_invalidation()
    print("PASS test_name_matcher_parity_and_invalidation")
    test_memory_ram_engine_oracle_parity()
    print("PASS test_memory_ram_engine_oracle_parity")
    test_ppr_index_multi_slot_lru_and_compat()
    print("PASS test_ppr_index_multi_slot_lru_and_compat")
    print("ALL PERFORMANCE ENGINE TESTS PASSED")
