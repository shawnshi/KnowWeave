"""Declarative ontology registry for KnowWeave.

Built-in defaults mirror ``schema_validator``'s macro domains, registered verticals,
domain aliases, and controlled metric vocabulary. An optional ``MEMORY/ontology.yaml``
extends them additively without mutating the built-in constants.

Malformed ``ontology.yaml`` files fail closed with :class:`OntologyConfigError`.
"""

from __future__ import annotations

import copy
import threading
from pathlib import Path
from typing import Any

import yaml


class OntologyConfigError(ValueError):
    """Raised when ``ontology.yaml`` fails YAML parsing or schema validation."""


DEFAULT_METRIC_SPECS: dict[str, dict[str, Any]] = {
    "MedIT_Revenue": {"unit": "CNY", "kind": "currency", "conflict_threshold": 0.05},
    "Bids_Won": {"unit": "count", "kind": "count", "conflict_threshold": 0.05},
    "Market_Share": {"unit": "pct", "kind": "percent", "conflict_threshold": 0.05},
    "EMR_Level": {"unit": "level", "kind": "ordinal", "conflict_threshold": 0.01},
    "CHI_Level": {"unit": "level", "kind": "ordinal", "conflict_threshold": 0.01},
    "SLA": {"unit": "pct", "kind": "percent", "conflict_threshold": 0.01},
    "Bid_Count": {"unit": "count", "kind": "count", "conflict_threshold": 0.05},
    "Bid_Value_CNY": {"unit": "CNY", "kind": "currency", "conflict_threshold": 0.05},
    "FHIR_OMOP_Center_Count": {"unit": "count", "kind": "count", "conflict_threshold": 0.05},
    "IT_Budget_Change_Pct": {"unit": "pct", "kind": "percent", "conflict_threshold": 0.05},
    "Public_Cloud_Deployment_Ratio": {"unit": "ratio", "kind": "ratio", "conflict_threshold": 0.05},
    "Acceptance_Case_Count": {"unit": "count", "kind": "count", "conflict_threshold": 0.05},
    "Engineering_Test_RPS": {"unit": "req/s", "kind": "rate", "conflict_threshold": 0.10},
    "Engineering_Test_P99_MS": {"unit": "ms", "kind": "duration", "conflict_threshold": 0.10},
    "Engineering_Test_Error_Rate_Pct": {"unit": "pct", "kind": "percent", "conflict_threshold": 0.05},
    "GPU_Infrastructure_Cost_CNY": {"unit": "CNY", "kind": "currency", "conflict_threshold": 0.05},
    "API_Access_Fee_CNY": {"unit": "CNY", "kind": "currency", "conflict_threshold": 0.05},
    "Implementation_Duration_Days": {"unit": "days", "kind": "duration", "conflict_threshold": 0.10},
    "Implementation_Cost_CNY": {"unit": "CNY", "kind": "currency", "conflict_threshold": 0.05},
    "Project_Cancellation_Rate_Pct": {"unit": "pct", "kind": "percent", "conflict_threshold": 0.05},
    "SaaS_Value_Share_Pct": {"unit": "pct", "kind": "percent", "conflict_threshold": 0.05},
}

DEFAULT_ONTOLOGY: dict[str, Any] = {
    "schema_version": "1.0",
    "name": "medical-it-v8",
    "domains": [
        "Artificial_Intelligence",
        "Biomedicine",
        "Cognitive_Science",
        "Enterprise_Software",
        "General",
        "Medical_IT",
        "Policy_and_Governance",
        "Strategy_and_Business",
        "System_Architecture",
    ],
    "verticals": [
        "Academic_Sociology",
        "Agriculture_Machinery",
        "Arts",
        "Communication",
        "Consumer_Electronics",
        "History",
        "Mathematics",
        "Media",
        "Narratology",
        "Neuroscience",
        "New_Media",
        "Science",
        "Science_Epistemology",
        "Scientific_Research",
        "Sociology",
        "Space_Technology",
        "Study",
        "Tobacco",
    ],
    "domain_aliases": {
        "Healthcare_IT": "Medical_IT",
    },
    "metrics": DEFAULT_METRIC_SPECS,
}

_CACHE_LOCK = threading.RLock()
_CACHE: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}
_ACTIVE_CUSTOM: dict[str, Any] | None = None


