from datetime import datetime, timezone
import re

from filelock import FileLock

from vector_lake.wiki_utils import get_wiki_dir, split_frontmatter
from vector_lake.yaml_utils import dump_yaml
from vector_lake.template_loader import read_template, render_template


MEMORY_TYPE_MAP = {
    "preference": ("Concept_UserPreferences.md", "User Preferences"),
    "decision": ("Concept_SystemDecisions.md", "System Decisions"),
    "task_state": ("Concept_AgentTaskState.md", "Agent Task State"),
    "fact": ("Concept_OperationalFacts.md", "Operational Facts"),
}


def _new_memory_page(memory_type: str, title: str, now_iso: str) -> str:
    stable_id = f"operational-memory-{memory_type.replace('_', '-')}"
    frontmatter = {
        "id": stable_id, "title": title, "type": "concept", "memory_type": memory_type,
        "domain": "System_Architecture", "status": "Active", "epistemic-status": "seed",
        "categories": ["System_Architecture"], "updated": datetime.fromisoformat(now_iso),
        "sources": ["Operational_Memory"], "strategic_scope": "core",
        # Operational provenance is not a business evidence grade; never invent one.
        "topic_cluster": "Operational_Memory",
    }
    return render_template(
        "wiki/operational_memory.md", title=title,
        frontmatter=dump_yaml(frontmatter, allow_unicode=True, default_flow_style=False, sort_keys=False),
    )


_MEMORY_KEY_PREFIX_RE = re.compile(r"\[Key:\s*([^\]]+)\]", re.IGNORECASE)


def update_operational_memory(
    memory_type: str,
    content: str,
    *,
    memory_key: str | None = None,
    effective_at: str | None = None,
) -> str:
    memory_type = memory_type.lower().strip()
    if memory_type not in MEMORY_TYPE_MAP:
        return f"Error: Invalid memory_type '{memory_type}'. Must be one of: {list(MEMORY_TYPE_MAP.keys())}"
    if not content or not content.strip():
        return "Error: Operational memory content must not be empty."

    filename, title = MEMORY_TYPE_MAP[memory_type]
    target_path = get_wiki_dir() / filename
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    date_text = now.strftime("%Y-%m-%d")

    with FileLock(str(target_path) + ".lock", timeout=10):
        if target_path.exists():
            original = target_path.read_text(encoding="utf-8")
            frontmatter, body = split_frontmatter(original)
            frontmatter.setdefault("id", f"operational-memory-{memory_type.replace('_', '-')}")
            frontmatter.setdefault("title", title)
            frontmatter["type"] = "concept"
            frontmatter["memory_type"] = memory_type
            frontmatter.setdefault("domain", "System_Architecture")
            frontmatter["status"] = "Active"
            frontmatter.setdefault("epistemic-status", "seed")
            frontmatter.setdefault("categories", ["System_Architecture"])
            frontmatter["updated"] = now_iso
            frontmatter.setdefault("sources", ["Operational_Memory"])
            frontmatter.setdefault("strategic_scope", "core")
            # Preserve explicit grades, including invalid legacy ones for the gate to reject.
            # An absent grade stays absent; sources/memory_type retain operational provenance.
            frontmatter.setdefault("topic_cluster", "Operational_Memory")
            if "### 物理机制 (Mechanism)" not in body:
                body = body.replace(
                    "## 2. 证据时间线",
                    read_template("wiki/operational_memory_mechanism.md") + "## 2. 证据时间线",
                    1,
                )
            sec2_match = re.search(r"(?m)^##\s*2\.\s*证据时间线[^\n]*\n?", body)
            if sec2_match:
                sec2_start = sec2_match.end()
                next_heading = re.search(r"(?m)^##\s+", body[sec2_start:])
                sec2_end = sec2_start + next_heading.start() if next_heading else len(body)
                sec2_body = re.sub(
                    r"(?m)^- (\[\d{4}-\d{2}-\d{2}\])(?!\s+\[[A-Za-z]+\])",
                    r"- \1 [Observation]",
                    body[sec2_start:sec2_end],
                )
                body = body[:sec2_start] + sec2_body + body[sec2_end:]
            file_content = f"---\n{dump_yaml(frontmatter, allow_unicode=True, default_flow_style=False, sort_keys=False)}---\n{body.lstrip()}"
        else:
            file_content = _new_memory_page(memory_type, title, now_iso)

        clean_content = re.sub(r"[\r\n]+", " ", content.strip())
        entry_line = render_template("wiki/operational_memory_entry.md", date=date_text, content=clean_content)
        sec2_match = re.search(r"(?m)^##\s*2\.\s*证据时间线[^\n]*\n?", file_content)
        if sec2_match:
            sec2_start = sec2_match.end()
            next_heading = re.search(r"(?m)^##\s+", file_content[sec2_start:])
            if next_heading:
                insert_at = sec2_start + next_heading.start()
                prefix = file_content[:insert_at]
                if not prefix.endswith("\n"):
                    prefix += "\n"
                if not entry_line.endswith("\n"):
                    entry_line += "\n"
                file_content = prefix + entry_line + file_content[insert_at:]
            else:
                if not file_content.endswith("\n"):
                    file_content += "\n"
                file_content += entry_line
        else:
            if not file_content.endswith("\n"):
                file_content += "\n"
            file_content += entry_line

        from vector_lake.mutation_coordinator import execute_mutation_plan
        ok, message = execute_mutation_plan(filename, content=file_content, is_delete=False)
        if not ok:
            return f"Error: Failed to persist {memory_type} to {filename}: {message}"

    resolved_key = (memory_key or "").strip()
    if not resolved_key:
        km = _MEMORY_KEY_PREFIX_RE.search(content)
        if km:
            resolved_key = km.group(1).strip()
    if resolved_key and memory_type in {"preference", "decision", "task_state"}:
        try:
            import hashlib
            from vector_lake import bitemporal_memory
            from vector_lake.db_store import get_connection, init_db, transaction

            init_db()
            conn = get_connection()
            eff = effective_at or now_iso
            synthetic_id = "om_" + hashlib.sha256(
                f"{memory_type}|{resolved_key}|{clean_content}|{eff}".encode("utf-8")
            ).hexdigest()[:16]
            with transaction():
                bitemporal_memory.record_supersession(
                    conn,
                    new_memory_id=synthetic_id,
                    memory_key=resolved_key,
                    memory_type=memory_type,
                    effective_at=eff,
                )
        except Exception:
            pass

    return f"Successfully persisted {memory_type} to {filename}; canonical state and outbox intent committed."
