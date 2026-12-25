import hashlib
import calendar
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import threading
from datetime import date, datetime, timezone
from contextlib import nullcontext
from vector_lake import retrieval_runtime
from vector_lake.db_store import get_connection, init_db, read_snapshot
from vector_lake.native_core import load_native_core

# An event-ledger entry carries its date, and optionally its event tag, as a text prefix:
# ``[2026-05-02] [Observation] ...`` (README, section 2).  On the live corpus 7246 of 9974
# timeline claims carry the date only here -- 771 carry a temporal anchor and 2342 have
# neither -- so without this the projection reported the *ingestion* timestamp as the event
# date and ``ORDER BY event_date DESC`` was meaningless.  The extractor now records the
# anchor as well (``claim_extractor._parse_temporal``), but the prefix stays the source for
# every claim compiled before that and the two are read the same way.
_TEXT_EVENT_DATE = re.compile(r"^\s*\[(\d{4}-\d{2}-\d{2})\]")
# The tag in the same prefix.  Only 376 of the 7617 live tag-bearing claims also carry a
# structured ``event_tag``, so reading the field alone left 96% of ``action`` values at the
# literal fallback string ``timeline-event`` while the corpus already said what they were.
_TEXT_EVENT_TAG = re.compile(
    r"^\s*\[(?:\d{4}-\d{2}-\d{2}|\d{4}-[QH]\d|\d{4}-\d{2}|\d{4})\]\s*\[([^\]\n]{1,40})\]"
)

# ``event_date`` holds the event date and nothing else.  When a claim carries no date at all
# the column is NULL -- not the ingestion timestamp: spending ``updated_at`` there put a
# fifth of the corpus at the top of ``ORDER BY event_date DESC`` and made the newest 100
# rows 94% ingestion artifacts.  ``event_date_source`` records which shape of date it is, so
# a month- or quarter-precision anchor is never presented as a day.
DATE_SOURCE_DAY = "day"
DATE_SOURCE_COARSE = "coarse"
DATE_SOURCE_UNKNOWN = "unknown"
UNKNOWN_DATE_LABEL = "Unknown Date"
_DAY_PRECISION = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TEXT_COARSE_DATE = re.compile(r"^\s*\[(\d{4}(?:-(?:0[1-9]|1[0-2]|Q[1-4]|H[12]))?)\]")
# The fallback path matches an ``action`` tag inside the entry's prefix, which is the first
# two bracket groups.  60 characters is comfortably past the longest live one.
_ACTION_PREFIX_WINDOW = 60

# tool_ingest._apply_integration_disposition emits exactly this MD5-prefix marker.
# Other comments may contain source claims, and code examples are not compiler metadata.
_GENERATED_RELATION_MARKER = re.compile(r"<!-- vector-lake-relation:[0-9a-f]{16} -->")
_DISPLAY_MARKUP = re.compile(
    r"^ {0,3}(?P<fence>(?P<fencechar>`|~)(?P=fencechar){2,})[^\n]*\n"
    r".*?(?:^ {0,3}(?P=fence)(?P=fencechar)*[ \t]*\r?(?:\n|$)|\Z)|"
    r"(?<![\\`])(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`)|"
    r"(?<!\\)<!--.*?(?:-->|\Z)",
    re.M | re.S,
)


def _display_event_description(text: str) -> str:
    """Hide generated relation comments without rewriting stored claims or literal examples."""
    return _DISPLAY_MARKUP.sub(
        lambda match: "" if _GENERATED_RELATION_MARKER.fullmatch(match.group()) else match.group(),
        text,
    )


def _stable_event_date(row, data: dict):
    """The event date from a source that an unrelated rewrite cannot move.

    A temporal anchor or a dated text prefix is part of the claim's content;
    ``updated_at`` is not, so it is never allowed here.
    """
    for candidate in (data.get("temporal_anchor"), data.get("event_date")):
        if candidate:
            return str(candidate)
    match = _TEXT_EVENT_DATE.match(str(row["claim_text"] or ""))
    return match.group(1) if match else None


def claim_event_date(row, data: dict):
    """Read stated display precision; coarse legacy prefixes do not change event IDs."""
    stable = _stable_event_date(row, data)
    if stable is not None:
        return stable
    match = _TEXT_COARSE_DATE.match(str(row["claim_text"] or ""))
    return match.group(1) if match else None


def event_date_source(stable_date) -> str:
    """Which shape of date the projection is storing, so precision survives the column."""
    if not stable_date:
        return DATE_SOURCE_UNKNOWN
    return DATE_SOURCE_DAY if _DAY_PRECISION.match(str(stable_date)) else DATE_SOURCE_COARSE


def _text_event_tag(row) -> str:
    """The event tag the ledger prefix carries, e.g. ``Observation``; ``""`` when absent."""
    match = _TEXT_EVENT_TAG.match(str(row["claim_text"] or ""))
    return match.group(1).strip() if match else ""


def _event_from_claim_row(row, entity_titles: dict[str, str] | None = None) -> dict:
    data = json.loads(row["data_json"])
    entities = data.get("subject_entity_ids") or []
    if isinstance(entities, str):
        entities = [entities]
    sources = data.get("source_ids") or []
    if isinstance(sources, str):
        sources = [sources]
    event_date = claim_event_date(row, data)
    description = row["claim_text"]
    entity_id = entities[0] if entities else ""
    # Identity uses only inputs a rewrite cannot move: the claim id, the event date a source
    # actually states, and the text.  The text stays an input on purpose (a rewritten entry
    # is a different fact); ``updated_at`` never is.
    # KW-04: the pre-existing identity contract used anchors/day prefixes only.
    # Recognizing a legacy quarter/year for display must not mint replacement IDs.
    identity_date = _stable_event_date(row, data)
    stable_raw = "\0".join([str(row["claim_id"]), str(identity_date or ""), str(description)])
    return {
        "id": hashlib.sha256(stable_raw.encode("utf-8")).hexdigest()[:24],
        "claim_id": str(row["claim_id"]),
        "event_date": str(event_date) if event_date else None,
        "event_date_source": event_date_source(event_date),
        "action": str(
            data.get("action")
            or data.get("event_tag")
            or _text_event_tag(row)
            or data.get("claim_type")
            or "timeline-event"
        ),
        "sentiment": str(data.get("sentiment") or "neutral"),
        "description": description,
        "entity_id": entity_id,
        "entity_title": ", ".join(
            str((entity_titles or {}).get(str(item)) or item)
            for item in entities
        ),
        "source_file": ", ".join(str(item) for item in sources),
        "extracted_at": datetime.now(timezone.utc).isoformat(),
    }