def _resolve_ontology_path(memory_dir: Path | str | None = None) -> Path | None:
    if memory_dir is not None:
        return Path(memory_dir) / "ontology.yaml"
    try:
        from vector_lake.wiki_utils import get_memory_dir

        base = get_memory_dir()
    except Exception:
        return None
    if not base:
        return None
    return Path(base) / "ontology.yaml"


def _validate_str_list(value: Any, field: str, path: Path) -> list[str]:
    if not isinstance(value, list):
        raise OntologyConfigError(
            f"Invalid ontology '{field}' in {path}: expected a list of non-empty strings."
        )
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise OntologyConfigError(
                f"Invalid ontology '{field}' entry {item!r} in {path}: must be a non-empty string."
            )
        out.append(item.strip())
    return out


def _validate_alias_map(value: Any, path: Path) -> dict[str, str]:
    if not isinstance(value, dict):
        raise OntologyConfigError(
            f"Invalid ontology 'domain_aliases' in {path}: expected a mapping of alias -> target."
        )
    out: dict[str, str] = {}
    for k, v in value.items():
        if not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip():
            raise OntologyConfigError(
                f"Invalid ontology alias entry {k!r}: {v!r} in {path}."
            )
        out[k.strip()] = v.strip()
    return out


def _validate_metrics_map(value: Any, path: Path) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict):
        raise OntologyConfigError(
            f"Invalid ontology 'metrics' in {path}: expected a mapping of metric_key -> spec."
        )
    out: dict[str, dict[str, Any]] = {}
    for key, spec in value.items():
        if not isinstance(key, str) or not key.strip():
            raise OntologyConfigError(
                f"Invalid ontology metric key {key!r} in {path}: must be a non-empty string."
            )
        if not isinstance(spec, dict):
            raise OntologyConfigError(
                f"Invalid ontology metric spec for '{key}' in {path}: expected a mapping."
            )
        unit = str(spec.get("unit", "unit") or "unit").strip()
        kind = str(spec.get("kind", "numeric") or "numeric").strip()
        raw_thresh = spec.get("conflict_threshold", 0.05)
        try:
            threshold = float(raw_thresh)
        except (TypeError, ValueError) as exc:
            raise OntologyConfigError(
                f"Invalid conflict_threshold {raw_thresh!r} for metric '{key}' in {path}."
            ) from exc
        if not (0.0 <= threshold <= 1.0):
            raise OntologyConfigError(
                f"conflict_threshold {threshold} for metric '{key}' in {path} must be in [0.0, 1.0]."
            )
        normalized = dict(spec)
        normalized["unit"] = unit
        normalized["kind"] = kind
        normalized["conflict_threshold"] = threshold
        out[key.strip()] = normalized
    return out


def _parse_and_merge_file(path: Path) -> dict[str, Any]:
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise OntologyConfigError(f"Could not read ontology file {path}: {exc}") from exc
    try:
        parsed = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise OntologyConfigError(f"Malformed YAML in ontology file {path}: {exc}") from exc

    if parsed is None:
        parsed = {}
    if not isinstance(parsed, dict):
        raise OntologyConfigError(
            f"Invalid ontology root in {path}: expected a YAML mapping."
        )

    merged = copy.deepcopy(DEFAULT_ONTOLOGY)
    if "schema_version" in parsed and parsed["schema_version"] is not None:
        merged["schema_version"] = str(parsed["schema_version"])
    if "name" in parsed and isinstance(parsed["name"], str) and parsed["name"].strip():
        merged["name"] = parsed["name"].strip()

    if "domains" in parsed and parsed["domains"] is not None:
        extra_domains = _validate_str_list(parsed["domains"], "domains", path)
        merged["domains"] = sorted(set(merged["domains"]) | set(extra_domains))

    if "verticals" in parsed and parsed["verticals"] is not None:
        extra_verticals = _validate_str_list(parsed["verticals"], "verticals", path)
        merged["verticals"] = sorted(set(merged["verticals"]) | set(extra_verticals))

    if "domain_aliases" in parsed and parsed["domain_aliases"] is not None:
        extra_aliases = _validate_alias_map(parsed["domain_aliases"], path)
        merged["domain_aliases"].update(extra_aliases)

    if "metrics" in parsed and parsed["metrics"] is not None:
        extra_metrics = _validate_metrics_map(parsed["metrics"], path)
        merged["metrics"].update(extra_metrics)

    return merged


