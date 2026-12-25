"""Multi-format layout-anchored ingest converters for KnowWeave.

Converts raw PDF, DOCX, XLSX, CSV, and HTML sources (read-only) into
deterministic Markdown with embedded ``<!-- locator: ... -->`` anchors and
matching rows in the SQLite ``document_locators`` table.

Security guarantees:
- ``MEMORY/raw/`` is strictly read-only.
- ``exclude_paths`` from ``config.json`` are rejected fail-closed.
- Symlinks / junctions escaping the raw root are rejected when resolving
  relative raw paths.
- Converted files are written atomically under ``MEMORY/wiki/.meta/converted/``.
"""

from __future__ import annotations

import csv
import hashlib
import os
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from vector_lake.db_store import get_connection, init_db, transaction
from vector_lake.path_safety import is_link_or_junction
from vector_lake.wiki_utils import (
    get_meta_dir,
    get_raw_dir,
    is_excluded_raw_path,
    load_config,
)

SUPPORTED_CONVERTER_EXTENSIONS = frozenset({".pdf", ".docx", ".xlsx", ".csv", ".html", ".htm"})
_DOCX_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
_TABLE_CHUNK_ROWS = 200
_PREVIEW_CHARS = 200


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_text(text: str) -> str:
    return str(text or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n").strip()


def _preview(text: str) -> str:
    single = re.sub(r"\s+", " ", _clean_text(text))
    return single[:_PREVIEW_CHARS]


def _slug(text: str) -> str:
    s = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "-", str(text or "").strip()).strip("-").lower()
    return s[:48] or "body"


def _escape_md_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("\x00", "").replace("\r\n", " ").replace("\n", " ").replace("|", "\\|").strip()


def _format_md_table(rows: list[list[Any]]) -> str:
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    norm = [[_escape_md_cell(c) for c in r] + [""] * (width - len(r)) for r in rows]
    header = "| " + " | ".join(norm[0]) + " |"
    sep = "| " + " | ".join(["---"] * width) + " |"
    body = ["| " + " | ".join(r) + " |" for r in norm[1:]]
    return "\n".join([header, sep, *body])


def _resolve_and_guard_source(raw_path: Path | str) -> tuple[Path, str]:
    """Resolve ``raw_path`` read-only and enforce ``exclude_paths`` fail-closed."""
    raw_text = str(raw_path or "").strip()
    if not raw_text:
        raise ValueError("raw_path must not be empty.")

    cfg = load_config()
    exclude_paths = cfg.get("exclude_paths") or ()

    raw_root = get_raw_dir()
    candidate = Path(raw_text)
    if not candidate.is_absolute():
        parts = [p for p in re.split(r"[\\/]+", raw_text) if p]
        if parts and parts[0].lower() == raw_root.name.lower():
            parts = parts[1:]
        candidate = raw_root.joinpath(*parts) if parts else raw_root
        if candidate.exists() and is_link_or_junction(candidate):
            raise PermissionError(f"Refusing symlink/junction source path: {candidate}")
        resolved = candidate.resolve()
        try:
            resolved.relative_to(raw_root.resolve())
        except ValueError as exc:
            raise PermissionError(f"Relative raw path escapes raw root: {raw_path}") from exc
    else:
        if is_excluded_raw_path(candidate, exclude_paths):
            raise PermissionError(f"Refusing excluded source path: {candidate}")
        if candidate.exists() and is_link_or_junction(candidate):
            raise PermissionError(f"Refusing symlink/junction source path: {candidate}")
        resolved = candidate.resolve()

    if is_excluded_raw_path(raw_text, exclude_paths) or is_excluded_raw_path(resolved, exclude_paths):
        raise PermissionError(f"Refusing excluded source path: {raw_path}")

    if not resolved.is_file():
        raise FileNotFoundError(f"Source file not found: {resolved}")

    suffix = resolved.suffix.lower()
    if suffix not in SUPPORTED_CONVERTER_EXTENSIONS:
        raise ValueError(
            f"Unsupported format '{suffix}'. Supported: {sorted(SUPPORTED_CONVERTER_EXTENSIONS)}"
        )

    try:
        display_rel = str(resolved.relative_to(raw_root.resolve())).replace("\\", "/")
    except ValueError:
        display_rel = str(resolved).replace("\\", "/")
    return resolved, display_rel