def _entity_title_map(entity_ids: set[str]) -> dict[str, str]:
    conn = get_connection()
    result = {}
    ordered = sorted(entity_ids)
    for start in range(0, len(ordered), 500):
        batch = ordered[start:start + 500]
        placeholders = ",".join("?" for _ in batch)
        for row in conn.execute(
            f"SELECT entity_id, canonical_name FROM entities WHERE entity_id IN ({placeholders})", tuple(batch)
        ):
            result[str(row["entity_id"])] = str(row["canonical_name"] or row["entity_id"])
    return result


def _claim_subject_ids(data: dict) -> list[str]:
    subjects = data.get("subject_entity_ids") or []
    if isinstance(subjects, str):
        subjects = [subjects]
    return [str(item) for item in subjects]


# One complete health proof, bounded to one connection generation/content digest.
_CACHE_LOCK = threading.RLock()
_PARITY_CACHE: dict = {"fingerprint": None, "result": None}
_TIMELINE_RAM_CACHE: dict = {"stamp": None, "index": None}
_FP_PREFETCH_CACHE: dict = {"key": None, "event_rows": None, "entity_rows": None}
_PAYLOAD_FIELDS = (
    "claim_id", "event_date", "event_date_source", "action", "sentiment",
    "description", "entity_id", "entity_title", "source_file",
)


def _timeline_ram_snapshot_path() -> Path | None:
    try:
        from vector_lake.wiki_utils import get_meta_dir
        return get_meta_dir() / ".cache" / "timeline_ram_v1.bin"
    except Exception:
        return None


