"""Additive derived snapshot for near-instant app startup.

Never modifies or replaces the authoritative cache files in `data/search_cache/`
or `data/scoring_cache.jsonl`. If the snapshot is missing or stale, the app
falls back to reading the real caches normally.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any

from project_aether.agents.analyst import PatentAssessment
from project_aether.core.config import get_config
from project_aether.tools.inpadoc import StatusAnalysis, StatusSeverity
from project_aether.utils.artifacts import DashboardArtifact

logger = logging.getLogger("ProjectAether.StartupSnapshot")

SNAPSHOT_VERSION = 1


def get_snapshot_path(data_dir: Path | None = None) -> Path:
    root = data_dir if data_dir is not None else get_config().database_path.parent
    return root / "startup_snapshot.json"


def compute_cache_signature(data_dir: Path | None = None) -> str:
    """Cheap fingerprint of local search, scoring, and review database files."""
    root = data_dir if data_dir is not None else get_config().database_path.parent
    parts: list[str] = []
    for name in ("scoring_cache.jsonl", "aether.db", "keyword_cache.json"):
        p = root / name
        if p.is_file():
            st = p.stat()
            parts.append(f"{name}:{st.st_size}:{st.st_mtime_ns}")
    search_dir = root / "search_cache"
    if search_dir.is_dir():
        search_files = sorted(
            p
            for p in search_dir.glob("*.json")
            if p.is_file() and ".partial." not in p.name and p.name != "active_search.json"
        )
        parts.append(f"sc_n:{len(search_files)}")
        for p in search_files:
            st = p.stat()
            parts.append(f"{p.name}:{st.st_size}:{st.st_mtime_ns}")
    return "|".join(parts)


def _assessment_to_dict(assessment: PatentAssessment) -> dict[str, Any]:
    data = asdict(assessment)
    sa = data.get("status_analysis")
    if isinstance(sa, dict) and isinstance(sa.get("severity"), StatusSeverity):
        sa["severity"] = sa["severity"].value
    return data


def _dict_to_assessment(data: dict[str, Any]) -> PatentAssessment:
    sa_raw = dict(data.get("status_analysis") or {})
    sev = sa_raw.get("severity")
    if isinstance(sev, str):
        try:
            sa_raw["severity"] = StatusSeverity(sev)
        except ValueError:
            sa_raw["severity"] = StatusSeverity.UNKNOWN
    status_analysis = StatusAnalysis(**sa_raw)
    kwargs = {k: v for k, v in data.items() if k != "status_analysis"}
    return PatentAssessment(status_analysis=status_analysis, **kwargs)


def save_startup_snapshot(
    *,
    dashboard: DashboardArtifact | None,
    assessments: list[PatentAssessment],
    scoring_note: str = "",
    warnings: list[str] | None = None,
    result_files: list[str] | None = None,
    data_dir: Path | None = None,
) -> None:
    """Atomically write the lightweight startup snapshot JSON."""
    if dashboard is None:
        return
    path = get_snapshot_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": SNAPSHOT_VERSION,
        "signature": compute_cache_signature(data_dir),
        "dashboard": asdict(dashboard),
        "assessments": [_assessment_to_dict(a) for a in assessments],
        "scoring_note": scoring_note or "",
        "warnings": list(warnings or []),
        "result_files": list(result_files or []),
    }
    tmp = path.with_suffix(".json.tmp")
    try:
        try:
            import orjson

            raw = orjson.dumps(payload)
            with tmp.open("wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
        except ImportError:
            with tmp.open("w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception as exc:
        logger.warning("Could not write startup snapshot: %s", exc)
        tmp.unlink(missing_ok=True)


def load_startup_snapshot(
    *,
    data_dir: Path | None = None,
    require_fresh: bool = True,
) -> dict[str, Any] | None:
    """Load the startup snapshot if present, valid, and (optionally) matching local caches."""
    path = get_snapshot_path(data_dir)
    if not path.is_file():
        return None
    try:
        try:
            import orjson

            payload = orjson.loads(path.read_bytes())
        except ImportError:
            payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("version") != SNAPSHOT_VERSION:
            return None
        if require_fresh and payload.get("signature") != compute_cache_signature(data_dir):
            return None
        dash_raw = payload.get("dashboard")
        if not isinstance(dash_raw, dict):
            return None
        dashboard = DashboardArtifact(**dash_raw)
        assessments = [
            _dict_to_assessment(item)
            for item in (payload.get("assessments") or [])
            if isinstance(item, dict)
        ]
        return {
            "dashboard": dashboard,
            "assessments": assessments,
            "scoring_note": str(payload.get("scoring_note") or ""),
            "warnings": list(payload.get("warnings") or []),
            "result_files": list(payload.get("result_files") or []),
        }
    except Exception as exc:
        logger.debug("Skipping unreadable startup snapshot %s: %s", path, exc)
        return None
