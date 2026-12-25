"""D4 verification tests: Workbench backend, SEP-1865 MCP App protocol, config profiles & lifecycle CLI."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastmcp import Client

from vector_lake import cli_app, config_profiles, db_store, mcp_server, workbench_backend


def _seed_governance(conn) -> None:
    rows = [
        ("gov_p1", {"item_id": "gov_p1", "type": "community_naming", "status": "pending", "title": "Name cluster 1", "description": "desc 1", "affected_pages": ["Concept_A.md"]}, "2026-12-01T00:00:00+00:00"),
        ("gov_p2", {"item_id": "gov_p2", "type": "community_naming", "status": "pending", "title": "Name cluster 2", "description": "desc 2"}, "2026-12-02T00:00:00+00:00"),
        ("gov_u1", {"item_id": "gov_u1", "type": "suggestion", "title": "Legacy untyped item", "description": "no status"}, "2026-12-03T00:00:00+00:00"),
        ("gov_m1", {"item_id": "gov_m1", "type": "merge", "status": "pending", "title": "Merge pair", "affected_pages": ["Concept_A.md", "Concept_B.md"]}, "2026-12-04T00:00:00+00:00"),
        ("gov_r1", {"item_id": "gov_r1", "type": "merge", "status": "resolved", "title": "Done merge"}, "2026-11-01T00:00:00+00:00"),
        ("gov_s1", {"item_id": "gov_s1", "type": "community_naming", "status": "superseded", "title": "Old naming"}, "2026-11-02T00:00:00+00:00"),
    ]
    with db_store.transaction():
        for item_id, payload, ts in rows:
            conn.execute(
                "INSERT INTO governance_queue(item_id, data_json, updated_at) VALUES (?, ?, ?)",
                (item_id, json.dumps(payload), ts),
            )


def test_workbench_backend_summary_clustering_untyped_and_actions(isolated_memory):
    db_store.init_db()
    conn = db_store.get_connection()
    _seed_governance(conn)

    # Summary & clustering
    pending = workbench_backend.governance_queue_summary(status="pending", limit=20)
    assert pending["counts_by_status"]["pending"] == 3
    assert pending["counts_by_status"]["untyped"] == 1
    assert pending["total_matching"] == 3
    cluster_keys = {c["cluster_key"] for c in pending["clusters"]}
    assert "community_naming:auto" in cluster_keys

    untyped = workbench_backend.governance_queue_summary(status="untyped", limit=20)
    assert untyped["total_matching"] == 1
    assert untyped["items"][0]["item_id"] == "gov_u1"

    # Batch merge MUST be refused
    bad_batch = workbench_backend.apply_workbench_action(item_ids=["gov_m1", "gov_p1"], resolution="merge")
    assert bad_batch["ok"] is False and bad_batch["code"] == "BATCH_UNSAFE_RESOLUTION"

    # Merge with stale expected_versions MUST return VERSION_CONFLICT
    conflict = workbench_backend.apply_workbench_action(
        item_ids=["gov_m1"],
        resolution="merge",
        expected_versions={"Concept_A": "stale_hash_000"},
    )
    assert conflict["ok"] is False and conflict["code"] == "VERSION_CONFLICT"

    # Batch skip on pending + legacy untyped items succeeds
    ok_skip = workbench_backend.apply_workbench_action(
        item_ids=["gov_p1", "gov_p2", "gov_u1"],
        resolution="skip",
    )
    assert ok_skip["ok"] is True
    assert set(ok_skip["resolved"]) == {"gov_p1", "gov_p2", "gov_u1"}

    # Archive dry-run vs apply
    dry = workbench_backend.archive_terminal_governance_items(dry_run=True)
    assert dry["dry_run"] is True and dry["eligible_count"] >= 5 and dry["archived_count"] == 0
    applied = workbench_backend.archive_terminal_governance_items(dry_run=False, limit=10)
    assert applied["dry_run"] is False and applied["archived_count"] == dry["eligible_count"]
    archived_rows = conn.execute("SELECT COUNT(*) FROM governance_queue_archive").fetchone()[0]
    assert archived_rows == dry["eligible_count"]


def test_workbench_inspect_enforces_exclude_paths(isolated_memory, monkeypatch):
    db_store.init_db()
    conn = db_store.get_connection()
    raw_secret = isolated_memory / "raw" / "stocks" / "secret.md"
    raw_secret.parent.mkdir(parents=True, exist_ok=True)
    raw_secret.write_text("PRIVATE HOLDINGS", encoding="utf-8")

    with db_store.transaction():
        conn.execute(
            "INSERT INTO governance_queue(item_id, data_json, updated_at) VALUES (?, ?, ?)",
            ("gov_excl", json.dumps({
                "item_id": "gov_excl",
                "type": "evidence-gap",
                "status": "pending",
                "title": "Excluded source check",
                "source_path": str(raw_secret),
            }), "2026-12-05T00:00:00+00:00"),
        )
    monkeypatch.setattr(workbench_backend, "load_config", lambda: {"exclude_paths": ["stocks/"]})
    detail = workbench_backend.inspect_governance_item("gov_excl")
    assert detail["ok"] is True
    assert detail["provenance_status"] == "excluded"
    assert "PRIVATE HOLDINGS" not in detail["raw_preview"]


def test_mcp_app_resource_metadata_and_roundtrip(isolated_memory):
    db_store.init_db()
    _seed_governance(db_store.get_connection())

    async def run():
        async with Client(mcp_server.mcp) as client:
            resources = await client.list_resources()
            wb_res = next(r for r in resources if str(r.uri) == mcp_server.WORKBENCH_URI)
            assert wb_res.mime_type == "text/html;profile=mcp-app"

            html_blocks = await client.read_resource(mcp_server.WORKBENCH_URI)
            html_text = html_blocks[0].text
            assert "KnowWeave Workbench" in html_text
            assert "ui/initialize" in html_text

            tools = {t.name: t for t in await client.list_tools()}
            assert "open_workbench" in tools
            assert tools["open_workbench"].meta["ui"]["resourceUri"] == mcp_server.WORKBENCH_URI
            assert tools["workbench_query_data"].meta["ui"]["visibility"] == ["app"]
            assert tools["workbench_apply_action"].meta["ui"]["visibility"] == ["app"]

            opened = await client.call_tool("open_workbench", {})
            assert opened.structured_content is not None
            assert opened.structured_content["governance"]["counts_by_status"]["pending"] == 3

            q_out = await client.call_tool("workbench_query_data", {"action": "governance", "status": "untyped"})
            assert q_out.structured_content["total_matching"] == 1

    asyncio.run(run())


def test_config_profiles_and_lifecycle_cli(tmp_path, capsys, monkeypatch):
    mem_dir = tmp_path / "fresh_mem"
    cfg_path = tmp_path / "config.json"

    # init creates BOM-less UTF-8 config.json + raw/ + purpose.md
    res = config_profiles.init_workspace(mem_dir, backend="agy", profile="local-standard", config_path=cfg_path)
    assert res["ok"] is True
    raw_bytes = cfg_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "config.json must be BOM-less UTF-8"
    parsed = json.loads(raw_bytes.decode("utf-8"))
    assert parsed["profile"] == "local-standard"
    assert (mem_dir / "raw").is_dir()
    assert (mem_dir / "purpose.md").is_file()

    # Refuses to overwrite without force=True
    with pytest.raises(FileExistsError):
        config_profiles.init_workspace(mem_dir, config_path=cfg_path, force=False)

    # apply_profile respects explicit operator overrides
    env = {"VECTOR_LAKE_DISPATCH_BATCH_SIZE": "3"}
    config_profiles.apply_profile("daemon-strict", env)
    assert env["VECTOR_LAKE_DISPATCH_BATCH_SIZE"] == "3"
    assert env["VECTOR_LAKE_RUNNER_STRICT"] == "1"

    # CLI up --dry-run and status --json parse cleanly
    monkeypatch.setenv("VECTOR_LAKE_MEMORY_DIR", str(mem_dir))
    monkeypatch.setenv("VECTOR_LAKE_DB_PATH", str(mem_dir / "wiki" / ".meta" / "vector_lake.db"))
    monkeypatch.setattr("sys.argv", ["cli.py", "up", "--profile", "readonly", "--dry-run"])
    rc_up = cli_app.main()
    assert rc_up in (None, 0)
    up_out = json.loads(capsys.readouterr().out)
    assert up_out["dry_run"] is True and up_out["profile"] == "readonly"

    monkeypatch.setattr("sys.argv", ["cli.py", "status", "--json"])
    rc_st = cli_app.main()
    assert rc_st in (None, 0)
    st_out = json.loads(capsys.readouterr().out)
    assert "runtime" in st_out and "governance" in st_out