def _timeline_claims_fingerprint(conn=None) -> str:
    """Hash every input to identity and displayed payload, excluding ingestion timestamps."""
    conn = conn or get_connection()
    from vector_lake.db_store import get_db_path

    statements = (
        "SELECT claim_id, claim_text, json_extract(data_json, '$.temporal_anchor', '$.event_date', "
        "'$.action', '$.event_tag', '$.claim_type', '$.sentiment', '$.subject_entity_ids', '$.source_ids') "
        "FROM claims WHERE f_claim_type = 'timeline-event' ORDER BY claim_id",
        "SELECT id, claim_id, event_date, event_date_source, action, sentiment, description, "
        "entity_id, entity_title, source_file FROM timeline_events ORDER BY id",
        "SELECT entity_id, canonical_name FROM entities ORDER BY entity_id",
    )
    core, _ = load_native_core()
    if core is not None and hasattr(core, "fast_timeline_fingerprint"):
        claim_rows = [(str(r[0]), str(r[1] or ""), r[2]) for r in conn.execute(statements[0])]
        event_rows = [
            (str(r[0]), r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9])
            for r in conn.execute(statements[1])
        ]
        entity_rows = [(str(r[0]), r[1]) for r in conn.execute(statements[2])]
        hex_digest = core.fast_timeline_fingerprint(claim_rows, event_rows, entity_rows)
        fp = f"{get_db_path()}|{hex_digest}"
        try:
            if not conn.in_transaction or bool(conn.execute("PRAGMA query_only").fetchone()[0]):
                gen = (conn.execute("PRAGMA data_version").fetchone()[0], conn.total_changes)
                with _CACHE_LOCK:
                    _FP_PREFETCH_CACHE["key"] = (id(conn), gen, fp)
                    _FP_PREFETCH_CACHE["event_rows"] = event_rows
                    _FP_PREFETCH_CACHE["entity_rows"] = entity_rows
        except sqlite3.Error:
            pass
        return fp

    digest = hashlib.sha256(b"timeline-health-v3\0")
    for statement in statements:
        digest.update(statement.encode("utf-8"))
        for row in conn.execute(statement):
            # Deterministic UTF-8 JSON row serialization without pickle.
            encoded = json.dumps(tuple(row), ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
    return f"{get_db_path()}|{digest.hexdigest()}"


#: JSON kinds that make ``str()`` of a full ``json.loads`` differ from the extracted value
#: (``true`` becomes ``'True'`` in Python and ``1`` through ``json_extract``), or that are not a
#: date at all.  Rows carrying them are decoded the long way in :func:`_expected_event_ids`.
_LEAN_HOSTILE_KINDS = frozenset({"true", "object", "array"})


def _expected_event_ids(conn) -> set[str]:
    """The canonical event ids, without decoding every timeline claim's payload.

    Event identity is ``sha256(claim_id, event_date, text)`` and the date comes from one of two
    JSON fields or the entry's ``[date]`` prefix.  The parity proof used to run
    :func:`_event_from_claim_row` over every timeline claim, which ``json.loads`` the whole
    payload to read two strings -- measured 292 ms for 7 816 claims on the live corpus, paid by
    whichever request first noticed the fingerprint move after an ingest.

    ``json_extract`` reads the same two paths in SQL, so the decode is skipped; only a row whose
    value is a boolean, object or array is decoded in full, because there ``str()`` of the Python
    value and of the extracted one differ.
    """
    expected: set[str] = set()
    # One ``json_extract`` call with both paths: SQLite parses the document per call, and the two
    # dates used to be two parses of a payload that is often a few kilobytes.  ``json_type`` is then
    # asked once per *suspicious* row rather than twice per row: the only values whose ``str()``
    # differs between ``json.loads`` and ``json_extract`` are a JSON boolean (``'True'`` vs ``'1'``)
    # and a container (Python repr vs JSON text).  A container arrives here as a string starting
    # with ``{``/``[`` -- no date does -- and a boolean is the one case an integer value cannot be
    # told apart from, so that row gets its type probed and, if it is one, is decoded in full.
    for row in conn.execute(
        "SELECT claim_id, claim_text, "
        "json_extract(data_json, '$.temporal_anchor', '$.event_date') AS dates "
        "FROM claims WHERE f_claim_type = 'timeline-event'"
    ):
        dates = json.loads(row["dates"] or "[]")
        if len(dates) != 2:
            expected.add(_event_from_claim_row(_full_claim_row(conn, row["claim_id"]))["id"])
            continue
        event_date = dates[0] or dates[1]
        if isinstance(event_date, str) and event_date[:1] in {"{", "["}:
            expected.add(_event_from_claim_row(_full_claim_row(conn, row["claim_id"]))["id"])
            continue
        if isinstance(event_date, int) and _claim_date_is_boolean(conn, row["claim_id"], dates):
            expected.add(_event_from_claim_row(_full_claim_row(conn, row["claim_id"]))["id"])
            continue
        if event_date:
            stable = str(event_date)
        else:
            match = _TEXT_EVENT_DATE.match(str(row["claim_text"] or ""))
            stable = match.group(1) if match else ""
        stable_raw = "\0".join([str(row["claim_id"]), stable, str(row["claim_text"])])
        expected.add(hashlib.sha256(stable_raw.encode("utf-8")).hexdigest()[:24])
    return expected


def _claim_date_is_boolean(conn, claim_id, dates) -> bool:
    """Whether a numeric date value is really a JSON boolean for this claim.

    Asked only for rows whose selected date extracted as an integer -- the one shape ``str()`` cannot
    settle on its own.  Probes the path that actually supplied the value.
    """
    path = '$.temporal_anchor' if dates[0] else '$.event_date'
    kind = conn.execute(
        "SELECT json_type(data_json, ?) FROM claims WHERE claim_id = ?", (path, claim_id)
    ).fetchone()[0]
    return kind in {"true", "false"}


def _full_claim_row(conn, claim_id):
    """The row shape :func:`_event_from_claim_row` reads, for the rare hostile-kind claim."""
    return conn.execute(
        "SELECT claim_id, claim_text, data_json, updated_at FROM claims WHERE claim_id = ?",
        (claim_id,),
    ).fetchone()


def _timeline_parity_disk_path():
    from vector_lake.wiki_utils import get_runtime_tmp_dir
    return get_runtime_tmp_dir() / "timeline_parity_state.json"


def invalidate_timeline_parity_cache() -> None:
    """Drop the verified snapshot/content proof after rewriting the projection."""
    global _PARITY_CACHE, _TIMELINE_RAM_CACHE, _FP_PREFETCH_CACHE
    with _CACHE_LOCK:
        _PARITY_CACHE = {"fingerprint": None, "result": None}
        _TIMELINE_RAM_CACHE = {"stamp": None, "index": None}
        _FP_PREFETCH_CACHE = {"key": None, "event_rows": None, "entity_rows": None}
    try:
        _timeline_parity_disk_path().unlink(missing_ok=True)
    except OSError:
        pass
    snap_path = _timeline_ram_snapshot_path()
    if snap_path is not None:
        try:
            snap_path.unlink(missing_ok=True)
        except OSError:
            pass


def sync_timeline_events_for_claim_delta(old_claim_rows: list, proposed_claims: list[dict]) -> dict:
    """Apply a claim-scoped Timeline projection delta inside the caller's transaction.

    Rows are deleted by ``claim_id``, not by the event id.  The event id hashes the claim's
    *content* (its id, its event date, its text), so it only names the row a rewrite is about
    to remove as long as the stored claim still says exactly what it said when the row was
    written -- and that is what failed in September: rows were minted in parity, the claims
    were then retired by a bulk pass that recomputed their dates, and the delete kept
    recomputing a hash that no longer matched any row.  90 rows survived their claims that
    way.  ``claim_id`` is the input a rewrite cannot move, so it is what the delete keys on
    now; the recomputed-id delete stays for rows written before the column existed (they
    carry NULL there and their hash is the only evidence left of what they were).
    """
    conn = get_connection()
    old_events = [
        _event_from_claim_row(row)
        for row in old_claim_rows
        if json.loads(row["data_json"]).get("claim_type") == "timeline-event"
    ]
    old_event_ids = [event["id"] for event in old_events]
    old_claim_ids = sorted({event["claim_id"] for event in old_events})
    if old_claim_ids:
        conn.executemany(
            "DELETE FROM timeline_events WHERE claim_id = ?",
            [(claim_id,) for claim_id in old_claim_ids],
        )
    if old_event_ids:
        conn.executemany("DELETE FROM timeline_events WHERE id = ?", [(event_id,) for event_id in old_event_ids])

    proposed_rows = []
    entity_ids: set[str] = set()
    for claim in proposed_claims:
        if claim.get("claim_type") != "timeline-event":
            continue
        subjects = claim.get("subject_entity_ids") or []
        if isinstance(subjects, str):
            subjects = [subjects]
        entity_ids.update(str(item) for item in subjects)
        proposed_rows.append({
            "claim_id": claim["claim_id"],
            "claim_text": claim.get("claim_text", ""),
            "data_json": json.dumps(claim, ensure_ascii=False),
            "updated_at": claim.get("updated_at") or datetime.now(timezone.utc).isoformat(),
        })
    entity_titles = _entity_title_map(entity_ids)
    new_events = [_event_from_claim_row(row, entity_titles=entity_titles) for row in proposed_rows]
    if new_events:
        conn.executemany(
            "INSERT OR REPLACE INTO timeline_events "
            "(id, claim_id, event_date, event_date_source, action, sentiment, description, entity_id, "
            "entity_title, source_file, extracted_at) "
            "VALUES (:id, :claim_id, :event_date, :event_date_source, :action, :sentiment, :description, "
            ":entity_id, :entity_title, :source_file, :extracted_at)",
            new_events,
        )
    invalidate_timeline_parity_cache()
    return {"deleted": len(old_event_ids), "upserted": len(new_events)}


def timeline_projection_parity() -> dict:
    """Return the protected ID-set counts; payload health is tracked separately."""
    return dict(_timeline_projection_health()["parity"])


def timeline_projection_health() -> dict:
    """Return parity counts plus payload mismatch and coarse date counts."""
    health = _timeline_projection_health()
    return {
        **health["parity"],
        "payload_mismatches": int(health["payload_mismatches"]),
        "coarse": int(health["coarse"]),
    }


def _canonical_timeline_events(conn) -> dict:
    rows = conn.execute(
        "SELECT claim_id, claim_text, data_json, updated_at FROM claims WHERE f_claim_type = 'timeline-event'"
    ).fetchall()
    subjects = set()
    for row in rows:
        subjects.update(_claim_subject_ids(json.loads(row["data_json"])))
    titles = _entity_title_map(subjects)
    events = (_event_from_claim_row(row, titles) for row in rows)
    return {event["id"]: event for event in events}


def _build_timeline_ram_index(
    conn, fingerprint: str, has_coarse: bool, pre_fetched_events=None
):
    core, _ = load_native_core()
    if core is None or not hasattr(core, "TimelineRamIndex"):
        return None
    stamp = f"{fingerprint}|v2"
    stamp_bytes = stamp.encode("utf-8")
    with _CACHE_LOCK:
        if _TIMELINE_RAM_CACHE.get("stamp") == stamp and _TIMELINE_RAM_CACHE.get("index") is not None:
            return _TIMELINE_RAM_CACHE["index"]
    snap_path = _timeline_ram_snapshot_path()
    if snap_path is not None:
        loaded = core.TimelineRamIndex.load_snapshot(str(snap_path), stamp_bytes)
        if loaded is not None:
            with _CACHE_LOCK:
                _TIMELINE_RAM_CACHE["stamp"] = stamp
                _TIMELINE_RAM_CACHE["index"] = loaded
            return loaded
    if pre_fetched_events is None:
        raw_ev = conn.execute(
            "SELECT id, event_date, action, description, entity_id, entity_title, source_file "
            "FROM timeline_events"
        ).fetchall()
        if any(r[3] is None for r in raw_ev):
            return None
        rows = [
            (
                str(r[0]),
                None if r[1] is None else str(r[1]),
                str(r[2] or ""),
                str(r[3] or ""),
                str(r[4] or ""),
                str(r[5] or ""),
                str(r[6] or ""),
            )
            for r in raw_ev
        ]
    else:
        if any(r[6] is None for r in pre_fetched_events):
            return None
        rows = [
            (
                str(r[0]),
                None if r[2] is None else str(r[2]),
                str(r[4] or ""),
                str(r[6] or ""),
                str(r[7] or ""),
                str(r[8] or ""),
                str(r[9] or ""),
            )
            for r in pre_fetched_events
        ]
    idx = core.TimelineRamIndex(rows, bool(has_coarse))
    if snap_path is not None and rows:
        try:
            idx.save_snapshot(str(snap_path), stamp_bytes)
        except OSError:
            pass
    with _CACHE_LOCK:
        _TIMELINE_RAM_CACHE["stamp"] = stamp
        _TIMELINE_RAM_CACHE["index"] = idx
    return idx


def _timeline_projection_health() -> dict:
    """Verify identities and payloads in one read generation, never cache an uncommitted write."""
    global _PARITY_CACHE
    from vector_lake.db_store import get_cache_revision

    conn = get_connection()
    if not conn.in_transaction:
        with read_snapshot():
            return _timeline_projection_health()
    readonly = bool(conn.execute("PRAGMA query_only").fetchone()[0])
    generation = (conn.execute("PRAGMA data_version").fetchone()[0], conn.total_changes)
    tl_rev = get_cache_revision(conn, "timeline")
    fp_unpatched = (
        getattr(_timeline_claims_fingerprint, "__module__", None) == __name__
        and getattr(_timeline_claims_fingerprint, "__qualname__", None) == "_timeline_claims_fingerprint"
    )
    with _CACHE_LOCK:
        cached = dict(_PARITY_CACHE)
    if readonly and cached.get("connection") is conn:
        if cached.get("generation") == generation:
            return cached["health"]
        if (
            fp_unpatched
            and tl_rev is not None
            and cached.get("timeline_rev") == tl_rev
            and cached.get("health") is not None
        ):
            return cached["health"]
    try:
        fingerprint = _timeline_claims_fingerprint(conn)
        if readonly and cached.get("fingerprint") == fingerprint and cached.get("health") is not None:
            health = cached["health"]
        else:
            core, _ = load_native_core()
            native_health = None
            if readonly and fp_unpatched and core is not None and hasattr(core, "TimelineRamIndex"):
                snap_stamp = f"{fingerprint}|v2"
                snap_bytes = snap_stamp.encode("utf-8")
                with _CACHE_LOCK:
                    if _TIMELINE_RAM_CACHE.get("stamp") == snap_stamp and _TIMELINE_RAM_CACHE.get("index") is not None:
                        cached_idx = _TIMELINE_RAM_CACHE["index"]
                        if hasattr(cached_idx, "len") and hasattr(cached_idx, "has_coarse"):
                            n = cached_idx.len()
                            if n > 0:
                                native_health = {
                                    "parity": {"canonical": n, "projection": n, "missing": 0, "extra": 0},
                                    "payload_mismatches": 0,
                                    "coarse": bool(cached_idx.has_coarse()),
                                }
                if native_health is None:
                    snap_path = _timeline_ram_snapshot_path()
                    if snap_path is not None and hasattr(core.TimelineRamIndex, "load_snapshot"):
                        loaded = core.TimelineRamIndex.load_snapshot(str(snap_path), snap_bytes)
                        if loaded is not None and hasattr(loaded, "len") and hasattr(loaded, "has_coarse"):
                            n = loaded.len()
                            if n > 0:
                                with _CACHE_LOCK:
                                    _TIMELINE_RAM_CACHE["stamp"] = snap_stamp
                                    _TIMELINE_RAM_CACHE["index"] = loaded
                                native_health = {
                                    "parity": {"canonical": n, "projection": n, "missing": 0, "extra": 0},
                                    "payload_mismatches": 0,
                                    "coarse": bool(loaded.has_coarse()),
                                }

            if native_health is None and core is not None and hasattr(core, "fast_timeline_parity"):
                prefetched_events = None
                prefetched_entities = None
                with _CACHE_LOCK:
                    if _FP_PREFETCH_CACHE.get("key") == (id(conn), generation, fingerprint):
                        prefetched_events = _FP_PREFETCH_CACHE.get("event_rows")
                        prefetched_entities = _FP_PREFETCH_CACHE.get("entity_rows")
                if prefetched_events is not None:
                    event_rows = prefetched_events
                else:
                    columns = ", ".join(_PAYLOAD_FIELDS)
                    event_rows = [
                        (str(r[0]), r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9])
                        for r in conn.execute(f"SELECT id, {columns} FROM timeline_events")
                    ]
                claim_rows = [
                    (str(r[0]), None if r[1] is None else str(r[1]), str(r[2] or "{}"))
                    for r in conn.execute(
                        "SELECT claim_id, claim_text, data_json FROM claims WHERE f_claim_type = 'timeline-event'"
                    )
                ]
                if prefetched_entities is not None:
                    entity_titles = {str(eid): str(cname or eid) for eid, cname in prefetched_entities}
                else:
                    entity_titles = {
                        str(r[0]): str(r[1] or r[0])
                        for r in conn.execute("SELECT entity_id, canonical_name FROM entities")
                    }
                parity_tuple = core.fast_timeline_parity(claim_rows, event_rows, entity_titles)
                if parity_tuple is not None:
                    canonical_n, projection_n, missing_n, extra_n, mismatches, coarse = parity_tuple
                    native_health = {
                        "parity": {
                            "canonical": canonical_n,
                            "projection": projection_n,
                            "missing": missing_n,
                            "extra": extra_n,
                        },
                        "payload_mismatches": mismatches,
                        "coarse": coarse,
                    }
                    if readonly and projection_n and not missing_n and not extra_n and not mismatches:
                        _build_timeline_ram_index(conn, fingerprint, bool(coarse), pre_fetched_events=event_rows)

            if native_health is not None:
                health = native_health
            else:
                columns = ", ".join(_PAYLOAD_FIELDS)
                actual_map = {
                    str(r["id"]): r
                    for r in conn.execute(f"SELECT id, {columns} FROM timeline_events")
                }
                actual_ids = set(actual_map.keys())
                rows = conn.execute(
                    "SELECT claim_id, claim_text, data_json, updated_at FROM claims WHERE f_claim_type = 'timeline-event'"
                ).fetchall()
                subject_lists = []
                subject_ids: set[str] = set()
                for row in rows:
                    subjects = _claim_subject_ids(json.loads(row["data_json"]))
                    subject_lists.append(subjects)
                    subject_ids.update(subjects)
                entity_titles = _entity_title_map(subject_ids) if subject_ids else {}
                expected_ids = set()
                mismatches = coarse = 0
                for row, subjects in zip(rows, subject_lists):
                    event = _event_from_claim_row(row, {key: entity_titles.get(key, key) for key in subjects})
                    expected_ids.add(event["id"])
                    actual = actual_map.get(event["id"])
                    mismatches += bool(actual and any(actual[field] != event[field] for field in _PAYLOAD_FIELDS))
                    coarse += event["event_date"] is not None and event["event_date_source"] == DATE_SOURCE_COARSE
                health = {
                    "parity": {"canonical": len(expected_ids), "projection": len(actual_ids),
                               "missing": len(expected_ids - actual_ids), "extra": len(actual_ids - expected_ids)},
                    "payload_mismatches": mismatches,
                    "coarse": coarse,
                }
        if readonly:
            # Connection-local data_version is not portable across connections/processes.
            # Only a full content digest may carry a proof across generations; no disk proof is trusted.
            with _CACHE_LOCK:
                _PARITY_CACHE = {
                    "connection": conn,
                    "generation": generation,
                    "timeline_rev": tl_rev,
                    "fingerprint": fingerprint,
                    "health": health,
                    "result": dict(health["parity"]),
                }
        return health
    finally:
        with _CACHE_LOCK:
            _FP_PREFETCH_CACHE["key"] = None
            _FP_PREFETCH_CACHE["event_rows"] = None
            _FP_PREFETCH_CACHE["entity_rows"] = None


