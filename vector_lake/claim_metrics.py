"""Typed ``claim_metrics`` SQL engine & automatic contradiction detector.

Parses structured ``{Metric: <Key>}`` assertions out of canonical ``claims``,
normalizes Chinese/English numeric scales and units into ``claim_metrics``,
supports deterministic domain-scoped SQL aggregations (``list``, ``sum``,
``avg``, ``min``, ``max``, ``count``, ``yoy``), and detects conflicting numeric
claims across distinct sources to populate ``claim_relation_links`` and the
governance queue idempotently.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any

from vector_lake import ontology_registry
from vector_lake.db_store import get_connection, get_db_path, init_db, transaction
from vector_lake.schema_validator import METRIC_ASSERTION
from vector_lake.wiki_utils import entity_identity_key

_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]")
_SOURCE_ANCHOR_RE = re.compile(r"\(Source:\s*\[\[(Source_[^\]|#]+)")
_PERIOD_RE = re.compile(r"\[(\d{4}(?:-Q[1-4]|-\d{2}(?:-\d{2})?)?)\]")
_DATE_NORM_RE = re.compile(r"^(\d{4}(?:-Q[1-4]|-\d{2}(?:-\d{2})?)?)")
_NUM_UNIT_RE = re.compile(
    r"(?<![A-Za-z0-9_])(-?\d[\d,]*(?:\.\d+)?)\s*"
    r"(千万元|百万元|亿元|万元|亿|万|billion|million|thousand|req/s|rps|days|天|ms|%|元|cny|usd|个|家|项|例|b|m|k|s)?",
    re.IGNORECASE,
)

_SCALE_MAP: dict[str, tuple[float, str | None]] = {
    "亿元": (1e8, "CNY"),
    "亿": (1e8, None),
    "千万元": (1e7, "CNY"),
    "百万元": (1e6, "CNY"),
    "万元": (1e4, "CNY"),
    "万": (1e4, None),
    "billion": (1e9, None),
    "b": (1e9, None),
    "million": (1e6, None),
    "m": (1e6, None),
    "thousand": (1e3, None),
    "k": (1e3, None),
    "元": (1.0, "CNY"),
    "cny": (1.0, "CNY"),
    "usd": (1.0, "USD"),
    "days": (1.0, "days"),
    "天": (1.0, "days"),
    "ms": (1.0, "ms"),
    "s": (1.0, "s"),
    "rps": (1.0, "req/s"),
    "req/s": (1.0, "req/s"),
    "%": (1.0, "pct"),
    "个": (1.0, "count"),
    "家": (1.0, "count"),
    "项": (1.0, "count"),
    "例": (1.0, "count"),
}

_ALLOWED_AGGS = frozenset({"list", "sum", "avg", "min", "max", "count", "yoy"})
_ALLOWED_GROUPS = {
    "entity": "entity_key",
    "period": "period",
    "domain": "domain",
    "metric": "metric_key",
}
_MAX_SCOPE_DOMAINS = 8


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_period(raw_period: str) -> str:
    text = str(raw_period or "").strip()
    if not text or text.lower() in ("unknown", "unknown date", "none"):
        return ""
    match = _DATE_NORM_RE.match(text)
    return match.group(1) if match else ""


def _strip_non_value_spans(text: str) -> str:
    """Remove bracketed dates, source anchors, metric tags, and wikilinks before scanning numbers."""
    cleaned = METRIC_ASSERTION.sub(" ", text)
    cleaned = re.sub(r"\(Source:[^)]*\)", " ", cleaned)
    cleaned = _PERIOD_RE.sub(" ", cleaned)
    cleaned = _WIKILINK_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\[[A-Za-z_ -]+\]", " ", cleaned)
    return cleaned


def _clean_entity_key(raw: str) -> str:
    name = str(raw or "").strip()
    if name.endswith(".md"):
        name = name[:-3]
    if not name:
        return ""
    return entity_identity_key(name)


def parse_metric_assertion(
    claim_text: str,
    *,
    claim_id: str = "",
    domain: str = "",
    event_date: str = "",
    source_page: str = "",
    support_status: str = "declared-source",
) -> dict[str, Any] | None:
    """Parse a ``{Metric: <Key>}`` claim line into a typed metric row dict."""
    text = str(claim_text or "").strip()
    if not text:
        return None
    metric_match = METRIC_ASSERTION.search(text)
    if not metric_match:
        return None
    metric_key = metric_match.group(1).strip().strip("[]").strip()
    if not metric_key:
        return None

    spec = ontology_registry.metric_spec(metric_key) or {
        "unit": "unit",
        "kind": "numeric",
        "conflict_threshold": 0.05,
    }

    # Entity key: prefer first non-Source wikilink after {Metric: ...}, else anywhere.
    after_metric = text[metric_match.end() :]
    entity_candidates = [
        link.strip()
        for link in _WIKILINK_RE.findall(after_metric)
        if not link.strip().startswith("Source_")
    ]
    if not entity_candidates:
        entity_candidates = [
            link.strip()
            for link in _WIKILINK_RE.findall(text)
            if not link.strip().startswith("Source_")
        ]
    entity_key = _clean_entity_key(entity_candidates[0]) if entity_candidates else ""

    source_match = _SOURCE_ANCHOR_RE.search(text)
    source_key = source_match.group(1).strip() if source_match else str(source_page or "").strip()
    if source_key.endswith(".md"):
        source_key = source_key[:-3]

    period_match = _PERIOD_RE.search(text)
    period = _normalize_period(period_match.group(1) if period_match else event_date)

    # Prefer numbers appearing after {Metric: ...} so leading list/date digits do not win.
    scan_text = _strip_non_value_spans(after_metric)
    num_match = _NUM_UNIT_RE.search(scan_text)
    if not num_match:
        scan_text = _strip_non_value_spans(text)
        num_match = _NUM_UNIT_RE.search(scan_text)
    if not num_match:
        return None

    raw_num_str = num_match.group(1).replace(",", "")
    raw_unit_token = (num_match.group(2) or "").strip()
    try:
        base_val = float(raw_num_str)
    except ValueError:
        return None

    scale_key = raw_unit_token.lower()
    multiplier, inferred_unit = _SCALE_MAP.get(scale_key, (1.0, None))
    value_num = base_val * multiplier
    unit = inferred_unit or spec["unit"]

    if scale_key == "%" and spec.get("kind") == "ratio":
        value_num = base_val / 100.0
        unit = "ratio"
    elif scale_key in ("亿", "万", "b", "m", "k", "billion", "million", "thousand") and spec.get("unit") == "CNY":
        unit = "CNY"

    raw_value = f"{num_match.group(1)}{raw_unit_token}".strip()
    canon_domain = ontology_registry.canonical_domain(domain) if domain else ""
    row_id = hashlib.sha256(
        f"{claim_id}|{metric_key}|{entity_key}|{period}|{raw_value}".encode("utf-8")
    ).hexdigest()[:24]

    return {
        "metric_row_id": row_id,
        "claim_id": str(claim_id or ""),
        "entity_key": entity_key,
        "metric_key": metric_key,
        "value_num": float(value_num),
        "raw_value": raw_value,
        "unit": unit,
        "period": period,
        "domain": canon_domain,
        "source_key": source_key,
        "support_status": str(support_status or "declared-source"),
        "updated_at": _utc_now(),
    }


def _safe_json_loads(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def _open_readonly_connection() -> sqlite3.Connection | None:
    """Open the SQLite database strictly read-only (``?mode=ro``) with zero DDL/WAL side effects."""
    db_path = get_db_path()
    if not db_path.exists():
        return None
    uri = "file:" + str(db_path).replace("\\", "/") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def sync_claim_metrics(conn=None, *, dry_run: bool = False) -> dict[str, Any]:
    """Scan ``claims`` containing ``{Metric:`` and upsert parsed rows into ``claim_metrics``.

    When ``dry_run=True`` and ``conn`` is not supplied, opens the DB via
    ``?mode=ro`` so zero DDL or WAL writes occur. Backfills missing
    ``claims.data_json.domain`` from ``page_index_nodes`` via ``f_page_key`` /
    ``f_source_page`` when available.
    """
    own_conn = conn is None
    close_ro = False
    if own_conn:
        if dry_run:
            conn = _open_readonly_connection()
            if conn is None:
                return {
                    "scanned_claims": 0,
                    "parsed_rows": 0,
                    "skipped_claims": 0,
                    "by_domain": {},
                    "dry_run": True,
                }
            close_ro = True
        else:
            init_db()
            conn = get_connection()

    try:
        if not _table_exists(conn, "claims"):
            return {
                "scanned_claims": 0,
                "parsed_rows": 0,
                "skipped_claims": 0,
                "by_domain": {},
                "dry_run": bool(dry_run),
            }

        has_page_nodes = _table_exists(conn, "page_index_nodes")
        rows = None
        if has_page_nodes:
            try:
                rows = conn.execute(
                    "SELECT c.claim_id, c.claim_text, c.status, c.data_json, c.updated_at, "
                    "COALESCE(NULLIF(p1.domain, ''), NULLIF(p2.domain, ''), NULLIF(p3.domain, ''), '') AS joined_domain "
                    "FROM claims c "
                    "LEFT JOIN page_index_nodes p1 ON p1.node_key = c.f_page_key "
                    "LEFT JOIN page_index_nodes p2 ON p2.node_key = REPLACE(c.f_page_key, '.md', '') "
                    "LEFT JOIN page_index_nodes p3 ON p3.node_key = REPLACE(c.f_source_page, '.md', '') "
                    "WHERE c.claim_text LIKE '%{Metric:%'"
                ).fetchall()
            except sqlite3.OperationalError:
                rows = None
        if rows is None:
            rows = conn.execute(
                "SELECT claim_id, claim_text, status, data_json, updated_at, '' AS joined_domain "
                "FROM claims WHERE claim_text LIKE '%{Metric:%'"
            ).fetchall()

        parsed_rows: list[dict[str, Any]] = []
        skipped = 0
        domain_counts: Counter[str] = Counter()
        for row in rows:
            data = _safe_json_loads(row["data_json"])
            domain = str(data.get("domain") or "").strip() or str(row["joined_domain"] or "").strip()
            if not domain and has_page_nodes:
                locator = data.get("locator")
                loc_key = str(locator.get("page_key") if isinstance(locator, dict) else "").strip()
                src_key = str(data.get("source_page") or "").strip()
                for cand in (loc_key, loc_key.removesuffix(".md"), src_key, src_key.removesuffix(".md")):
                    if not cand:
                        continue
                    hit = conn.execute(
                        "SELECT domain FROM page_index_nodes WHERE node_key = ?",
                        (cand,),
                    ).fetchone()
                    if hit and str(hit["domain"] or "").strip():
                        domain = str(hit["domain"]).strip()
                        break
            event_date = str(data.get("event_date") or data.get("period") or "")
            source_page = str(data.get("source_page") or "")
            support_status = str(data.get("support_status") or data.get("evidence_support") or "declared-source")
            parsed = parse_metric_assertion(
                row["claim_text"] or "",
                claim_id=row["claim_id"],
                domain=domain,
                event_date=event_date,
                source_page=source_page,
                support_status=support_status,
            )
            if parsed is None:
                skipped += 1
            else:
                parsed_rows.append(parsed)
                domain_counts[parsed["domain"] or "<empty>"] += 1

        if not dry_run:
            def _apply() -> None:
                conn.execute(
                    "DELETE FROM claim_metrics WHERE claim_id NOT IN (SELECT claim_id FROM claims)"
                )
                if parsed_rows:
                    conn.executemany(
                        """
                        INSERT INTO claim_metrics (
                            metric_row_id, claim_id, entity_key, metric_key, value_num,
                            raw_value, unit, period, domain, source_key, support_status, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(metric_row_id) DO UPDATE SET
                            entity_key = excluded.entity_key,
                            metric_key = excluded.metric_key,
                            value_num = excluded.value_num,
                            raw_value = excluded.raw_value,
                            unit = excluded.unit,
                            period = excluded.period,
                            domain = excluded.domain,
                            source_key = excluded.source_key,
                            support_status = excluded.support_status,
                            updated_at = excluded.updated_at
                        """,
                        [
                            (
                                p["metric_row_id"], p["claim_id"], p["entity_key"], p["metric_key"],
                                p["value_num"], p["raw_value"], p["unit"], p["period"],
                                p["domain"], p["source_key"], p["support_status"], p["updated_at"],
                            )
                            for p in parsed_rows
                        ],
                    )

            if own_conn:
                with transaction():
                    _apply()
            else:
                _apply()

        return {
            "scanned_claims": len(rows),
            "parsed_rows": len(parsed_rows),
            "skipped_claims": skipped,
            "by_domain": dict(domain_counts),
            "dry_run": bool(dry_run),
        }
    finally:
        if close_ro:
            conn.close()


def _append_contradicts_to_claim(conn, claim_id: str, peer_id: str) -> None:
    row = conn.execute("SELECT data_json FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
    if row is None:
        return
    data = _safe_json_loads(row["data_json"])
    existing = [str(x) for x in (data.get("contradicts") or []) if x]
    if peer_id not in existing:
        existing.append(peer_id)
        data["contradicts"] = existing
        conn.execute(
            "UPDATE claims SET data_json = ?, updated_at = ? WHERE claim_id = ?",
            (json.dumps(data, ensure_ascii=False), _utc_now(), claim_id),
        )


def detect_metric_contradictions(
    conn=None,
    *,
    relative_threshold: float | None = None,
    enqueue_governance: bool = True,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Detect conflicting numeric metric claims across distinct sources.

    When ``dry_run=False``, updates ``claims.data_json['contradicts']`` (which
    triggers ``claim_relation_links`` rebuilds), inserts the directed links, and
    idempotently enqueues ``contradiction`` items into ``governance_queue``.
    """
    own_conn = conn is None
    close_ro = False
    if own_conn:
        if dry_run:
            conn = _open_readonly_connection()
            if conn is None:
                return []
            close_ro = True
        else:
            init_db()
            conn = get_connection()

    try:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT metric_row_id, claim_id, entity_key, metric_key, value_num, "
                "raw_value, unit, period, domain, source_key FROM claim_metrics "
                "WHERE entity_key != '' AND metric_key != '' "
                "ORDER BY entity_key, metric_key, period, claim_id"
            ).fetchall()
        ]
    except sqlite3.OperationalError:
        if dry_run:
            return []
        raise
    finally:
        if close_ro:
            conn.close()

    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        groups[(row["entity_key"], row["metric_key"], row["period"])].append(row)

    conflicts: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str, str, str, str]] = set()
    for (entity_key, metric_key, period), items in groups.items():
        if len(items) < 2:
            continue
        spec = ontology_registry.metric_spec(metric_key) or {}
        threshold = (
            float(relative_threshold)
            if relative_threshold is not None
            else float(spec.get("conflict_threshold", 0.05))
        )
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                a, b = items[i], items[j]
                if a["claim_id"] == b["claim_id"]:
                    continue
                if a["source_key"] and b["source_key"] and a["source_key"] == b["source_key"]:
                    continue
                if a["unit"] != b["unit"]:
                    continue
                c_a, c_b = sorted((a["claim_id"], b["claim_id"]))
                pair_key = (entity_key, metric_key, period, c_a, c_b)
                if pair_key in seen_pairs:
                    continue
                denom = max(abs(a["value_num"]), abs(b["value_num"]), 1e-9)
                rel_delta = abs(a["value_num"] - b["value_num"]) / denom
                if rel_delta >= threshold:
                    seen_pairs.add(pair_key)
                    if a["claim_id"] <= b["claim_id"]:
                        left, right = a, b
                    else:
                        left, right = b, a
                    conflicts.append({
                        "dedupe_key": f"metric_conflict:{entity_key}:{metric_key}:{period}:{left['claim_id']}:{right['claim_id']}",
                        "entity_key": entity_key,
                        "metric_key": metric_key,
                        "period": period,
                        "domain": left["domain"] or right["domain"],
                        "claim_a": left["claim_id"],
                        "claim_b": right["claim_id"],
                        "value_a": left["value_num"],
                        "value_b": right["value_num"],
                        "raw_a": left["raw_value"],
                        "raw_b": right["raw_value"],
                        "unit": left["unit"],
                        "source_a": left["source_key"],
                        "source_b": right["source_key"],
                        "relative_delta": round(rel_delta, 6),
                        "threshold": threshold,
                    })

    if not dry_run and conflicts:
        def _persist_links() -> None:
            for c in conflicts:
                _append_contradicts_to_claim(conn, c["claim_a"], c["claim_b"])
                _append_contradicts_to_claim(conn, c["claim_b"], c["claim_a"])
                conn.execute(
                    "INSERT OR IGNORE INTO claim_relation_links (source_id, relation, target_id) "
                    "VALUES (?, 'contradicts', ?)",
                    (c["claim_a"], c["claim_b"]),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO claim_relation_links (source_id, relation, target_id) "
                    "VALUES (?, 'contradicts', ?)",
                    (c["claim_b"], c["claim_a"]),
                )

        if own_conn:
            with transaction():
                _persist_links()
        else:
            _persist_links()

        if enqueue_governance:
            from vector_lake import governance_store

            with governance_store.governance_queue_session():
                queue = governance_store.load_governance_queue()
                existing_keys = {
                    str(item.get("dedupe_key") or "")
                    for item in (queue.get("items") or [])
                    if item.get("type") == "contradiction"
                }
                to_add: list[dict[str, Any]] = []
                now_iso = _utc_now()
                for c in conflicts:
                    if c["dedupe_key"] in existing_keys:
                        continue
                    import uuid

                    to_add.append({
                        "item_id": f"gov_{uuid.uuid4().hex[:12]}",
                        "type": "contradiction",
                        "dedupe_key": c["dedupe_key"],
                        "title": f"Metric conflict: {c['entity_key']} {c['metric_key']} ({c['period'] or 'unspecified'})",
                        "description": (
                            f"{c['raw_a']} ({c['source_a'] or c['claim_a']}) vs "
                            f"{c['raw_b']} ({c['source_b'] or c['claim_b']}), "
                            f"relative delta={c['relative_delta']:.1%} (threshold={c['threshold']:.1%})."
                        ),
                        "created_at": now_iso,
                        "status": "pending",
                        "source": "claim_metrics",
                        "search_queries": [c["entity_key"], c["metric_key"]],
                        "affected_pages": [s for s in (c["source_a"], c["source_b"]) if s],
                    })
                if to_add:
                    queue.setdefault("items", []).extend(to_add)
                    governance_store.save_governance_queue(queue)

    return conflicts


