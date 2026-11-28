"""File-system utilities for the UI server.

Module-level helpers extracted from server.py:
- basename safety checks
- directory scanning (texts dirs, drives)
- atomic file writes
- config type coercion
- video matching (compressed <-> original)
- range-based video streaming
- text/script file resolution
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import re
import shutil
import string
import sys
from http import HTTPStatus
from pathlib import Path
from typing import Any

import yaml

from clio._constants import VIDEO_EXTS
from clio.config.loader import _filter_project_only
from clio.identity import SEGMENT_SUFFIX_RE
from clio.utils import path_write_lock, validate_within_root
from clio.vmeta import VideoIndex, VideoMeta
from clio.yaml_io import YAMLError as RoundTripYAMLError
from clio.yaml_io import dump_yaml_document, load_yaml_document

logger = logging.getLogger(__name__)


def _normalized_relative_subdir(value: str | Path | None) -> str | None:
    """Return a safe output-relative subdir, or None when invalid/empty."""
    from pathlib import PurePosixPath

    from clio.config.validators import _require_relative_subdir

    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        _require_relative_subdir("subdir", raw)
    except ValueError:
        return None
    return PurePosixPath(raw.replace("\\", "/")).as_posix()


def _is_safe_basename(name: str) -> bool:
    if not name or len(name) > 200:
        return False
    if "/" in name or "\\" in name or ".." in name:
        return False
    if any(char in name for char in '<>:"|?*'):
        return False
    return not any(ord(c) < 0x20 or ord(c) == 0x7F for c in name)


def _configured_subdir(cfg: Any, section: str, field: str, default: str) -> str:
    """Return a safe output-relative subdir from *cfg*, falling back to *default*."""
    section_cfg = getattr(cfg, section, None)
    raw = getattr(section_cfg, field, None) if section_cfg is not None else None
    if not isinstance(raw, str):
        return default
    return _normalized_relative_subdir(raw) or default


def _artifact_dir(
    proj_out: Path,
    cfg: Any,
    *,
    path_attr: str,
    section: str,
    field: str,
    default: str,
) -> Path:
    """Resolve one artifact directory under *proj_out* from the effective config."""
    configured = getattr(cfg, path_attr, None)
    if isinstance(configured, Path):
        return configured
    return proj_out / _configured_subdir(cfg, section, field, default)


def _find_texts_dirs(output_dir: Path, *, preferred_subdir: str | None = None) -> list[Path]:
    """Return texts* subdirectories (configured name first, then texts / texts - *)."""
    if not output_dir or not output_dir.is_dir():
        return []
    found: list[Path] = []
    seen: set[str] = set()

    def _add(d: Path) -> None:
        if not d.is_dir():
            return
        try:
            key = str(d.resolve())
        except OSError:
            key = str(d)
        if key in seen:
            return
        seen.add(key)
        found.append(d)

    if preferred_subdir:
        normalized = _normalized_relative_subdir(preferred_subdir)
        if normalized:
            _add(output_dir / normalized)

    try:
        entries = sorted(output_dir.iterdir())
    except OSError:
        return found
    for d in entries:
        if d.is_dir() and (d.name == "texts" or d.name.startswith("texts - ")):
            _add(d)
    return found


_VERSION_RE = re.compile(r"^[0-9a-f]{16}$")


class ArtifactConflictError(Exception):
    """Raised when an artifact changed after the client loaded it."""

    def __init__(self, current_version: str | None) -> None:
        super().__init__(current_version or "")
        self.current_version = current_version


def content_version(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def read_with_version(path: Path) -> tuple[bytes, str]:
    """Read *path* and return its bytes with a content hash under the path lock."""
    with path_write_lock(path):
        data = path.read_bytes()
    return data, content_version(data)


def save_with_version(
    path: Path,
    data: bytes,
    expected_version: str | None = None,
) -> str:
    """Write *data* after checking *expected_version*; return the new version.

    ``expected_version=None`` keeps legacy clients working. The version check
    and the atomic write share the same per-path lock, so two stale writers
    cannot both succeed.
    """
    with path_write_lock(path):
        if expected_version is not None:
            try:
                current_data = path.read_bytes()
            except FileNotFoundError:
                current_version = None
            else:
                current_version = content_version(current_data)
            if current_version != expected_version:
                raise ArtifactConflictError(current_version)
        _save_atomic(path, data)
    return content_version(data)


def parse_if_match(value: Any) -> str | None:
    """Return a supported version from an If-Match header, else None.

    Non-string values (including unittest MagicMock headers) are ignored so
    old clients and tests keep the unconditional-write behavior.
    """
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if candidate == "*":
        return None
    if candidate.startswith("W/"):
        candidate = candidate[2:].strip()
    if len(candidate) >= 2 and candidate[0] == '"' and candidate[-1] == '"':
        candidate = candidate[1:-1]
    return candidate if _VERSION_RE.fullmatch(candidate) else None


def request_version(handler: Any) -> str | None:
    try:
        headers = handler.headers
        raw = headers.get("If-Match")
    except (AttributeError, TypeError):
        return None
    return parse_if_match(raw)


def version_headers(version: str) -> dict[str, str]:
    return {"X-Content-Version": version, "ETag": f'"{version}"'}


def _save_atomic(path: Path, data: bytes) -> None:
    """Serialize writes per resolved path, then write atomically."""
    with path_write_lock(path):
        _save_atomic_unlocked(path, data)


def _save_atomic_unlocked(path: Path, data: bytes) -> None:
    """Atomically write *data* while preserving prior backups (GAP-P2-02).

    - New content is written to an exclusive temp and renamed into place.
    - If *path* exists and ``.bak`` already exists, the previous ``.bak`` is
      rotated aside (timestamped) before the current file becomes the new bak —
      so a corrupt primary cannot clobber the last known-good backup.
    - If only ``.bak`` exists (no primary), it is left untouched.
    - Parent directory is fsynced after replace; prior mode bits are preserved.
    """
    import os
    import time

    from clio.utils import _exclusive_random_tmp, _fsync_dir, _throttled_cleanup_stale_atomic_tmps

    path.parent.mkdir(parents=True, exist_ok=True)
    _throttled_cleanup_stale_atomic_tmps(path)
    existing_mode: int | None = None
    if path.exists():
        try:
            existing_mode = path.stat().st_mode & 0o777
        except OSError:
            existing_mode = None
    bak = path.with_suffix(path.suffix + ".bak")
    tmp, fd = _exclusive_random_tmp(path)
    bak_tmp: Path | None = None
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if existing_mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(tmp, existing_mode)
        if path.exists():
            if bak.exists():
                rotated = path.with_suffix(path.suffix + f".bak.{time.time_ns()}")
                try:
                    bak.replace(rotated)
                except OSError:
                    shutil.copy2(bak, rotated)
            # Copy the current primary aside first, then atomically install it
            # as the backup. Moving the primary to ``.bak`` used to leave a
            # window where *path* did not exist before the new file was
            # renamed in (O-11).
            bak_tmp, bak_fd = _exclusive_random_tmp(path)
            os.close(bak_fd)
            shutil.copy2(path, bak_tmp)
            with contextlib.suppress(OSError), bak_tmp.open("rb") as f:
                os.fsync(f.fileno())
            if existing_mode is not None:
                with contextlib.suppress(OSError):
                    os.chmod(bak_tmp, existing_mode)
            os.replace(bak_tmp, bak)
            bak_tmp = None
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        tmp.unlink(missing_ok=True)
        if bak_tmp is not None:
            with contextlib.suppress(OSError):
                bak_tmp.unlink(missing_ok=True)
        raise
    _prune_rotated_backups(path)


def _prune_rotated_backups(path: Path, keep: int = 3) -> None:
    """Keep at most *keep* timestamped ``.bak.*`` sidecars besides ``.bak``."""
    bak = path.with_suffix(path.suffix + ".bak")
    rotated = sorted(
        (p for p in path.parent.glob(path.name + ".bak.*") if p.is_file() and p != bak),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in rotated[keep:]:
        with contextlib.suppress(OSError):
            old.unlink()


def _create_project_yaml(proj_dir: Path, config_path: Path | None, proj_out: Path) -> Path | None:
    """Create project.yaml from global config template, with paths adjusted to the project.

    Returns the project.yaml path, or None if no global config is available.
    """
    if not config_path or not config_path.is_file():
        return None
    target = proj_dir / "project.yaml"
    if target.is_file():
        return target  # already exists
    try:
        raw = load_yaml_document(config_path)
        if not isinstance(raw, dict):
            raise TypeError("global config root must be a mapping")
        paths = raw.get("paths", {})
        if not isinstance(paths, dict):
            raise TypeError("global config paths must be a mapping")
        paths.pop("input_dir", None)
        paths.pop("recursive", None)
        paths["output_dir"] = str(proj_out.resolve())
        raw["paths"] = paths
        ai = raw.setdefault("ai", {})
        if not isinstance(ai, dict):
            raise TypeError("global config ai must be a mapping")
        ai.setdefault("context", "")
        _inject_provider_defaults(raw)
        _inject_whisper_defaults(raw)
        # Strip global-only fields (providers, ffmpeg paths, codec params, etc.)
        # to prevent API key metadata from leaking into project.yaml.  Delete
        # in place so the global template's comments survive on kept keys.
        project_only = _filter_project_only(raw)
        for section in list(raw):
            if section not in project_only:
                del raw[section]
        for section, kept in project_only.items():
            if isinstance(raw.get(section), dict):
                for key in list(raw[section]):
                    if key not in kept:
                        del raw[section][key]
        yml = dump_yaml_document(raw)
        _save_atomic(target, yml.encode("utf-8"))
        return target
    except (OSError, yaml.YAMLError, RoundTripYAMLError, TypeError, ValueError):
        return None


def _inject_provider_defaults(raw: dict) -> None:
    """Inject default provider fields into
    the ai.providers section of a config dict. Only touches provider blocks."""
    providers = raw.get("ai", {}).get("providers", {})
    for _pname, pcfg in providers.items():
        if isinstance(pcfg, dict):
            pcfg.setdefault("requests_per_minute", 0)
            pcfg.setdefault("retry_attempts", 2)
            pcfg.setdefault("timeout_sec", 120.0)
            pcfg.setdefault("max_tokens", 0)
            pcfg.setdefault("file_wait_timeout_sec", 300.0)
            pcfg.setdefault("video_upload_max_mb", 200)
            pcfg.setdefault("poll_interval_sec", 5)


def _inject_whisper_defaults(raw: dict) -> None:
    """Inject default whisper fields into a config dict."""
    whisper = raw.setdefault("whisper", {})
    if isinstance(whisper, dict):
        whisper.setdefault("enabled", True)
        whisper.setdefault("model_size", "medium")
        whisper.setdefault("language", "zh")
        whisper.setdefault("device", "auto")
        whisper.setdefault("max_segments_per_clip", 5)
        whisper.setdefault("transcripts_subdir", "transcripts")
        whisper.setdefault("hf_endpoint", "")  # 空=官方地址；国内可设 https://hf-mirror.com
        whisper.setdefault("poll_timeout_sec", 30 * 60)


def _migrate_project_configs(projects_root: Path) -> tuple[int, list[str]]:
    """Scan for project.yaml files and inject missing provider defaults.
    Returns (count_updated, list of errors)."""
    updated = 0
    errors: list[str] = []
    if not projects_root.is_dir():
        return updated, errors
    for proj_dir in sorted(projects_root.iterdir()):
        if not proj_dir.is_dir():
            continue
        proj_yaml = proj_dir / "project.yaml"
        if not proj_yaml.is_file():
            continue
        try:
            raw = load_yaml_document(proj_yaml)
            before = dump_yaml_document(raw)
            _inject_provider_defaults(raw)
            _inject_whisper_defaults(raw)
            after = dump_yaml_document(raw)
            if before != after:
                _save_atomic(proj_yaml, after.encode("utf-8"))
                updated += 1
        except Exception as e:  # noqa: BLE001 - one broken project must not stop the batch migration
            errors.append(f"{proj_dir.name}: {e}")
    return updated, errors


def _list_drives() -> list[str]:
    """Quickly list available Windows drive letters (avoid Path.is_dir() timeout on network drives)."""
    if sys.platform != "win32":
        return []
    try:
        import ctypes

        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        return [f"{d}:\\" for d in string.ascii_uppercase if bitmask & (1 << (ord(d) - ord("A")))]
    except (AttributeError, OSError):
        # fallback: traditional approach
        return [f"{d}:\\" for d in string.ascii_uppercase if Path(f"{d}:\\").is_dir()]


def _path_result(path: Path, *, catch_oserror: bool = False) -> str:
    try:
        return str(path.resolve()) if path.is_file() else str(path)
    except OSError:
        if catch_oserror:
            return str(path)
        raise


def _find_vmeta_original(stem: str, comp_dir: Path | None) -> str | None:
    if comp_dir is None:
        return None
    for candidate in comp_dir.glob(f"{stem}.*"):
        if candidate.suffix.lower() not in VIDEO_EXTS:
            continue
        meta = VideoMeta.read(candidate)
        if meta is not None:
            return _path_result(Path(meta.source_path))
    return None


def _unique_stem_match(selected: list[Path], needle: str) -> Path | None:
    hits = [p for p in selected if p.stem.lower() == needle]
    return hits[0] if len(hits) == 1 else None


def _find_selected_original(suffix: str, lookup_dir: Path | None, project_dir: Path | None) -> tuple[str | None, bool]:
    if not lookup_dir:
        return None, False
    from clio.tasks._video_loader import load_selected_videos

    selected = load_selected_videos(lookup_dir)
    if not selected:
        return None, False
    hit = _unique_stem_match(selected, suffix)
    if hit is not None:
        return _path_result(hit, catch_oserror=True), True
    base = SEGMENT_SUFFIX_RE.sub("", suffix)
    if base != suffix:
        hit = _unique_stem_match(selected, base)
        if hit is not None:
            return _path_result(hit, catch_oserror=True), True
    # videos.json present but no unique match: do not fall through to a
    # project_dir scan, which would miss external-only selections.
    return None, project_dir is not None


def _find_legacy_original(scan_dir: Path | None, suffix: str) -> str | None:
    if scan_dir is None:
        return None
    stem_hits = [p for p in sorted(scan_dir.iterdir()) if p.is_file() and p.stem.lower() == suffix]
    if len(stem_hits) == 1:
        return str(stem_hits[0].resolve())
    if len(stem_hits) > 1:
        return None
    base = SEGMENT_SUFFIX_RE.sub("", suffix)
    if base == suffix:
        return None
    base_hits = [p for p in sorted(scan_dir.iterdir()) if p.is_file() and p.stem.lower() == base]
    if len(base_hits) == 1:
        return str(base_hits[0].resolve())
    return None


def _find_original_for_compressed(
    stem: str, fallback_dir: Path, comp_dir: Path | None = None, project_dir: Path | None = None
) -> str | None:
    """For a compressed stem like '001_GL010695', find the matching original path.

    Returns an absolute path string when possible (external originals via .vmeta /
    videos.json), otherwise a basename under fallback_dir/project_dir for legacy.
    """
    vmeta_match = _find_vmeta_original(stem, comp_dir)
    if vmeta_match is not None:
        return vmeta_match

    if "_" not in stem:
        return None
    suffix = stem.split("_", 1)[1].lower()

    lookup_dir = project_dir or fallback_dir
    selected_match, selected_was_complete = _find_selected_original(suffix, lookup_dir, project_dir)
    if selected_match is not None:
        return selected_match
    if selected_was_complete:
        return None

    scan_dir = (
        fallback_dir if fallback_dir.is_dir() else (project_dir if project_dir and project_dir.is_dir() else None)
    )
    return _find_legacy_original(scan_dir, suffix)


def _scan_compressed_for_original(stem: str, comp_dir: Path) -> list[tuple[str, str]] | None:
    """Directory-scan matches for an original stem (legacy / vindex fallback)."""
    needle = stem.lower()
    exact: list[tuple[str, str]] = []
    seg_matches: list[tuple[str, str]] = []
    for p in sorted(comp_dir.iterdir()):
        if p.suffix.lower() not in VIDEO_EXTS or "_" not in p.stem:
            continue
        idx, rest = p.stem.split("_", 1)
        rest_l = rest.lower()
        if rest_l == needle:
            exact.append((p.name, idx))
            continue
        seg_prefix = needle + "_seg"
        if rest_l.startswith(seg_prefix) and rest_l[len(seg_prefix) :].isdigit():
            seg_matches.append((p.name, idx))
    if exact:
        exact.sort(key=lambda m: m[1])
        return exact
    if not seg_matches:
        return None
    seg_matches.sort(key=lambda m: m[1])
    return seg_matches


def _find_compressed_for_original(stem: str, comp_dir: Path) -> list[tuple[str, str]] | None:
    """For an original stem like 'GL010695', find matching compressed file(s) and
    their indices. Prefers .vindex for O(1) lookup; falls back to directory scan
    for legacy projects or incomplete/stale .vindex entries.
    Returns a sorted list of (compressed_basename, index) tuples,
    or None if not found. For split videos, returns all segments sorted by index.
    """
    if not comp_dir.is_dir():
        return None

    disk = _scan_compressed_for_original(stem, comp_dir)

    # Try .vindex first (O(1)); if incomplete vs disk, prefer disk to avoid misses.
    vindex = VideoIndex.read(stem, comp_dir)
    if vindex is not None:
        matches = [(p.name, s.index) for s in vindex.segments if (p := comp_dir / s.filename).is_file()]
        matches.sort(key=lambda m: m[1])
        if matches and (disk is None or len(matches) >= len(disk)):
            return matches

    return disk


def _coerce_config_types(new_val: Any, ref_val: Any) -> Any:
    if ref_val is None:
        return new_val
    if isinstance(ref_val, bool):
        if isinstance(new_val, str):
            return new_val.lower() in ("true", "1", "yes")
        return bool(new_val)
    if isinstance(ref_val, int):
        if new_val is None:
            return None
        try:
            return int(new_val)
        except (ValueError, TypeError):
            return new_val
    if isinstance(ref_val, float):
        if new_val is None:
            return None
        try:
            return float(new_val)
        except (ValueError, TypeError):
            return new_val
    if isinstance(ref_val, str):
        return str(new_val) if not isinstance(new_val, str) else new_val
    if isinstance(ref_val, list) and isinstance(new_val, list):
        if ref_val and new_val:
            return [_coerce_config_types(n, ref_val[0]) for n in new_val]
        return new_val
    if isinstance(ref_val, dict) and isinstance(new_val, dict):
        result = {}
        for k in ref_val:
            if k in new_val:
                result[k] = _coerce_config_types(new_val[k], ref_val[k])
        for k in new_val:
            if k not in result:
                result[k] = new_val[k]
        return result
    return new_val


_VIDEO_MIME = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".m4v": "video/x-m4v",
    ".lrv": "video/mp4",
}


def _send_range_not_satisfiable(handler, size: int) -> None:
    """416 with required Content-Range: bytes */size (RFC 7233)."""
    handler.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
    handler.send_header("Content-Range", f"bytes */{size}")
    handler.send_header("Content-Length", "0")
    handler.end_headers()


def send_video_range(handler, path: Path) -> None:
    """Respond to a Range-based video request.

    Supports full and partial (bytes=start-end, bytes=-N) range requests.
    Range must be a single exact ``bytes=…`` unit (no trailing junk).
    HEAD returns the same headers without a body.
    """
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        handler.send_error(HTTPStatus.NOT_FOUND)
        return
    rng = handler.headers.get("Range")
    if rng:
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
        if not m or (m.group(1) == "" and m.group(2) == ""):
            _send_range_not_satisfiable(handler, size)
            return
        start_s, end_s = m.group(1), m.group(2)
        if start_s == "" and end_s != "":
            suffix_len = int(end_s)
            start = max(0, size - suffix_len)
            end = size - 1
        else:
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else size - 1
        if start >= size or start > end:
            _send_range_not_satisfiable(handler, size)
            return
        end = min(end, size - 1)
        length = end - start + 1
        if length <= 0:
            _send_range_not_satisfiable(handler, size)
            return
        handler._http_response_bytes = length
        handler.send_response(206)
        handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        handler.send_header("Content-Length", str(length))
    else:
        start = 0
        length = size
        handler._http_response_bytes = size
        handler.send_response(200)
        handler.send_header("Content-Length", str(size))
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Type", _VIDEO_MIME.get(path.suffix.lower(), "video/mp4"))
    handler.send_header("Cache-Control", "private, max-age=3600")
    handler.end_headers()
    if getattr(handler, "command", "GET").upper() == "HEAD":
        return
    with path.open("rb") as f:
        f.seek(start)
        remaining = length
        chunk = 1024 * 1024
        try:
            while remaining > 0:
                buf = f.read(min(chunk, remaining))
                if not buf:
                    break
                handler.wfile.write(buf)
                remaining -= len(buf)
        except (TimeoutError, OSError) as exc:
            # A slow or vanished client must not produce a traceback or keep
            # the handler alive; one debug line is enough to diagnose it.
            logger.debug("video stream write aborted by client: %s: %s", type(exc).__name__, exc)
            return


def _validated_artifact_file(candidate: Path, root: Path) -> Path | None:
    """Return *candidate* only when it is a real file inside *root*.

    Rejects relative symlinks (and symlinked parent directories) that would
    otherwise let a texts/scripts link read or overwrite a file outside the
    project output tree.
    """
    try:
        resolved = validate_within_root(candidate, root)
    except (ValueError, OSError):
        return None
    return resolved if resolved.is_file() else None


def resolve_texts(
    basename: str,
    proj_out: Path | None,
    output_dir: Path,
    config: Any | None = None,
) -> Path | None:
    if not _is_safe_basename(basename):
        return None
    base = proj_out or output_dir
    configured = _artifact_dir(
        base, config, path_attr="texts_dir", section="analyze", field="texts_subdir", default="texts"
    )
    candidates: list[Path] = []
    for d in (
        configured,
        *_find_texts_dirs(base, preferred_subdir=_configured_subdir(config, "analyze", "texts_subdir", "texts")),
    ):
        if d.is_dir() and d not in candidates:
            candidates.append(d)
    for d in candidates:
        found = _validated_artifact_file(d / basename, base)
        if found is not None:
            return found
    return None


def resolve_in(
    subdir: str,
    basename: str,
    proj_out: Path | None,
    output_dir: Path,
    config: Any | None = None,
) -> Path | None:
    if not _is_safe_basename(basename):
        return None
    if subdir == "texts":
        return resolve_texts(basename, proj_out, output_dir, config)
    base = proj_out or output_dir
    if subdir == "scripts":
        d = _artifact_dir(
            base, config, path_attr="scripts_dir", section="script", field="scripts_subdir", default="scripts"
        )
    else:
        # Other subdirs (covers, plans, ...) are fixed protocol values.
        d = base / subdir
    if not d.is_dir():
        return None
    return _validated_artifact_file(d / basename, base)