def rebuild_timeline_events_from_claims(dry_run: bool = True, limit: int | None = None) -> str:
    """Rebuild the timeline_events projection from timeline-event claims."""
    init_db()
    conn = get_connection()
    query = (
        "SELECT claim_id, claim_text, data_json, updated_at FROM claims "
        "WHERE f_claim_type = 'timeline-event' "
        "ORDER BY updated_at DESC"
    )
    params: list = []
    if limit is not None:
        query += " LIMIT ?"
        params.append(max(1, int(limit)))
    if dry_run:
        with read_snapshot():
            rows = conn.execute(query, params).fetchall()
            entity_ids = set()
            for row in rows:
                entity_ids.update(_claim_subject_ids(json.loads(row["data_json"])))
            entity_titles = _entity_title_map(entity_ids)
            events = [_event_from_claim_row(row, entity_titles=entity_titles) for row in rows]
        return f"[DRY RUN] Would rebuild {len(events)} timeline_events row(s) from timeline-event claims."

    from vector_lake.db_store import transaction

    with transaction():
        rows = conn.execute(query, params).fetchall()
        entity_ids = set()
        for row in rows:
            entity_ids.update(_claim_subject_ids(json.loads(row["data_json"])))
        entity_titles = _entity_title_map(entity_ids)
        events = [_event_from_claim_row(row, entity_titles=entity_titles) for row in rows]
        conn.execute("DELETE FROM timeline_events")
        conn.executemany(
            "INSERT OR REPLACE INTO timeline_events "
            "(id, claim_id, event_date, event_date_source, action, sentiment, description, entity_id, "
            "entity_title, source_file, extracted_at) "
            "VALUES (:id, :claim_id, :event_date, :event_date_source, :action, :sentiment, :description, "
            ":entity_id, :entity_title, :source_file, :extracted_at)",
            events,
        )
    invalidate_timeline_parity_cache()
    return f"Rebuilt {len(events)} timeline_events row(s) from timeline-event claims."