def _convert_pdf(path: Path) -> list[dict[str, str]]:
    sections: list[dict[str, str]] = []
    try:
        import fitz  # type: ignore

        doc = fitz.open(str(path))
        try:
            for idx, page in enumerate(doc, 1):
                text = _clean_text(page.get_text("text"))
                block = f"## Page {idx}\n\n{text}" if text else f"## Page {idx}\n\n_(empty page)_"
                sections.append({
                    "kind": "page",
                    "section_ref": f"page={idx}",
                    "markdown_block": block,
                    "text_preview": _preview(text),
                })
        finally:
            doc.close()
        return sections
    except ImportError:
        pass

    from pypdf import PdfReader

    reader = PdfReader(str(path))
    for idx, page in enumerate(reader.pages, 1):
        text = _clean_text(page.extract_text() or "")
        block = f"## Page {idx}\n\n{text}" if text else f"## Page {idx}\n\n_(empty page)_"
        sections.append({
            "kind": "page",
            "section_ref": f"page={idx}",
            "markdown_block": block,
            "text_preview": _preview(text),
        })
    return sections


def _docx_paragraph_text(elem: ET.Element) -> str:
    parts: list[str] = []
    for node in elem.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag == "t" and node.text:
            parts.append(node.text)
        elif tag == "tab":
            parts.append("\t")
        elif tag == "br":
            parts.append("\n")
    return _clean_text("".join(parts))


def _docx_heading_level(elem: ET.Element) -> int:
    p_pr = elem.find("w:pPr", _DOCX_NS)
    if p_pr is None:
        return 0
    p_style = p_pr.find("w:pStyle", _DOCX_NS)
    if p_style is None:
        return 0
    val = (
        p_style.attrib.get(f"{{{_DOCX_NS['w']}}}val")
        or p_style.attrib.get("val")
        or ""
    )
    match = re.match(r"heading\s*([1-6])", val.strip(), re.IGNORECASE)
    return int(match.group(1)) if match else 0


def _convert_docx(path: Path) -> list[dict[str, str]]:
    sections: list[dict[str, str]] = []
    with zipfile.ZipFile(str(path), "r") as zf:
        try:
            xml_bytes = zf.read("word/document.xml")
        except KeyError as exc:
            raise ValueError(f"DOCX archive missing word/document.xml: {path}") from exc
    root = ET.fromstring(xml_bytes)
    body = root.find("w:body", _DOCX_NS)
    if body is None:
        return sections

    para_idx = 0
    table_idx = 0
    for child in list(body):
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            text = _docx_paragraph_text(child)
            if not text:
                continue
            para_idx += 1
            level = _docx_heading_level(child)
            block = f"{'#' * level} {text}" if level else text
            sections.append({
                "kind": "paragraph",
                "section_ref": f"paragraph={para_idx}",
                "markdown_block": block,
                "text_preview": _preview(text),
            })
        elif tag == "tbl":
            rows: list[list[str]] = []
            for tr in child.findall("w:tr", _DOCX_NS):
                cells: list[str] = []
                for tc in tr.findall("w:tc", _DOCX_NS):
                    cell_paras = [_docx_paragraph_text(p) for p in tc.findall("w:p", _DOCX_NS)]
                    cells.append(" ".join(p for p in cell_paras if p))
                if any(c for c in cells):
                    rows.append(cells)
            if not rows:
                continue
            table_idx += 1
            table_md = _format_md_table(rows)
            sections.append({
                "kind": "table",
                "section_ref": f"table={table_idx}",
                "markdown_block": table_md,
                "text_preview": _preview(table_md),
            })
    return sections


def _convert_xlsx(path: Path) -> list[dict[str, str]]:
    import openpyxl

    sections: list[dict[str, str]] = []
    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            non_empty_rows: list[tuple[int, list[Any]]] = []
            for row_idx, row in enumerate(ws.iter_rows(values_only=True), 1):
                if any(cell is not None and str(cell).strip() != "" for cell in row):
                    non_empty_rows.append((row_idx, list(row)))
            if not non_empty_rows:
                continue
            header_row = non_empty_rows[0][1]
            data_rows = non_empty_rows[1:]
            if not data_rows:
                r1 = r2 = non_empty_rows[0][0]
                table_md = _format_md_table([header_row])
                sections.append({
                    "kind": "sheet",
                    "section_ref": f"sheet={sheet_name} rows={r1}-{r2}",
                    "markdown_block": f"## Sheet: {sheet_name}\n\n{table_md}",
                    "text_preview": _preview(table_md),
                })
                continue
            for offset in range(0, len(data_rows), _TABLE_CHUNK_ROWS):
                chunk = data_rows[offset : offset + _TABLE_CHUNK_ROWS]
                r1 = non_empty_rows[0][0] if offset == 0 else chunk[0][0]
                r2 = chunk[-1][0]
                table_md = _format_md_table([header_row, *[r for _, r in chunk]])
                sections.append({
                    "kind": "sheet",
                    "section_ref": f"sheet={sheet_name} rows={r1}-{r2}",
                    "markdown_block": f"## Sheet: {sheet_name} (rows {r1}-{r2})\n\n{table_md}",
                    "text_preview": _preview(table_md),
                })
    finally:
        wb.close()
    return sections


