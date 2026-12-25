"""Tests for Milestone 3 (D3):
1. Declarative ontology registry (``ontology_registry.py`` + ``schema_validator.py``)
2. Multi-format layout-anchored ingest converters (``ingest_converters.py``)
3. Typed ``claim_metrics`` SQL engine & auto-contradiction detector (``claim_metrics.py`` + MCP)
4. Bi-temporal operational memory & auto-supersession (``bitemporal_memory.py``)
5. Comparative parallel query planner (``tool_query.py``)
6. CLI parser smoke tests (``ontology``, ``convert-source``, ``metrics``)
"""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import openpyxl
import pytest

from vector_lake import (
    bitemporal_memory,
    claim_metrics,
    cli_app,
    db_store,
    governance_store,
    ingest_converters,
    mcp_server,
    ontology_registry,
    schema_validator,
    tool_query,
    wiki_utils,
)


def _setup_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, exclude_paths: list[str] | None = None) -> Path:
    memory_dir = tmp_path / "MEMORY"
    raw_dir = memory_dir / "raw"
    wiki_dir = memory_dir / "wiki"
    meta_dir = wiki_dir / ".meta"
    raw_dir.mkdir(parents=True, exist_ok=True)
    meta_dir.mkdir(parents=True, exist_ok=True)
    db_path = meta_dir / "vector_lake.db"

    cfg = {"memory_dir": str(memory_dir), "exclude_paths": exclude_paths or []}
    (tmp_path / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

    monkeypatch.setenv("VECTOR_LAKE_MEMORY_DIR", str(memory_dir))
    monkeypatch.setenv("VECTOR_LAKE_DB_PATH", str(db_path))
    monkeypatch.setattr(wiki_utils, "_META_DIR_CACHE", None)
    monkeypatch.setattr(wiki_utils, "get_memory_dir", lambda: memory_dir)
    monkeypatch.setattr(wiki_utils, "get_raw_dir", lambda: raw_dir)
    monkeypatch.setattr(wiki_utils, "get_wiki_dir", lambda: wiki_dir)
    monkeypatch.setattr(wiki_utils, "get_meta_dir", lambda: meta_dir)
    monkeypatch.setattr(wiki_utils, "load_config", lambda **_: cfg)
    monkeypatch.setattr(ingest_converters, "get_raw_dir", lambda: raw_dir)
    monkeypatch.setattr(ingest_converters, "get_meta_dir", lambda: meta_dir)
    monkeypatch.setattr(ingest_converters, "load_config", lambda **_: cfg)

    db_store.close_connection()
    ontology_registry.clear_ontology_cache()
    db_store.init_db()
    return memory_dir


def _build_minimal_pdf(text: str) -> bytes:
    """Create a valid minimal 1-page PDF containing extractable ASCII text."""
    safe_text = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    content = f"BT /F1 12 Tf 72 720 Td ({safe_text}) Tj ET".encode("ascii")
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        f"4 0 obj\n<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"\nendstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def _build_minimal_docx(path: Path) -> None:
    doc_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p>
      <w:pPr><w:pStyle w:val="Heading1"/></w:pPr>
      <w:r><w:t>Clinical Architecture Overview</w:t></w:r>
    </w:p>
    <w:p>
      <w:r><w:t>Decoupled HIS and EMR boundary specification.</w:t></w:r>
    </w:p>
    <w:tbl>
      <w:tr>
        <w:tc><w:p><w:r><w:t>Module</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>SLA</w:t></w:r></w:p></w:tc>
      </w:tr>
      <w:tr>
        <w:tc><w:p><w:r><w:t>CDR</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>99.95%</w:t></w:r></w:p></w:tc>
      </w:tr>
    </w:tbl>
  </w:body>
</w:document>"""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)


# ---------------------------------------------------------------------------
# 1. Declarative Ontology Registry
# ---------------------------------------------------------------------------

def test_ontology_defaults_match_schema_validator(tmp_path, monkeypatch):
    _setup_workspace(tmp_path, monkeypatch)
    assert ontology_registry.valid_domains() == schema_validator.VALID_DOMAINS
    assert ontology_registry.domain_verticals() == schema_validator.DOMAIN_VERTICALS
    assert ontology_registry.domain_aliases() == schema_validator.DOMAIN_ALIASES
    assert ontology_registry.controlled_metrics() == frozenset(schema_validator.CONTROLLED_METRICS)


def test_ontology_custom_yaml_additive_merge_and_export(tmp_path, monkeypatch):
    memory_dir = _setup_workspace(tmp_path, monkeypatch)

    exported = ontology_registry.export_default_ontology(tmp_path / "default_ont.yaml")
    summary = ontology_registry.validate_ontology_file(exported)
    assert summary["valid"] is True
    assert summary["metric_count"] == len(schema_validator.CONTROLLED_METRICS)

    custom = memory_dir / "ontology.yaml"
    custom.write_text(
        """
domains:
  - Precision_Oncology
domain_aliases:
  Onc_IT: Precision_Oncology
metrics:
  Hospital_Bed_Count:
    unit: beds
    kind: count
    conflict_threshold: 0.02
""",
        encoding="utf-8",
    )
    ontology_registry.clear_ontology_cache()
    ontology_registry.load_ontology()
    assert schema_validator.canonical_domain("Onc_IT") == "Precision_Oncology"
    assert schema_validator.is_registered_domain("Precision_Oncology") is True
    assert schema_validator.is_registered_domain("Medical_IT") is True
    spec = ontology_registry.metric_spec("Hospital_Bed_Count")
    assert spec == {"unit": "beds", "kind": "count", "conflict_threshold": 0.02}


def test_ontology_malformed_yaml_fails_closed(tmp_path, monkeypatch):
    memory_dir = _setup_workspace(tmp_path, monkeypatch)
    bad = memory_dir / "ontology.yaml"
    bad.write_text("metrics:\n  Bad_Metric:\n    conflict_threshold: 2.5\n", encoding="utf-8")
    ontology_registry.clear_ontology_cache()
    with pytest.raises(ontology_registry.OntologyConfigError):
        ontology_registry.load_ontology()


# ---------------------------------------------------------------------------
# 2. Multi-Format Layout-Anchored Ingest Converters
# ---------------------------------------------------------------------------

def test_ingest_converters_all_formats_and_security(tmp_path, monkeypatch):
    memory_dir = _setup_workspace(tmp_path, monkeypatch, exclude_paths=["stocks"])
    raw_dir = memory_dir / "raw"

    # PDF
    pdf_path = raw_dir / "sample.pdf"
    pdf_bytes = _build_minimal_pdf("Hello KnowWeave PDF Page 1")
    pdf_path.write_bytes(pdf_bytes)
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

    # Dry run writes nothing
    dry = ingest_converters.convert_source_document(pdf_path, apply=False)
    assert dry["status"] == "dry_run"
    assert dry["locator_count"] == 1
    assert ingest_converters.resolve_converted_source(pdf_sha) is None
    assert ingest_converters.lookup_locators(pdf_sha) == []

    # Apply writes converted Markdown and DB locators, leaves raw/ unchanged
    res_pdf = ingest_converters.convert_source_document(pdf_path, apply=True)
    assert res_pdf["status"] == "applied"
    assert res_pdf["locator_count"] == 1
    converted_pdf = ingest_converters.resolve_converted_source(pdf_sha)
    assert converted_pdf is not None and converted_pdf.is_file()
    md_pdf = converted_pdf.read_text(encoding="utf-8")
    assert "<!-- locator: page=1 -->" in md_pdf
    assert "Hello KnowWeave PDF Page 1" in md_pdf
    assert pdf_path.read_bytes() == pdf_bytes
    locs = ingest_converters.lookup_locators(pdf_sha, line_number=3)
    assert len(locs) == 1 and locs[0]["section_ref"] == "page=1"

    # DOCX
    docx_path = raw_dir / "spec.docx"
    _build_minimal_docx(docx_path)
    res_docx = ingest_converters.convert_source_document(docx_path, apply=True)
    assert res_docx["locator_count"] == 3
    docx_md = ingest_converters.resolve_converted_source(res_docx["source_sha256"]).read_text(encoding="utf-8")
    assert "<!-- locator: paragraph=1 -->" in docx_md
    assert "<!-- locator: table=1 -->" in docx_md
    assert "99.95%" in docx_md

    # XLSX
    xlsx_path = raw_dir / "metrics.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Revenue"
    ws.append(["Vendor", "CNY"])
    ws.append(["Winning", 125000000])
    wb.save(xlsx_path)
    res_xlsx = ingest_converters.convert_source_document(xlsx_path, apply=True)
    xlsx_md = ingest_converters.resolve_converted_source(res_xlsx["source_sha256"]).read_text(encoding="utf-8")
    assert "<!-- locator: sheet=Revenue rows=1-2 -->" in xlsx_md
    assert "125000000" in xlsx_md

    # CSV
    csv_path = raw_dir / "vendors.csv"
    csv_path.write_text("vendor,score\nA,90\nB,85\n", encoding="utf-8")
    res_csv = ingest_converters.convert_source_document(csv_path, apply=True)
    csv_md = ingest_converters.resolve_converted_source(res_csv["source_sha256"]).read_text(encoding="utf-8")
    assert "<!-- locator: rows=1-3 -->" in csv_md

    # HTML
    html_path = raw_dir / "brief.html"
    html_path.write_text(
        "<html><body><script>evil()</script><h1>Summary</h1><p>Key point</p></body></html>",
        encoding="utf-8",
    )
    res_html = ingest_converters.convert_source_document(html_path, apply=True)
    html_md = ingest_converters.resolve_converted_source(res_html["source_sha256"]).read_text(encoding="utf-8")
    assert "evil()" not in html_md
    assert "<!-- locator: section=1:summary -->" in html_md

    # Excluded path refused fail-closed
    excluded = raw_dir / "stocks" / "secret.csv"
    excluded.parent.mkdir(parents=True, exist_ok=True)
    excluded.write_text("ticker,qty\nABC,100\n", encoding="utf-8")
    with pytest.raises(PermissionError):
        ingest_converters.convert_source_document(excluded, apply=True)


# ---------------------------------------------------------------------------
# 3. Typed claim_metrics & Auto-Contradiction Detector
# ---------------------------------------------------------------------------

def test_claim_metrics_parsing_sql_contradictions_and_mcp(tmp_path, monkeypatch):
    _setup_workspace(tmp_path, monkeypatch)

    p1 = claim_metrics.parse_metric_assertion(
        "[2024] {Metric: MedIT_Revenue} [[Vendor_Winning]] 1.25亿元 (Source: [[Source_AR2024]])",
        claim_id="c1", domain="Medical_IT",
    )
    assert p1 is not None
    assert p1["value_num"] == pytest.approx(125_000_000.0)
    assert p1["unit"] == "CNY"
    assert p1["period"] == "2024"

    p2 = claim_metrics.parse_metric_assertion(
        "[2025] {Metric: Bid_Value_CNY} [[Vendor_Winning]] 500万元 (Source: [[Source_Bid2025]])",
        claim_id="c2", domain="Medical_IT",
    )
    assert p2["value_num"] == pytest.approx(5_000_000.0)
    assert p2["unit"] == "CNY"

    p3 = claim_metrics.parse_metric_assertion(
        "[2025] {Metric: Market_Share} [[Vendor_Winning]] 18.5% (Source: [[Source_Report]])",
        claim_id="c3", domain="Medical_IT",
    )
    assert p3["value_num"] == pytest.approx(18.5)
    assert p3["unit"] == "pct"

    p4 = claim_metrics.parse_metric_assertion(
        "[2025] {Metric: Public_Cloud_Deployment_Ratio} [[Vendor_Winning]] 42.5% (Source: [[Source_Cloud]])",
        claim_id="c4", domain="Medical_IT",
    )
    assert p4["value_num"] == pytest.approx(0.425)
    assert p4["unit"] == "ratio"

    p5 = claim_metrics.parse_metric_assertion(
        "[2025] {Metric: GPU_Infrastructure_Cost_CNY} [[Vendor_X]] 2.5M (Source: [[Source_GPU]])",
        claim_id="c5", domain="Artificial_Intelligence",
    )
    assert p5["value_num"] == pytest.approx(2_500_000.0)

    # Seed claims table with a YoY pair and a contradicting pair from distinct sources.
    conn = db_store.get_connection()
    rows = [
        ("cl_2024", "[2024] {Metric: MedIT_Revenue} [[Vendor_Alpha]] 1.0亿元 (Source: [[Source_A2024]])", "active", {"domain": "Medical_IT", "source_page": "Source_A2024"}),
        ("cl_2025_a", "[2025] {Metric: MedIT_Revenue} [[Vendor_Alpha]] 1.2亿元 (Source: [[Source_A2025]])", "active", {"domain": "Medical_IT", "source_page": "Source_A2025"}),
        ("cl_2025_b", "[2025] {Metric: MedIT_Revenue} [[Vendor_Alpha]] 1.5亿元 (Source: [[Source_B2025]])", "active", {"domain": "Medical_IT", "source_page": "Source_B2025"}),
    ]
    with db_store.transaction():
        for cid, ctext, status, data in rows:
            conn.execute(
                "INSERT INTO claims (claim_id, claim_text, status, data_json, updated_at) VALUES (?, ?, ?, ?, ?)",
                (cid, ctext, status, json.dumps(data, ensure_ascii=False), "2026-01-01T00:00:00+00:00"),
            )

    sync_res = claim_metrics.sync_claim_metrics()
    assert sync_res["parsed_rows"] == 3

    # Mandatory domain scope
    with pytest.raises(ValueError, match="domain"):
        claim_metrics.query_metrics()

    # Aggregations
    listed = claim_metrics.query_metrics(domain="Medical_IT", agg="list")
    assert listed["row_count"] == 3

    summed = claim_metrics.query_metrics(domain="Medical_IT", agg="sum", group_by="entity")
    assert summed["rows"][0]["value"] == pytest.approx(370_000_000.0)

    averaged = claim_metrics.query_metrics(domain="Medical_IT", agg="avg", group_by="period")
    assert {r["group_key"]: r["value"] for r in averaged["rows"]}["2025"] == pytest.approx(135_000_000.0)

    yoy = claim_metrics.query_metrics(domain="Medical_IT", agg="yoy")
    assert yoy["row_count"] == 1
    assert yoy["rows"][0]["pct_change"] == pytest.approx(35.0)

    # Auto-contradiction detection + idempotency
    conflicts_1 = claim_metrics.detect_metric_contradictions(enqueue_governance=True, dry_run=False)
    assert len(conflicts_1) == 1
    links = conn.execute(
        "SELECT source_id, target_id FROM claim_relation_links WHERE relation = 'contradicts'"
    ).fetchall()
    assert len(links) == 2

    q_items = governance_store.load_governance_queue()["items"]
    assert len([i for i in q_items if i.get("type") == "contradiction"]) == 1

    # Second run is strictly idempotent
    claim_metrics.detect_metric_contradictions(enqueue_governance=True, dry_run=False)
    q_items_2 = governance_store.load_governance_queue()["items"]
    assert len([i for i in q_items_2 if i.get("type") == "contradiction"]) == 1

    # MCP round-trip
    mcp_raw = mcp_server.query_metrics(domain="Medical_IT", agg="list")
    mcp_payload = json.loads(mcp_raw)
    assert mcp_payload["contradictions_flagged"] == 2
    mcp_err = json.loads(mcp_server.query_metrics())
    assert mcp_err["ok"] is False


# ---------------------------------------------------------------------------
# 4. Bi-Temporal Operational Memory
# ---------------------------------------------------------------------------

def test_bitemporal_memory_supersession_and_time_travel(tmp_path, monkeypatch):
    _setup_workspace(tmp_path, monkeypatch)
    conn = db_store.get_connection()

    mem_old = {
        "memory_id": "mem_old",
        "memory_type": "decision",
        "memory_key": "db-engine",
        "domain": "System_Architecture",
        "summary": "Use Postgres for analytics",
        "created_at": "2025-01-01T00:00:00+00:00",
        "valid_from": "2025-01-01T00:00:00+00:00",
        "validity_state": "active",
        "source_claim_id": "cl_db_old",
    }
    mem_new = {
        "memory_id": "mem_new",
        "memory_type": "decision",
        "memory_key": "db-engine",
        "domain": "System_Architecture",
        "summary": "Use DuckDB for analytics",
        "created_at": "2026-01-01T00:00:00+00:00",
        "valid_from": "2026-01-01T00:00:00+00:00",
        "validity_state": "active",
    }
    with db_store.transaction():
        for m in (mem_old, mem_new):
            conn.execute(
                "INSERT INTO operational_memory (memory_id, memory_type, score, status, ttl, data_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    m["memory_id"], m["memory_type"], 0.9, "active", 730.0,
                    json.dumps(m, ensure_ascii=False), m["created_at"],
                ),
            )
        superseded = bitemporal_memory.record_supersession(
            conn,
            new_memory_id="mem_new",
            memory_key="db-engine",
            memory_type="decision",
            effective_at="2026-01-01T00:00:00+00:00",
        )
    assert superseded == ["mem_old"]

    old_row = json.loads(
        conn.execute("SELECT data_json FROM operational_memory WHERE memory_id = 'mem_old'").fetchone()[0]
    )
    assert old_row["validity_state"] == "superseded"
    assert old_row["valid_to"] == "2026-01-01T00:00:00+00:00"

    om_links = conn.execute(
        "SELECT memory_id, relation, target_claim_id FROM om_relation_links WHERE memory_id = 'mem_new'"
    ).fetchall()
    assert len(om_links) == 1
    assert om_links[0]["relation"] == "supersedes_claim_ids"
    assert om_links[0]["target_claim_id"] == "cl_db_old"

    # Time-travel queries via direct API and governance_store facade
    at_2025 = bitemporal_memory.query_memory_as_of(
        "analytics", as_of="2025-06-01", domain="System_Architecture"
    )
    assert [m["memory_id"] for m in at_2025] == ["mem_old"]
    assert at_2025[0]["as_of_state"] == "active_at_snapshot"

    at_2026 = governance_store.search_operational_memory(
        "analytics", domain="System_Architecture", as_of="2026-06-01"
    )
    assert [m["memory_id"] for m in at_2026] == ["mem_new"]


# ---------------------------------------------------------------------------
# 5. Comparative Parallel Query Planner
# ---------------------------------------------------------------------------

def test_comparative_query_planner_and_budget_trimming(monkeypatch):
    assert tool_query.extract_comparison_sides("卫宁健康 vs 东软集团") == ("卫宁健康", "东软集团")
    assert tool_query.extract_comparison_sides("对比 嘉和美康 与 创业慧康") == ("嘉和美康", "创业慧康")
    assert tool_query.extract_comparison_sides("Epic versus Oracle Health") == ("Epic", "Oracle Health")
    assert tool_query.extract_comparison_sides("always review canvas") is None

    monkeypatch.setattr(
        tool_query,
        "assemble_context",
        lambda q, **kw: {
            "budget_max": 4000,
            "wiki_context": "- **Base Page** overview",
            "index_summary": "",
            "purpose": "",
            "retrieval_notes": [],
            "memory_packet": "",
        },
    )
    import vector_lake.tool_search as ts

    monkeypatch.setattr(
        ts,
        "search_vector_lake",
        lambda q, **kw: f"- **{q} Evidence** detail for {q}",
    )
    payload = tool_query.preview_query_context("Epic versus Oracle Health", domain="Medical_IT")
    assert "--- COMPARATIVE EVIDENCE MATRIX ---" in payload
    assert "| Dimension / Source | Epic | Oracle Health |" in payload
    assert "Epic Evidence" in payload
    assert "Oracle Health Evidence" in payload

    # Tight budget drops comparative_matrix gracefully rather than raising
    monkeypatch.setattr(
        tool_query,
        "assemble_context",
        lambda q, **kw: {
            "budget_max": 400,
            "wiki_context": "",
            "index_summary": "",
            "purpose": "",
            "retrieval_notes": [],
            "memory_packet": "",
            "comparative_matrix": "\n\n--- COMPARATIVE EVIDENCE MATRIX ---\n" + ("x" * 1000),
        },
    )
    tight_payload = tool_query.preview_query_context("Epic versus Oracle Health", domain="Medical_IT")
    assert len(tight_payload) <= 400


# ---------------------------------------------------------------------------
# 6. CLI Parser Smoke Test
# ---------------------------------------------------------------------------

def test_d3_cli_subcommands_parse():
    parser = cli_app.build_parser()
    ns_ont = parser.parse_args(["ontology", "--validate", "--json"])
    assert ns_ont.command == "ontology" and ns_ont.validate is True
    ns_conv = parser.parse_args(["convert-source", "raw/a.pdf", "--apply", "--json"])
    assert ns_conv.command == "convert-source" and ns_conv.apply is True
    ns_met = parser.parse_args(["metrics", "--domain", "Medical_IT", "--agg", "yoy", "--json"])
    assert ns_met.command == "metrics" and ns_met.agg == "yoy"


def test_claim_metrics_bracket_key_domain_backfill_and_readonly_dry_run(tmp_path, monkeypatch):
    # 1. Bracketed metric keys normalize cleanly to their controlled key & spec unit.
    parsed = claim_metrics.parse_metric_assertion(
        "{Metric: [EMR_Level]} [[Hospital_X]] 6 (Source: [[Source_Eval]])",
        claim_id="cl_emr",
    )
    assert parsed is not None
    assert parsed["metric_key"] == "EMR_Level"
    assert parsed["unit"] == "level"
    assert parsed["value_num"] == pytest.approx(6.0)

    # 2. Domain backfill from page_index_nodes when claims.data_json omits domain.
    _setup_workspace(tmp_path, monkeypatch)
    conn = db_store.get_connection()
    with db_store.transaction():
        conn.execute(
            "INSERT INTO page_index_nodes (node_key, node_id, title, type, status, domain, topic_cluster, node_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("Hospital_X", "hx", "Hospital X", "entity", "Active", "Medical_IT", "Clinical", "{}"),
        )
        conn.execute(
            "INSERT INTO claims (claim_id, claim_text, status, data_json, updated_at) VALUES (?, ?, ?, ?, ?)",
            (
                "cl_emr_live",
                "[2025] {Metric: [EMR_Level]} [[Hospital_X]] 6 (Source: [[Source_Eval]])",
                "active",
                json.dumps({"locator": {"page_key": "Hospital_X"}, "source_page": "Source_Eval"}),
                "2026-01-01T00:00:00+00:00",
            ),
        )
    sync_dry = claim_metrics.sync_claim_metrics(dry_run=True)
    assert sync_dry["parsed_rows"] == 1
    assert sync_dry["by_domain"] == {"Medical_IT": 1}

    sync_apply = claim_metrics.sync_claim_metrics(dry_run=False)
    assert sync_apply["parsed_rows"] == 1
    queried = claim_metrics.query_metrics(domain="Medical_IT", metric_key="EMR_Level")
    assert queried["row_count"] == 1
    assert queried["rows"][0]["domain"] == "Medical_IT"
    assert queried["rows"][0]["unit"] == "level"

    # 3. Minimal DB without claim_metrics/change_log/document_locators: dry-run & query perform zero DDL.
    import sqlite3

    min_db = tmp_path / "minimal.db"
    mconn = sqlite3.connect(str(min_db))
    mconn.execute("CREATE TABLE claims (claim_id TEXT PRIMARY KEY, claim_text TEXT, status TEXT, data_json TEXT, updated_at TEXT)")
    mconn.execute(
        "INSERT INTO claims VALUES (?, ?, ?, ?, ?)",
        ("c_min", "{Metric: [CHI_Level]} [[Hospital_Y]] 5 (Source: [[Source_CHI]])", "active", "{}", "2026-01-01T00:00:00+00:00"),
    )
    mconn.commit()
    mconn.close()

    monkeypatch.setenv("VECTOR_LAKE_DB_PATH", str(min_db))
    assert claim_metrics.sync_claim_metrics(dry_run=True)["parsed_rows"] == 1
    assert claim_metrics.detect_metric_contradictions(dry_run=True) == []
    assert claim_metrics.query_metrics(domain="Medical_IT")["row_count"] == 0

    check = sqlite3.connect(str(min_db))
    tables = {r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    check.close()
    assert tables == {"claims"}


def test_bitemporal_domain_join_and_supersession_backfill(tmp_path, monkeypatch):
    _setup_workspace(tmp_path, monkeypatch)
    conn = db_store.get_connection()

    # 1. Domain/cluster join via operational_memory_index -> page_index_nodes
    with db_store.transaction():
        conn.execute(
            "INSERT INTO page_index_nodes (node_key, node_id, title, type, status, domain, topic_cluster, node_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("Concept_HIS", "his", "HIS", "concept", "Active", "Medical_IT", "Clinical", "{}"),
        )
        old_data = {
            "memory_id": "om_old",
            "memory_type": "fact",
            "memory_key": "his-arch",
            "text": "Legacy monolith HIS deployment",
            "source_page": "Concept_HIS.md",
            "source_claim_id": "cl_his_old",
            "created_at": "2025-01-01",
            "validity_state": "superseded",
            "superseded_by": "om_new",
            "updated_at": "2025-06-01T00:00:00+00:00",
        }
        new_data = {
            "memory_id": "om_new",
            "memory_type": "fact",
            "memory_key": "his-arch",
            "text": "Decoupled HIS deployment",
            "source_page": "Concept_HIS.md",
            "source_claim_id": "cl_his_new",
            "created_at": "2026-01-01",
            "validity_state": "active",
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
        orphan_data = {
            "memory_id": "om_orphan",
            "memory_type": "fact",
            "memory_key": "his-orphan",
            "text": "Orphaned superseded entry",
            "source_page": "Concept_HIS.md",
            "source_claim_id": "cl_his_orphan",
            "created_at": "2025-01-01",
            "validity_state": "superseded",
            "superseded_by": "om_missing",
            "updated_at": "2025-02-01T00:00:00+00:00",
        }
        for mid, payload, st, upd in (
            ("om_old", old_data, "Active", "2025-06-01T00:00:00+00:00"),
            ("om_new", new_data, "Active", "2026-01-01T00:00:00+00:00"),
            ("om_orphan", orphan_data, "Active", "2025-02-01T00:00:00+00:00"),
        ):
            conn.execute(
                "INSERT INTO operational_memory (memory_id, memory_type, score, status, ttl, data_json, updated_at) "
                "VALUES (?, 'fact', 0.8, ?, 365.0, ?, ?)",
                (mid, st, json.dumps(payload, ensure_ascii=False), upd),
            )
        # Clear gram dirty rows seeded by INSERT so we verify backfill leaves gram dirty untouched.
        conn.execute("DELETE FROM operational_memory_gram_dirty")

    # Domain join resolves Medical_IT + Clinical without data_json.domain
    hits_2026 = bitemporal_memory.query_memory_as_of(
        "HIS", as_of="2026-06-01", domain="Medical_IT", cluster="Clinical"
    )
    assert [h["memory_id"] for h in hits_2026] == ["om_new"]

    # Dry-run reports exact counts and makes zero DB writes
    dry = bitemporal_memory.backfill_bitemporal_supersessions(dry_run=True)
    assert dry["total_superseded"] == 2
    assert dry["matched_with_replacement"] == 1
    assert dry["orphaned_without_replacement"] == 1
    assert dry["would_update_superseded_rows"] == 1
    assert dry["would_update_replacement_rows"] == 1
    assert dry["would_create_relation_links"] == 1
    assert conn.execute("SELECT COUNT(*) FROM om_relation_links").fetchone()[0] == 0

    # Apply populates valid_to + om_relation_links, leaves orphan untouched, leaves gram dirty at 0
    applied = bitemporal_memory.backfill_bitemporal_supersessions(dry_run=False, create_backup=False)
    assert applied["updated_superseded_rows"] == 1
    assert applied["updated_replacement_rows"] == 1
    assert applied["created_relation_links"] == 1
    assert applied["om_relation_links_total"] == 1
    assert applied["gram_dirty_docs"] == 0

    old_after = json.loads(
        conn.execute("SELECT data_json FROM operational_memory WHERE memory_id = 'om_old'").fetchone()[0]
    )
    assert old_after["valid_to"] == "2026-01-01"
    orphan_after = json.loads(
        conn.execute("SELECT data_json FROM operational_memory WHERE memory_id = 'om_orphan'").fetchone()[0]
    )
    assert orphan_after.get("valid_to") is None

    # Historical as_of query now recovers om_old cleanly
    hits_2025 = bitemporal_memory.query_memory_as_of(
        "HIS", as_of="2025-06-01", domain="Medical_IT", cluster="Clinical"
    )
    assert [h["memory_id"] for h in hits_2025] == ["om_old"]

    # Second run is strictly idempotent
    second = bitemporal_memory.backfill_bitemporal_supersessions(dry_run=False, create_backup=False)
    assert second["updated_superseded_rows"] == 0
    assert second["updated_replacement_rows"] == 0
    assert second["already_populated"] == 1

    # CLI parser smoke test
    parser = cli_app.build_parser()
    ns = parser.parse_args(["bitemporal-backfill", "--apply", "--json"])
    assert ns.command == "bitemporal-backfill" and ns.apply is True