def repair_timeline_projection(dry_run: bool = True) -> str:
    """Repair derived IDs/payloads without changing claims, event IDs or first-projection times."""
    init_db()
    conn = get_connection()
    with read_snapshot():
        health = _timeline_projection_health()
        parity = health["parity"]
        if not parity["missing"] and not parity["extra"] and not health["payload_mismatches"]:
            return (f"Repaired timeline_events: deleted 0 orphan row(s), inserted 0 missing row(s); "
                    f"{parity['projection']} row(s) already in parity with the current writer.")
        fingerprint = _timeline_claims_fingerprint(conn)
        expected = _canonical_timeline_events(conn)
        columns = ", ".join(("id",) + _PAYLOAD_FIELDS + ("extracted_at",))
        actual = {str(row["id"]): dict(row) for row in conn.execute(f"SELECT {columns} FROM timeline_events")}
        for key in expected.keys() & actual.keys():
            expected[key]["extracted_at"] = actual[key]["extracted_at"]
        canonical_claim_ids = {event["claim_id"] for event in expected.values()}
        orphan_ids = sorted(key for key, row in actual.items() if key not in expected
                            or row["claim_id"] is not None and str(row["claim_id"]) not in canonical_claim_ids)
        missing_ids = sorted((expected.keys() - actual.keys()) | (expected.keys() & set(orphan_ids)))
        stale_ids = sorted(key for key in expected.keys() & actual.keys() if key not in orphan_ids
                           and any(actual[key][field] != expected[key][field] for field in _PAYLOAD_FIELDS))
    if dry_run:
        return (f"[DRY RUN] Would delete {len(orphan_ids)} orphan row(s), insert {len(missing_ids)} missing row(s) and "
                f"rewrite {len(stale_ids)} row(s) written before the claim_id/event_date_source columns or with payload drift.")
    from vector_lake.db_store import transaction
    with transaction():
        if _timeline_claims_fingerprint(conn) != fingerprint:
            raise RuntimeError("Timeline inputs changed after repair planning; no repair applied")
        conn.executemany("DELETE FROM timeline_events WHERE id = ?", [(key,) for key in orphan_ids])
        conn.executemany(
            "INSERT OR REPLACE INTO timeline_events "
            "(id, claim_id, event_date, event_date_source, action, sentiment, description, entity_id, "
            "entity_title, source_file, extracted_at) "
            "VALUES (:id, :claim_id, :event_date, :event_date_source, :action, :sentiment, :description, "
            ":entity_id, :entity_title, :source_file, :extracted_at)", [expected[key] for key in missing_ids])
        updates = ", ".join(f"{field} = :{field}" for field in _PAYLOAD_FIELDS)
        conn.executemany(f"UPDATE timeline_events SET {updates} WHERE id = :id", [expected[key] for key in stale_ids])
    invalidate_timeline_parity_cache()
    return (f"Repaired timeline_events: deleted {len(orphan_ids)} orphan row(s), "
            f"inserted {len(missing_ids)} missing row(s), rewrote {len(stale_ids)} legacy row(s).")

