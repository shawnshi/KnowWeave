"""Declarative configuration profiles and single-command workspace initialization."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any

VALID_BACKENDS = ("pi", "gemini", "codex", "agy")

CONFIG_PROFILES: dict[str, dict[str, str]] = {
    "readonly": {
        "VECTOR_LAKE_RUNNER_AUTOSTART": "0",
        "VECTOR_LAKE_DISABLE_WRITE_HEALTH_GATE": "0",
        "VECTOR_LAKE_SEARCH_LEDGER_ASYNC": "1",
        "VECTOR_LAKE_DISPATCH_BATCH_SIZE": "1",
        "VECTOR_LAKE_MCP_SKILLS_SCOPE": "mcp",
        "VECTOR_LAKE_VECTOR_INDEX": "auto",
    },
    "local-standard": {
        "VECTOR_LAKE_RUNNER_AUTOSTART": "1",
        "VECTOR_LAKE_RUNNER_SHADOW": "0",
        "VECTOR_LAKE_DISABLE_WRITE_HEALTH_GATE": "0",
        "VECTOR_LAKE_SEARCH_LEDGER_ASYNC": "1",
        "VECTOR_LAKE_DISPATCH_BATCH_SIZE": "8",
        "VECTOR_LAKE_MCP_SKILLS_SCOPE": "mcp",
        "VECTOR_LAKE_VECTOR_INDEX": "auto",
    },
    "daemon-strict": {
        "VECTOR_LAKE_RUNNER_AUTOSTART": "1",
        "VECTOR_LAKE_RUNNER_SHADOW": "0",
        "VECTOR_LAKE_RUNNER_STRICT": "1",
        "VECTOR_LAKE_OUTBOX_BACKLOG_BLOCKING": "1",
        "VECTOR_LAKE_TERMINAL_FAILED_JOBS_BLOCKING": "1",
        "VECTOR_LAKE_TIMELINE_PARITY_BLOCKING": "1",
        "VECTOR_LAKE_SEARCH_LEDGER_ASYNC": "1",
        "VECTOR_LAKE_DISPATCH_BATCH_SIZE": "16",
        "VECTOR_LAKE_MCP_SKILLS_SCOPE": "mcp",
        "VECTOR_LAKE_VECTOR_INDEX": "auto",
    },
}


def resolve_profile(profile_name: str) -> dict[str, str]:
    key = str(profile_name or "").strip().lower()
    if key not in CONFIG_PROFILES:
        raise ValueError(
            f"Unsupported profile {profile_name!r}; expected one of {sorted(CONFIG_PROFILES)}"
        )
    return dict(CONFIG_PROFILES[key])


def apply_profile(
    profile_name: str,
    env: MutableMapping[str, str] | None = None,
) -> dict[str, str]:
    """Apply profile defaults via ``setdefault`` so explicit operator overrides always win."""
    defaults = resolve_profile(profile_name)
    target = os.environ if env is None else env
    applied: dict[str, str] = {}
    for key, val in defaults.items():
        if key not in target or not str(target.get(key) or "").strip():
            target[key] = val
            applied[key] = val
    return applied


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def init_workspace(
    memory_dir: str | Path,
    *,
    backend: str = "agy",
    profile: str = "local-standard",
    config_path: str | Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Initialize a fresh KnowWeave workspace in one command (BOM-less UTF-8 JSON)."""
    norm_backend = str(backend or "").strip().lower()
    if norm_backend not in VALID_BACKENDS:
        raise ValueError(f"Unsupported backend {backend!r}; expected one of {list(VALID_BACKENDS)}")
    profile_defaults = resolve_profile(profile)

    mem_path = Path(memory_dir).expanduser().resolve()
    if mem_path == mem_path.parent:
        raise ValueError(f"Refusing to initialize filesystem anchor as memory_dir: {mem_path}")
    raw_dir = mem_path / "raw"
    wiki_dir = mem_path / "wiki"
    meta_dir = wiki_dir / ".meta"
    db_path = meta_dir / "vector_lake.db"
    cfg_path = Path(config_path).expanduser().resolve() if config_path else (_repo_root() / "config.json")

    if cfg_path.exists() and not force:
        raise FileExistsError(
            f"Config file already exists at {cfg_path}; review/merge it or pass --force to overwrite."
        )

    raw_dir.mkdir(parents=True, exist_ok=True)
    meta_dir.mkdir(parents=True, exist_ok=True)

    purpose_dest = mem_path / "purpose.md"
    purpose_created = False
    if not purpose_dest.exists() or force:
        template_purpose = _repo_root() / "docs" / "examples" / "purpose.md"
        if template_purpose.is_file():
            shutil.copyfile(template_purpose, purpose_dest)
            purpose_created = True
        else:
            purpose_dest.write_text(
                "---\npurpose_version: \"12.0\"\nintent_keywords: [\"knowledge\"]\n"
                "intent_weight_boost: 0.1\nscope:\n  core: [\"general\"]\n  edge: [\"notes\"]\n"
                "  excluded: []\n  marketing_noise: [\"advertisement\"]\n"
                "evidence_tiers:\n  primary: \"Direct primary source\"\n"
                "sir_registry:\n  - id: \"SIR-001\"\n    status: \"active\"\n"
                "    review_after: \"2027-12-31\"\n    signal_keywords: [\"knowledge\"]\n"
                "synthesis_policy:\n  min_distinct_sources: 2\n  min_tension_intensity: 0.7\n---\n\n# Purpose\n",
                encoding="utf-8",
            )
            purpose_created = True

    config_payload = {
        "memory_dir": str(mem_path).replace("\\", "/"),
        "ingest": {"backend": norm_backend},
        "profile": str(profile).strip().lower(),
        "target_directories": [str(raw_dir).replace("\\", "/")],
        "exclude_paths": ["stocks/", "garmin/", "personal-insights/"],
        "supported_extensions": [".md", ".txt"],
        "processed_files_path": "data/processed_files.json",
    }
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(config_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "memory_dir": str(mem_path),
        "raw_dir": str(raw_dir),
        "db_path": str(db_path),
        "config_path": str(cfg_path),
        "purpose_path": str(purpose_dest),
        "purpose_created": purpose_created,
        "backend": norm_backend,
        "profile": str(profile).strip().lower(),
        "profile_defaults": profile_defaults,
        "next_steps": [
            f"python cli.py up --profile {str(profile).strip().lower()} --dry-run",
            "python cli.py status --json",
        ],
    }