def _decode_text_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _convert_csv(path: Path) -> list[dict[str, str]]:
    text = _decode_text_bytes(path.read_bytes())
    rows = [r for r in csv.reader(text.splitlines()) if any(c.strip() for c in r)]
    if not rows:
        return []
    header = rows[0]
    data_rows = rows[1:]
    if not data_rows:
        md = _format_md_table([header])
        return [{
            "kind": "csv_rows",
            "section_ref": "rows=1-1",
            "markdown_block": md,
            "text_preview": _preview(md),
        }]
    sections: list[dict[str, str]] = []
    for offset in range(0, len(data_rows), _TABLE_CHUNK_ROWS):
        chunk = data_rows[offset : offset + _TABLE_CHUNK_ROWS]
        r1 = 1 if offset == 0 else offset + 2
        r2 = offset + len(chunk) + 1
        md = _format_md_table([header, *chunk])
        sections.append({
            "kind": "csv_rows",
            "section_ref": f"rows={r1}-{r2}",
            "markdown_block": md,
            "text_preview": _preview(md),
        })
    return sections


def _convert_html(path: Path) -> list[dict[str, str]]:
    from bs4 import BeautifulSoup

    html_text = _decode_text_bytes(path.read_bytes())
    soup = BeautifulSoup(html_text, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    root = soup.body or soup
    sections: list[dict[str, str]] = []
    current_title = ""
    current_lines: list[str] = []

    def flush() -> None:
        nonlocal current_title, current_lines
        body_text = _clean_text("\n".join(current_lines))
        if not current_title and not body_text:
            return
        idx = len(sections) + 1
        heading = current_title or "Document"
        block = f"## {current_title}\n\n{body_text}" if (current_title and body_text) else (
            f"## {current_title}" if current_title else body_text
        )
        sections.append({
            "kind": "section",
            "section_ref": f"section={idx}:{_slug(heading)}",
            "markdown_block": block,
            "text_preview": _preview(body_text or current_title),
        })
        current_title = ""
        current_lines = []

    for elem in root.find_all(["h1", "h2", "h3", "h4", "p", "li", "pre", "blockquote"]):
        name = elem.name.lower()
        text = _clean_text(elem.get_text(" ", strip=True))
        if not text:
            continue
        if name in ("h1", "h2", "h3", "h4"):
            flush()
            current_title = text
        else:
            prefix = "- " if name == "li" else ""
            current_lines.append(f"{prefix}{text}")
    flush()

    if not sections:
        fallback = _clean_text(root.get_text("\n", strip=True))
        if fallback:
            sections.append({
                "kind": "section",
                "section_ref": "section=1:document",
                "markdown_block": fallback,
                "text_preview": _preview(fallback),
            })
    return sections


def _assemble_markdown_and_locators(
    sections: list[dict[str, str]],
    *,
    source_sha256: str,
    raw_rel: str,
    converted_path: str,
) -> tuple[str, list[dict[str, Any]]]:
    lines: list[str] = [
        f"<!-- source_sha256: {source_sha256} raw_path: {raw_rel} -->",
        "",
    ]
    locators: list[dict[str, Any]] = []
    now_iso = _utc_now()
    for idx, section in enumerate(sections, 1):
        anchor_line = f"<!-- locator: {section['section_ref']} -->"
        line_start = len(lines) + 1
        lines.append(anchor_line)
        block_lines = section["markdown_block"].splitlines() or [""]
        lines.extend(block_lines)
        line_end = len(lines)
        lines.append("")
        locator_id = hashlib.sha256(
            f"{source_sha256}|{idx}|{section['section_ref']}".encode("utf-8")
        ).hexdigest()[:24]
        locators.append({
            "locator_id": locator_id,
            "source_sha256": source_sha256,
            "raw_path": raw_rel,
            "converted_path": converted_path,
            "kind": section["kind"],
            "section_ref": section["section_ref"],
            "line_start": line_start,
            "line_end": line_end,
            "text_preview": section["text_preview"],
            "created_at": now_iso,
        })
    return "\n".join(lines).rstrip() + "\n", locators


def convert_source_document(
    raw_path: Path | str,
    *,
    apply: bool = False,
    record_db: bool = True,
) -> dict[str, Any]:
    """Convert a supported raw source document to layout-anchored Markdown.

    When ``apply=False`` (the default), performs a pure dry-run with zero file
    or database writes.
    """
    resolved, raw_rel = _resolve_and_guard_source(raw_path)
    raw_bytes = resolved.read_bytes()
    source_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    suffix = resolved.suffix.lower()

    if suffix == ".pdf":
        sections = _convert_pdf(resolved)
    elif suffix == ".docx":
        sections = _convert_docx(resolved)
    elif suffix == ".xlsx":
        sections = _convert_xlsx(resolved)
    elif suffix == ".csv":
        sections = _convert_csv(resolved)
    elif suffix in (".html", ".htm"):
        sections = _convert_html(resolved)
    else:
        raise ValueError(f"Unsupported format: {suffix}")

    converted_file = get_meta_dir() / "converted" / f"{source_sha256}.md"
    converted_str = str(converted_file).replace("\\", "/")
    markdown, locators = _assemble_markdown_and_locators(
        sections,
        source_sha256=source_sha256,
        raw_rel=raw_rel,
        converted_path=converted_str,
    )

    if not apply:
        return {
            "status": "dry_run",
            "source_sha256": source_sha256,
            "raw_path": raw_rel,
            "converted_path": converted_str,
            "format": suffix.lstrip("."),
            "locator_count": len(locators),
            "char_count": len(markdown),
            "preview": markdown[:600],
            "locators": locators[:10],
        }

    converted_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = converted_file.with_suffix(".md.tmp")
    tmp_file.write_text(markdown, encoding="utf-8")
    os.replace(tmp_file, converted_file)

    if record_db:
        init_db()
        conn = get_connection()
        with transaction():
            conn.execute("DELETE FROM document_locators WHERE source_sha256 = ?", (source_sha256,))
            conn.executemany(
                """
                INSERT INTO document_locators (
                    locator_id, source_sha256, raw_path, converted_path,
                    kind, section_ref, line_start, line_end, text_preview, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        loc["locator_id"],
                        loc["source_sha256"],
                        loc["raw_path"],
                        loc["converted_path"],
                        loc["kind"],
                        loc["section_ref"],
                        loc["line_start"],
                        loc["line_end"],
                        loc["text_preview"],
                        loc["created_at"],
                    )
                    for loc in locators
                ],
            )

    return {
        "status": "applied",
        "source_sha256": source_sha256,
        "raw_path": raw_rel,
        "converted_path": converted_str,
        "format": suffix.lstrip("."),
        "locator_count": len(locators),
        "char_count": len(markdown),
        "recorded_db": bool(record_db),
    }


def resolve_converted_source(source_sha256: str) -> Path | None:
    """Return the converted Markdown path for ``source_sha256`` if present."""
    digest = str(source_sha256 or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    target = get_meta_dir() / "converted" / f"{digest}.md"
    return target if target.is_file() else None


def lookup_locators(source_sha256: str, *, line_number: int | None = None) -> list[dict[str, Any]]:
    """Query recorded layout locators for a source SHA-256 (optionally covering ``line_number``)."""
    digest = str(source_sha256 or "").strip().lower()
    if not digest:
        return []
    init_db()
    conn = get_connection()
    if line_number is not None:
        rows = conn.execute(
            """
            SELECT locator_id, source_sha256, raw_path, converted_path,
                   kind, section_ref, line_start, line_end, text_preview, created_at
            FROM document_locators
            WHERE source_sha256 = ? AND line_start <= ? AND line_end >= ?
            ORDER BY line_start ASC
            """,
            (digest, int(line_number), int(line_number)),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT locator_id, source_sha256, raw_path, converted_path,
                   kind, section_ref, line_start, line_end, text_preview, created_at
            FROM document_locators
            WHERE source_sha256 = ?
            ORDER BY line_start ASC
            """,
            (digest,),
        ).fetchall()
    return [dict(row) for row in rows]