def _sql_stable_date_expr() -> str:
    """Use the same date reader for canonical ordering and rendering, including coarse prefixes."""
    return "timeline_claim_date(claim_text, data_json)"


@lru_cache(maxsize=4096)
def _timeline_date_order(value):
    """An ordering bound, never an assertion that the event occurred at the period end."""
    text = str(value or "")
    try:
        if _DAY_PRECISION.fullmatch(text):
            return date.fromisoformat(text).isoformat()
        match = re.fullmatch(r"(\d{4})(?:-(\d{2}|Q[1-4]|H[12]))?", text)
        if not match:
            return text or None
        year, period = int(match.group(1)), match.group(2)
        if period is None:
            month = 12
        elif period[0] in "QH":
            month = int(period[1]) * (3 if period[0] == "Q" else 6)
        else:
            month = int(period)
        return date(year, month, calendar.monthrange(year, month)[1]).isoformat()
    except (ValueError, OverflowError):
        return text or None


def _timeline_period_note(rows) -> str:
    if any(row["event_date"] and not _DAY_PRECISION.fullmatch(str(row["event_date"])) for row in rows):
        return ("[INFO] Coarse dates are ordered by the stated period end for display only; "
                "overlapping periods do not establish exact event order.\n\n")
    return ""


_ISO_BOUND_RE = re.compile(r"^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?$")


def _validate_timeline_date_bound(value: str | None, label: str) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    m = _ISO_BOUND_RE.fullmatch(text)
    if not m:
        raise ValueError(f"{label} must be YYYY, YYYY-MM, or YYYY-MM-DD (got {text!r})")
    year = int(m.group(1))
    month = int(m.group(2)) if m.group(2) else 1
    day = int(m.group(3)) if m.group(3) else 1
    try:
        date(year, month, day)
    except ValueError as exc:
        raise ValueError(f"{label} is not a valid calendar date: {text!r}") from exc
    return text


def _timeline_domain_entity_keys(conn, domain: str) -> tuple[set[str], set[str]]:
    """Return (entity_ids, page_keys) belonging to exact canonical ``domain``."""
    from vector_lake.schema_validator import canonical_domain

    target = canonical_domain(domain).lower()
    entity_ids: set[str] = set()
    page_keys: set[str] = set()
    try:
        for row in conn.execute("SELECT node_key, domain FROM page_index_nodes"):
            if canonical_domain(row[1]).lower() == target:
                page_keys.add(str(row[0]))
    except Exception:
        pass
    try:
        for row in conn.execute("SELECT entity_id, f_page_key, data_json FROM entities"):
            raw = row[2]
            if not raw:
                continue
            try:
                d = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if canonical_domain(d.get("domain")).lower() == target:
                entity_ids.add(str(row[0]))
                if row[1]:
                    page_keys.add(str(row[1]))
    except Exception:
        pass
    return entity_ids, page_keys


