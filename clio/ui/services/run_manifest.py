"""Immutable input identity for Run preview/start handoff."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from clio._constants import VIDEO_EXTENSIONS
from clio.ui.services.run_recovery import pipeline_config_fingerprint


def _video_inventory(config: Any) -> list[dict[str, Any]]:
    project_dir = Path(config.project_dir).resolve()
    raw_input = getattr(config, "input", None)
    input_path = Path(raw_input) if raw_input else project_dir
    if not input_path.is_absolute():
        input_path = project_dir / input_path
    roots = [input_path]
    paths: set[Path] = set()
    for root in roots:
        if root.is_file() and root.suffix.lower() in VIDEO_EXTENSIONS:
            paths.add(root.resolve())
        elif root.is_dir():
            paths.update(
                p.resolve()
                for p in root.rglob("*")
                if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS and "output" not in p.parts
            )
    records: list[dict[str, Any]] = []
    for path in sorted(paths, key=lambda item: str(item).casefold()):
        try:
            stat = path.stat()
        except OSError:
            records.append({"path": str(path), "missing": True})
            continue
        records.append({"path": str(path), "size": stat.st_size, "mtime_ns": stat.st_mtime_ns})
    return records


def run_manifest_fingerprint(
    config: Any,
    *,
    steps: list[str] | None,
    day_label: str,
    all_days: bool,
    files: list[str] | None,
    episode_id: str | None,
    scope_kind: str | None = None,
    scope_id: str | None = None,
    use_transcripts: bool,
) -> str:
    """Return a deterministic fingerprint for the exact Run handoff scope.

    The digest intentionally includes source file size and nanosecond mtime, the
    resolved project, selection scope, and output-affecting config fingerprint.
    It is a handoff guard rather than a content hash; expensive media hashing is
    left to artifact lineage checks.
    """
    project_dir = Path(config.project_dir).resolve()
    try:
        config_fingerprint = pipeline_config_fingerprint(config)
    except (OSError, TypeError, ValueError):
        # Lightweight route test doubles may not contain real template paths.
        # The production AppConfig path always uses the canonical fingerprint.
        config_fingerprint = repr(getattr(config, "project_cfg", None))
    payload = {
        "project_dir": str(project_dir),
        "steps": list(steps or []),
        "day_label": day_label,
        "all_days": bool(all_days),
        "files": sorted(str(Path(item).as_posix()) for item in (files or [])),
        "episode_id": episode_id,
        "scope_kind": scope_kind,
        "scope_id": scope_id,
        "use_transcripts": bool(use_transcripts),
        "config": config_fingerprint,
        "videos": _video_inventory(config),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()