def clear_ontology_cache() -> None:
    """Clear the process-local ontology file cache."""
    global _ACTIVE_CUSTOM
    with _CACHE_LOCK:
        _CACHE.clear()
        _ACTIVE_CUSTOM = None


def get_loaded_custom_ontology() -> dict[str, Any] | None:
    """Return the last explicitly loaded custom ontology without touching disk or ambient roots."""
    with _CACHE_LOCK:
        return _ACTIVE_CUSTOM


def load_ontology(memory_dir: Path | str | None = None) -> dict[str, Any]:
    """Load the merged built-in + optional ``MEMORY/ontology.yaml`` ontology."""
    global _ACTIVE_CUSTOM
    path = _resolve_ontology_path(memory_dir)
    if path is None or not path.exists():
        return copy.deepcopy(DEFAULT_ONTOLOGY)
    try:
        st = path.stat()
    except OSError:
        return copy.deepcopy(DEFAULT_ONTOLOGY)

    key = str(path.resolve())
    stamp = (st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None and cached[0] == stamp:
            _ACTIVE_CUSTOM = cached[1]
            return copy.deepcopy(cached[1])
        merged = _parse_and_merge_file(path)
        _CACHE[key] = (stamp, merged)
        _ACTIVE_CUSTOM = merged
        return copy.deepcopy(merged)


def has_custom_ontology(memory_dir: Path | str | None = None) -> bool:
    """Return True if an ``ontology.yaml`` file exists under the memory root."""
    path = _resolve_ontology_path(memory_dir)
    return bool(path is not None and path.is_file())


def valid_domains(memory_dir: Path | str | None = None) -> frozenset[str]:
    return frozenset(load_ontology(memory_dir)["domains"])


def domain_verticals(memory_dir: Path | str | None = None) -> frozenset[str]:
    return frozenset(load_ontology(memory_dir)["verticals"])


def domain_aliases(memory_dir: Path | str | None = None) -> dict[str, str]:
    return dict(load_ontology(memory_dir)["domain_aliases"])


def controlled_metrics(memory_dir: Path | str | None = None) -> frozenset[str]:
    return frozenset(load_ontology(memory_dir)["metrics"].keys())


def metric_spec(metric_key: str, memory_dir: Path | str | None = None) -> dict[str, Any] | None:
    key = str(metric_key or "").strip()
    if not key:
        return None
    spec = load_ontology(memory_dir)["metrics"].get(key)
    return dict(spec) if isinstance(spec, dict) else None


def canonical_domain(domain: str | None, memory_dir: Path | str | None = None) -> str:
    value = str(domain or "").strip()
    if not value:
        return ""
    aliases = domain_aliases(memory_dir)
    return aliases.get(value, value)


def is_registered_domain(domain: str, memory_dir: Path | str | None = None) -> bool:
    ontology = load_ontology(memory_dir)
    value = str(domain or "").strip()
    canonical = ontology["domain_aliases"].get(value, value)
    return canonical in ontology["domains"] or canonical in ontology["verticals"]


def validate_ontology_file(path: Path | str) -> dict[str, Any]:
    """Validate an ``ontology.yaml`` file strictly and return a summary dict."""
    target = Path(path)
    if not target.is_file():
        raise OntologyConfigError(f"Ontology file not found: {target}")
    merged = _parse_and_merge_file(target)
    return {
        "valid": True,
        "path": str(target),
        "name": merged["name"],
        "schema_version": merged["schema_version"],
        "domain_count": len(merged["domains"]),
        "vertical_count": len(merged["verticals"]),
        "alias_count": len(merged["domain_aliases"]),
        "metric_count": len(merged["metrics"]),
    }


def export_default_ontology(target_path: Path | str, *, overwrite: bool = False) -> Path:
    """Write the built-in default ontology as a UTF-8 YAML file."""
    target = Path(target_path)
    if target.exists() and not overwrite:
        raise FileExistsError(f"Target ontology file already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(DEFAULT_ONTOLOGY, allow_unicode=True, sort_keys=False)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(target)
    return target