def _date_in_range(event_date_val: str | None, date_from: str | None, date_to: str | None) -> bool:
    if not date_from and not date_to:
        return True
    if not event_date_val:
        return False
    ord_val = _timeline_date_order(event_date_val)
    if not ord_val:
        return False
    if date_from:
        lo = date_from if len(date_from) == 10 else (f"{date_from}-01" if len(date_from) == 7 else f"{date_from}-01-01")
        if ord_val < lo:
            return False
    if date_to:
        if len(date_to) == 10:
            hi = date_to
        elif len(date_to) == 7:
            y, mo = int(date_to[:4]), int(date_to[5:7])
            hi = date(y, mo, calendar.monthrange(y, mo)[1]).isoformat()
        else:
            hi = f"{date_to}-12-31"
        if ord_val > hi:
            return False
    return True


def search_timeline_events(
    entity_name: str | None = None,
    action: str | None = None,
    limit: int = 10,
    *,
    domain: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    subject_id: str | None = None,
) -> str:
    """Search mentions in the timeline projection, falling back to claims if it drifts.

    entity_name matches subject IDs/titles or description mentions, not a strict subject
    chronology. Canonical fallback uses the same subject/title/description mention filter.
    Optional ``domain``, ``date_from``, ``date_to``, and exact ``subject_id`` narrow results
    identically on both indexed and canonical fallback paths.
    Source claims and dates are reported, not independently verified by this tool.

    ``sentiment`` is deliberately not a parameter.  The projection still stores the column
    written from ``claim.sentiment``, but nothing in the pipeline produces that field --
    9974 of 9974 live events are ``neutral`` -- so a filter over it could only ever match
    everything or nothing while reading as if it discriminated.  The column stays for a
    future producer; the parameter comes back with it.
    """
    norm_domain = str(domain or "").strip() or None
    norm_subject = str(subject_id or "").strip() or None
    norm_from = _validate_timeline_date_bound(date_from, "date_from")
    norm_to = _validate_timeline_date_bound(date_to, "date_to")
    if norm_from and norm_to and norm_from > norm_to:
        raise ValueError("date_from must not be after date_to")
    scope_query = (str(entity_name or "").strip() or str(action or "").strip() or norm_subject or "timeline")[:retrieval_runtime.MAX_QUERY_CHARS]
    with retrieval_runtime.request_scope(scope_query):
        conn = get_connection()
        retrieval_runtime.track_connection(conn)
        with nullcontext(conn) if conn.in_transaction else read_snapshot():
            return _search_timeline_events(
                entity_name,
                action,
                limit,
                domain=norm_domain,
                date_from=norm_from,
                date_to=norm_to,
                subject_id=norm_subject,
            )