def _resolve_scope_domains(domain: str = "", domains: list[str] | None = None) -> list[str]:
    raw_list: list[str] = []
    if domain and str(domain).strip():
        raw_list.append(str(domain).strip())
    if domains:
        for d in domains:
            if d and str(d).strip():
                raw_list.append(str(d).strip())
    resolved: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        canon = ontology_registry.canonical_domain(item)
        if canon and canon not in seen:
            seen.add(canon)
            resolved.append(canon)
    if len(resolved) > _MAX_SCOPE_DOMAINS:
        raise ValueError(f"At most {_MAX_SCOPE_DOMAINS} domains may be queried at once.")
    if not resolved:
        raise ValueError(
            "query_metrics requires an explicit non-empty domain or domains allowlist."
        )
    return resolved


def query_metrics(
    *,
    domain: str = "",
    domains: list[str] | None = None,
    metric_key: str = "",
    entity_key: str = "",
    period_from: str = "",
    period_to: str = "",
    agg: str = "list",
    group_by: str = "entity",
    limit: int = 50,
) -> dict[str, Any]:
    """Run a domain-scoped deterministic SQL query over ``claim_metrics``."""
    scope_domains = _resolve_scope_domains(domain=domain, domains=domains)
    agg_mode = str(agg or "list").strip().lower()
    if agg_mode not in _ALLOWED_AGGS:
        raise ValueError(f"Invalid agg '{agg}'. Allowed: {sorted(_ALLOWED_AGGS)}")
    group_mode = str(group_by or "entity").strip().lower()
    if group_mode not in _ALLOWED_GROUPS:
        raise ValueError(f"Invalid group_by '{group_by}'. Allowed: {sorted(_ALLOWED_GROUPS)}")
    eff_limit = max(1, min(int(limit or 50), 500))

    # Match both canonical domains and any registered alias spellings pointing to them.
    aliases = ontology_registry.domain_aliases()
    sql_domains = set(scope_domains)
    for alias, target in aliases.items():
        if target in scope_domains:
            sql_domains.add(alias)

    placeholders = ",".join("?" for _ in sql_domains)
    where_parts = [f"domain IN ({placeholders})"]
    params: list[Any] = sorted(sql_domains)

    if metric_key and str(metric_key).strip():
        where_parts.append("metric_key = ?")
        params.append(str(metric_key).strip())
    if entity_key and str(entity_key).strip():
        norm_entity = _clean_entity_key(entity_key)
        where_parts.append("(entity_key = ? OR entity_key LIKE ?)")
        params.extend([norm_entity, f"%{norm_entity}%"])
    if period_from and str(period_from).strip():
        where_parts.append("period >= ?")
        params.append(str(period_from).strip())
    if period_to and str(period_to).strip():
        where_parts.append("period <= ?")
        params.append(str(period_to).strip())

    where_sql = " AND ".join(where_parts)
    conn = _open_readonly_connection()
    if conn is None:
        return {
            "scope_domains": scope_domains,
            "agg": agg_mode,
            "group_by": group_mode,
            "row_count": 0,
            "contradictions_flagged": 0,
            "rows": [],
        }

    try:
        if not _table_exists(conn, "claim_metrics"):
            return {
                "scope_domains": scope_domains,
                "agg": agg_mode,
                "group_by": group_mode,
                "row_count": 0,
                "contradictions_flagged": 0,
                "rows": [],
            }

        if agg_mode == "list":
            sql = (
                "SELECT metric_row_id, claim_id, entity_key, metric_key, value_num, "
                "raw_value, unit, period, domain, source_key, support_status, updated_at "
                f"FROM claim_metrics WHERE {where_sql} "
                "ORDER BY period DESC, entity_key ASC, metric_key ASC "
                "LIMIT ?"
            )
            rows = [dict(r) for r in conn.execute(sql, [*params, eff_limit]).fetchall()]
            claim_ids = sorted({r["claim_id"] for r in rows if r.get("claim_id")})
            contradiction_map: dict[str, list[str]] = defaultdict(list)
            if claim_ids and _table_exists(conn, "claim_relation_links"):
                c_ph = ",".join("?" for _ in claim_ids)
                for link in conn.execute(
                    f"SELECT source_id, target_id FROM claim_relation_links "
                    f"WHERE relation = 'contradicts' AND source_id IN ({c_ph})",
                    claim_ids,
                ).fetchall():
                    contradiction_map[link["source_id"]].append(link["target_id"])
            flagged = 0
            for row in rows:
                peers = sorted(set(contradiction_map.get(row["claim_id"], [])))
                row["contradicting_claim_ids"] = peers
                row["has_contradiction"] = bool(peers)
                if peers:
                    flagged += 1
            return {
                "scope_domains": scope_domains,
                "agg": agg_mode,
                "group_by": group_mode,
                "row_count": len(rows),
                "contradictions_flagged": flagged,
                "rows": rows,
            }

        if agg_mode == "yoy":
            sql = (
                "SELECT entity_key, metric_key, unit, period, AVG(value_num) AS value_num, "
                "GROUP_CONCAT(DISTINCT source_key) AS sources_csv, COUNT(*) AS sample_count "
                f"FROM claim_metrics WHERE {where_sql} AND period != '' "
                "GROUP BY entity_key, metric_key, unit, period "
                "ORDER BY entity_key ASC, metric_key ASC, period ASC"
            )
            grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
            for r in conn.execute(sql, params).fetchall():
                grouped[(r["entity_key"], r["metric_key"], r["unit"])].append(dict(r))

            yoy_rows: list[dict[str, Any]] = []
            for (ent, mk, unit), series in grouped.items():
                for idx in range(1, len(series)):
                    prev_pt = series[idx - 1]
                    cur_pt = series[idx]
                    prev_val = float(prev_pt["value_num"])
                    cur_val = float(cur_pt["value_num"])
                    delta = cur_val - prev_val
                    pct = (delta / abs(prev_val) * 100.0) if abs(prev_val) > 1e-12 else None
                    sources = sorted(
                        {
                            s
                            for s in (
                                *(str(prev_pt["sources_csv"] or "").split(",")),
                                *(str(cur_pt["sources_csv"] or "").split(",")),
                            )
                            if s
                        }
                    )
                    yoy_rows.append({
                        "entity_key": ent,
                        "metric_key": mk,
                        "unit": unit,
                        "period": cur_pt["period"],
                        "prev_period": prev_pt["period"],
                        "value": cur_val,
                        "prev_value": prev_val,
                        "delta": round(delta, 6),
                        "pct_change": round(pct, 4) if pct is not None else None,
                        "source_keys": sources,
                    })
            yoy_rows = yoy_rows[:eff_limit]
            return {
                "scope_domains": scope_domains,
                "agg": agg_mode,
                "group_by": group_mode,
                "row_count": len(yoy_rows),
                "contradictions_flagged": 0,
                "rows": yoy_rows,
            }

        group_col = _ALLOWED_GROUPS[group_mode]
        sql_agg = agg_mode.upper()
        sql = (
            f"SELECT {group_col} AS group_key, unit, {sql_agg}(value_num) AS agg_value, "
            "COUNT(*) AS sample_count, GROUP_CONCAT(DISTINCT source_key) AS sources_csv "
            f"FROM claim_metrics WHERE {where_sql} "
            f"GROUP BY {group_col}, unit "
            "ORDER BY agg_value DESC "
            "LIMIT ?"
        )
        out_rows = []
        for r in conn.execute(sql, [*params, eff_limit]).fetchall():
            sources = sorted({s for s in str(r["sources_csv"] or "").split(",") if s})
            out_rows.append({
                "group_key": r["group_key"],
                "unit": r["unit"],
                "value": float(r["agg_value"]) if r["agg_value"] is not None else None,
                "sample_count": int(r["sample_count"]),
                "source_keys": sources,
            })
        return {
            "scope_domains": scope_domains,
            "agg": agg_mode,
            "group_by": group_mode,
            "row_count": len(out_rows),
            "contradictions_flagged": 0,
            "rows": out_rows,
        }
    except sqlite3.OperationalError:
        return {
            "scope_domains": scope_domains,
            "agg": agg_mode,
            "group_by": group_mode,
            "row_count": 0,
            "contradictions_flagged": 0,
            "rows": [],
        }
    finally:
        conn.close()