def _search_timeline_events(entity_name, action, limit, *, domain=None, date_from=None, date_to=None, subject_id=None):
    conn = get_connection()
    cursor = conn.cursor()
    scoped = bool(domain or date_from or date_to or subject_id)
    dom_entity_ids, dom_page_keys = _timeline_domain_entity_keys(conn, domain) if domain else (set(), set())

    def _matches_extra(ev_date, ev_entity_id, ev_source_file) -> bool:
        if subject_id and str(ev_entity_id or "") != subject_id:
            return False
        if domain:
            src_stem = str(ev_source_file or "").replace("\\", "/").rsplit("/", 1)[-1]
            if src_stem.lower().endswith(".md"):
                src_stem = src_stem[:-3]
            if str(ev_entity_id or "") not in dom_entity_ids and src_stem not in dom_page_keys:
                return False
        return _date_in_range(ev_date, date_from, date_to)

    health = _timeline_projection_health()
    parity = health["parity"]
    readonly = bool(conn.execute("PRAGMA query_only").fetchone()[0])
    if parity["projection"] and not parity["missing"] and not parity["extra"] and not health["payload_mismatches"]:
        if readonly and not scoped:
            with _CACHE_LOCK:
                fp = _PARITY_CACHE.get("fingerprint")
            ram_idx = _build_timeline_ram_index(conn, fp, bool(health["coarse"])) if fp else None
            if ram_idx is not None:
                hits = ram_idx.query(entity_name or None, action or None, max(1, int(limit)), bool(health["coarse"]))
                if not hits:
                    return "No timeline events found matching the criteria."
                note_rows = [{"event_date": h[0]} for h in hits]
                return _timeline_period_note(note_rows) + "\n\n".join(
                    f"[{h[0] or UNKNOWN_DATE_LABEL}] <{h[4] or h[3]}>\n"
                    f"  -> {_display_event_description(str(h[2]))}\n"
                    f"  Action: {h[1]} | Source: {h[5]}"
                    for h in hits
                )
        conn.create_function("timeline_date_order", 1, _timeline_date_order, deterministic=True)
        query = (
            "SELECT event_date, action, description, entity_id, entity_title, source_file "
            "FROM timeline_events WHERE 1=1"
        )
        params = []
        if subject_id:
            query += " AND entity_id = ?"
            params.append(subject_id)
        if entity_name:
            query += " AND (entity_id LIKE ? OR entity_title LIKE ? OR description LIKE ?)"
            params.extend([f"%{entity_name}%", f"%{entity_name}%", f"%{entity_name}%"])
        if action:
            action_clean = action.strip()
            if any(ch in action_clean for ch in "%*?"):
                query += " AND action LIKE ?"
                params.append(f"%{action_clean.replace('*', '%')}%")
            else:
                # Use exact match with COLLATE NOCASE so SQLite uses idx_timeline_action_date_id
                query += " AND action = ? COLLATE NOCASE"
                params.append(action_clean)
        # NULLs sort last for DESC without a computed leading key, so the date index
        # remains usable.  Stable event IDs break ties before LIMIT, including unknown dates.
        order = "timeline_date_order(event_date)" if health["coarse"] else "event_date"
        query += f" ORDER BY {order} DESC, id ASC"
        if not scoped:
            query += " LIMIT ?"
            params.append(max(1, int(limit)))
        try:
            cursor.execute(query, params)
            raw_rows = cursor.fetchall()
        except Exception as e:
            return f"Error executing timeline query: {e}"
        if scoped:
            rows = [
                r for r in raw_rows
                if _matches_extra(r["event_date"], r["entity_id"], r["source_file"])
            ][:max(1, int(limit))]
        else:
            rows = raw_rows
        if not rows:
            return "No timeline events found matching the criteria."
        return _timeline_period_note(rows) + "\n\n".join(
            f"[{r['event_date'] or UNKNOWN_DATE_LABEL}] <{r['entity_title'] or r['entity_id']}>\n"
            f"  -> {_display_event_description(str(r['description']))}\n"
            f"  Action: {r['action']} | Source: {r['source_file']}"
            for r in rows
        )

    conn.create_function("timeline_date_order", 1, _timeline_date_order, deterministic=True)

    # The projection is stale: answer from canonical claims and say so, so a
    # degraded result is never mistaken for an authoritative one.
    drift_note = ""
    if parity["missing"] or parity["extra"]:
        drift_note = (
            f"[DEGRADED] timeline_events projection is out of parity with canonical claims "
            f"(missing={parity['missing']}, extra={parity['extra']}); answering from canonical claims. "
            f"Run rebuild_timeline_events(dry_run=False) to restore the indexed path.\n\n"
        )

    if health["payload_mismatches"]:
        drift_note = (f"[DEGRADED] timeline_events payload differs from canonical claims "
                      f"(rows={health['payload_mismatches']}); answering from canonical claims.\n\n")
    query = "SELECT claim_id, claim_text, data_json, updated_at FROM claims WHERE f_claim_type = 'timeline-event'"
    params = []

    def subject_field(raw, title, _titles=None):
        subjects = _claim_subject_ids(json.loads(raw))
        if not title:
            return subjects[0] if subjects else ''
        titles = _titles if _titles is not None else _entity_title_map(set(subjects))
        return ', '.join(str(titles.get(str(item)) or item) for item in subjects)

    if entity_name:
        # T12 drift regression: use canonical identities in this read snapshot, not
        # the incomplete projection. LIKE remains SQLite's own wildcard/case rule.
        all_titles = {
            str(r[0]): str(r[1] or r[0])
            for r in conn.execute("SELECT entity_id, canonical_name FROM entities")
        }
        conn.create_function('timeline_subject_id', 1, lambda raw: subject_field(raw, False), deterministic=True)
        conn.create_function('timeline_subject_title', 1, lambda raw, _t=all_titles: subject_field(raw, True, _t), deterministic=True)
        query += " AND (timeline_subject_id(data_json) LIKE ? OR timeline_subject_title(data_json) LIKE ? OR claim_text LIKE ?)"
        params.extend([f"%{entity_name}%"] * 3)
    if action:
        conn.create_function('timeline_action', 3, lambda claim_id, claim_text, data_json:
                             _event_from_claim_row({'claim_id': claim_id, 'claim_text': claim_text,
                                                    'data_json': data_json})['action'], deterministic=True)
        action_clean = action.strip()
        if any(ch in action_clean for ch in '%*?'):
            query += ' AND timeline_action(claim_id, claim_text, data_json) LIKE ?'
            params.append(f"%{action_clean.replace('*', '%')}%")
        else:
            query += ' AND timeline_action(claim_id, claim_text, data_json) = ? COLLATE NOCASE'
            params.append(action_clean)

    # Same ordering rule as the indexed path, expressed over canonical claims: a degraded
    # answer is the same answer, slower.  This used to be ``ORDER BY updated_at DESC``, so
    # with the projection one row out of parity the same query returned the *oldest* events
    # instead of the newest.  Keep the canonical date expression unchanged; the
    # additional tie key must agree with the projection before selecting the top K.
    # Reuse the writer's identity formula, not claim_id or SQL's date coercion: JSON
    # booleans and other date shapes must retain exactly the IDs used by the projection.
    conn.create_function(
        "timeline_event_id", 3,
        lambda claim_id, claim_text, data_json: _event_from_claim_row({
            "claim_id": claim_id, "claim_text": claim_text, "data_json": data_json,
        })["id"],
        deterministic=True,
    )
    conn.create_function("timeline_claim_date", 2, lambda text, raw:
                         claim_event_date({"claim_text": text}, json.loads(raw)), deterministic=True)
    stable_date = f"timeline_date_order({_sql_stable_date_expr()})"
    query += (
        f" ORDER BY ({stable_date} IS NULL), {stable_date} DESC, "
        "timeline_event_id(claim_id, claim_text, data_json) ASC"
    )
    if not scoped:
        query += " LIMIT ?"
        params.append(max(1, int(limit)))
    
    try:
        cursor.execute(query, params)
        rows = cursor.fetchall()
    except Exception as e:
        return f"Error executing timeline query: {e}"
        
    if not rows:
        return drift_note + "No timeline events found matching the criteria."

    subject_ids: set[str] = set()
    decoded_events = []
    for r in rows:
        data = json.loads(r["data_json"])
        subjects = _claim_subject_ids(data)
        subject_ids.update(subjects)
        decoded_events.append(r)
    entity_titles = _entity_title_map(subject_ids)

    results = []
    rendered_events = []
    max_items = max(1, int(limit))
    for r in decoded_events:
        event = _event_from_claim_row(r, entity_titles)
        if scoped and not _matches_extra(event.get("event_date"), event.get("entity_id"), event.get("source_file")):
            continue
        rendered_events.append(event)
        results.append(
            f"[{event['event_date'] or UNKNOWN_DATE_LABEL}] <{event['entity_title'] or event['entity_id']}>\n"
            f"  -> {_display_event_description(str(event['description']))}\n"
            f"  Action: {event['action']} | Source: {event['source_file']}"
        )
        if len(results) >= max_items:
            break
    if not results:
        return drift_note + "No timeline events found matching the criteria."

    return drift_note + _timeline_period_note(rendered_events) + "\n\n".join(results)
