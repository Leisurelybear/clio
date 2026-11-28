"""Cut task — clip video segments based on plan."""

from __future__ import annotations

import contextlib
import json
import subprocess
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from clio._constants import VIDEO_EXTS
from clio.config import AppConfig
from clio.cut import cut_one, parse_time_range
from clio.i18n import t
from clio.identity import SEGMENT_SUFFIX_RE, legacy_segment_offset_sec, load_identity, resolve_identity
from clio.log import format_duration, timed
from clio.plan_readiness import collect_media_index_aliases, expand_index_keys
from clio.processing_state import ProcessingState
from clio.tasks._helpers import (
    MediaSelection,
    _eta_line,
    _matches_selected_artifact,
    _matches_selected_stem,
    _project_selection_stems,
)
from clio.utils import (
    get_duration_sec,
    plan_day_stem,
    resolve_binary,
    safe_basename,
    sanitize_name,
    write_json_atomic,
    write_text_atomic,
)
from clio.vmeta import VideoMeta

_VIDEO_OUT_EXTS = {".mp4", ".mov", ".mkv", ".m4v", ".webm"}
_PROBE_FAILURES = (OSError, subprocess.SubprocessError, TypeError, ValueError)
CUT_BAK_SUFFIX = ".clio_bak"


@dataclass(frozen=True)
class _ResolvedCutMedia:
    video_path: Path
    compressed_path: Path
    media_index: str


class CutBackupConflictError(Exception):
    """Raised when a cut target and its backup coexist and no decision was given."""


def _legacy_segment_parts(stem: str) -> tuple[str, int] | None:
    match = SEGMENT_SUFFIX_RE.search(stem)
    if match is None or match.start() == 0:
        return None
    return stem[: match.start()], int(match.group(1))


def _indexed_files(directory: Path, raw_index: str, *, index_width: int, suffix: str | None = None) -> list[Path]:
    keys = expand_index_keys(raw_index, index_width=index_width)
    if not directory.is_dir() or not keys:
        return []
    return sorted(
        path
        for path in directory.iterdir()
        if path.is_file() and path.stem.split("_", 1)[0] in keys and (suffix is None or path.suffix.lower() == suffix)
    )


def resolve_cut_output_dir(config: AppConfig, day_label: str, output_dir: Path | None = None) -> Path:
    """Resolve where cut clips are written for a day.

    When *output_dir* is provided it must resolve under ``config.paths.output_dir``
    (R-033a). Raises ValueError if outside that root.
    """
    root = Path(config.paths.output_dir).expanduser().resolve()
    if output_dir is not None:
        out = Path(output_dir).expanduser().resolve()
        try:
            out.relative_to(root)
        except ValueError as e:
            raise ValueError(f"output_dir outside project output: {out}") from e
        return out
    day_dir = safe_basename(day_label)
    return (root / "cuts" / day_dir).resolve()


def list_existing_cut_videos(out_root: Path) -> list[str]:
    """Basenames of video files already present under a cut output directory."""
    if not out_root.is_dir():
        return []
    names: list[str] = []
    try:
        for p in sorted(out_root.iterdir()):
            if p.is_file() and p.suffix.lower() in _VIDEO_OUT_EXTS:
                names.append(p.name)
    except OSError:
        return []
    return names


def _cut_clip_stem(index: Any, title: str, position: int) -> str:
    return f"{safe_basename(index, max_len=30)}_{sanitize_name(title, max_len=30)}_seg_{position:03d}"


def _cut_artifact_plan(sequence: list[dict]) -> tuple[set[str], set[int]]:
    """Return expected artifact names and positions that cannot be regenerated."""
    names: set[str] = set()
    preserved_positions: set[int] = set()
    for position, segment in enumerate(sequence, start=1):
        index = segment.get("index", "")
        timeline = (segment.get("use_timeline") or "").strip()
        if not index or not timeline:
            preserved_positions.add(position)
            continue
        title = segment.get("title", "").strip()
        stem = _cut_clip_stem(index, title, position)
        names.add(f"{stem}.mp4")
        names.add(f"{stem}.json")
    return names, preserved_positions


def _planned_cut_artifact_names(sequence: list[dict]) -> set[str]:
    """Return clip and sidecar basenames that the current plan can generate."""
    names, _ = _cut_artifact_plan(sequence)
    return names


def _cut_artifact_position(path: Path) -> int | None:
    if not path.is_file() or path.suffix.lower() not in (_VIDEO_OUT_EXTS | {".json"}):
        return None
    prefix, separator, suffix = path.stem.rpartition("_seg_")
    if not prefix or not separator or not suffix.isdigit():
        return None
    return int(suffix)


def _move_stale_cut_artifacts(
    out_root: Path,
    expected_names: set[str],
    preserved_positions: set[int] | None = None,
) -> list[Path]:
    """Move generated artifacts absent from the current plan to recoverable backups."""
    moved: list[Path] = []
    if not out_root.is_dir():
        return moved
    preserved_positions = preserved_positions or set()
    for path in sorted(out_root.iterdir()):
        if path.name in expected_names:
            continue
        position = _cut_artifact_position(path)
        if position is None or position in preserved_positions:
            continue
        backup = path.with_name(path.name + CUT_BAK_SUFFIX)
        if backup.exists():
            raise CutBackupConflictError(t("task.cut.stale_backup_conflict", {"path": backup}))
        path.replace(backup)
        moved.append(backup)
        print(t("task.cut.stale_moved", {"name": path.name}))
    return moved


def replace_file_safely(dest: Path, write_fn) -> None:
    """Write *dest* via rename-backup → write → delete-backup; restore on failure.

    Matches product rule for re-cuts: keep old file until the new one succeeds.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    bak: Path | None = None
    if dest.exists():
        bak = dest.with_name(dest.name + ".clio_bak")
        if bak.exists():
            bak.unlink()
        dest.replace(bak)
    try:
        write_fn(dest)
    except Exception:
        if bak is not None and bak.exists():
            if dest.exists():
                with contextlib.suppress(OSError):
                    dest.unlink()
            bak.replace(dest)
        elif dest.exists():
            with contextlib.suppress(OSError):
                dest.unlink()
        raise
    if bak is not None and bak.exists():
        bak.unlink()


def target_path_for_cut_bak(bak: Path) -> Path | None:
    """Map foo.mp4.clio_bak → foo.mp4. Returns None if not a cut backup name."""
    name = bak.name
    if not name.endswith(CUT_BAK_SUFFIX):
        return None
    target_name = name[: -len(CUT_BAK_SUFFIX)]
    if not target_name:
        return None
    return bak.with_name(target_name)


def _restore_cut_backups(backups: list[Path]) -> None:
    """Put stale-artifact backups back under their original names (best effort)."""
    for backup in backups:
        target = target_path_for_cut_bak(backup)
        if target is None or not backup.is_file():
            continue
        with contextlib.suppress(OSError):
            if target.exists():
                target.unlink()
            backup.replace(target)


def list_orphaned_cut_backups(project_output_dir: Path) -> list[dict[str, str]]:
    """Find leftover *.clio_bak under output/cuts (interrupted re-cut).

    Each item: bak, target, day (relative day folder under cuts when known),
    and conflict=True when the target (a completed new cut) already exists.
    """
    cuts_root = Path(project_output_dir) / "cuts"
    if not cuts_root.is_dir():
        return []
    found: list[dict[str, str]] = []
    try:
        for bak in sorted(cuts_root.rglob(f"*{CUT_BAK_SUFFIX}")):
            if not bak.is_file():
                continue
            target = target_path_for_cut_bak(bak)
            if target is None:
                continue
            day = ""
            try:
                rel = bak.relative_to(cuts_root)
                if len(rel.parts) >= 2:
                    day = rel.parts[0]
            except ValueError:
                day = ""
            found.append(
                {
                    "bak": str(bak.resolve()),
                    "target": str(target.resolve()),
                    "day": day,
                    "name": target.name,
                    "conflict": "true" if target.exists() else "false",
                }
            )
    except OSError:
        return found
    return found


def restore_orphaned_cut_backup(bak: Path, *, keep_target: bool | None = None) -> dict[str, str]:
    """Resolve one cut backup.

    When the target file also exists, restoring the old file would discard a
    completed new cut, so an explicit decision is required (GAP-P1-06):
      - keep_target=True  -> delete the backup, keep the new target
      - keep_target=False -> delete the new target, restore the backup
      - keep_target=None  -> no decision; raise CutBackupConflictError
    """
    bak = Path(bak)
    target = target_path_for_cut_bak(bak)
    if target is None:
        raise ValueError(f"not a cut backup: {bak}")
    if not bak.is_file():
        raise FileNotFoundError(f"backup missing: {bak}")
    if target.exists() and keep_target is None:
        raise CutBackupConflictError(f"target and backup coexist; choose keep or restore: {target}")
    if target.exists():
        if keep_target:
            bak.unlink()
            return {"bak": str(bak), "target": str(target), "name": target.name, "kept": "target"}
        target.unlink()
    bak.replace(target)
    return {"bak": str(bak), "target": str(target), "name": target.name, "kept": "backup"}


def restore_orphaned_cut_backups(
    project_output_dir: Path,
    *,
    only: list[str] | None = None,
    keep_target: bool | None = None,
) -> dict[str, Any]:
    """Restore orphaned cut backups under output/cuts.

    only: optional list of absolute bak paths or target basenames to restore.
    keep_target: required decision when a target coexists with its backup.
        True keeps the new target (deletes the backup), False restores the old
        file; None leaves coexisting items unresolved and reports them as
        conflicts.
    """
    items = list_orphaned_cut_backups(project_output_dir)
    if only is not None:
        wanted = {str(Path(x)) for x in only} | set(only)
        items = [
            it
            for it in items
            if it["bak"] in wanted or it["target"] in wanted or it["name"] in wanted or Path(it["bak"]).name in wanted
        ]
    restored: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    conflicts: list[dict[str, str]] = []
    for it in items:
        try:
            restored.append(restore_orphaned_cut_backup(Path(it["bak"]), keep_target=keep_target))
        except CutBackupConflictError:
            conflicts.append(it)
        except OSError as e:
            errors.append({"bak": it["bak"], "error": str(e)})
    return {"restored": restored, "errors": errors, "conflicts": conflicts, "count": len(restored)}


def _compute_segment_offset(compressed_stem: str, comp_dir: Path, original_path: Path, ffprobe: str) -> float:
    """For a split segment, compute its start offset in the original video.
    Returns 0.0 if the file is not a segment or offset cannot be computed.
    """
    for p in comp_dir.glob(f"{compressed_stem}.*"):
        if p.suffix.lower() in VIDEO_EXTS:
            meta = VideoMeta.read(p)
            if meta and meta.split_info:
                return meta.split_info.offset_sec

    # 降级：原有估算逻辑
    parts = _legacy_segment_parts(compressed_stem.split("_", 1)[1] if "_" in compressed_stem else compressed_stem)
    if parts is None:
        return 0.0
    prefix, seg_num = parts
    if prefix.casefold() == original_path.stem.casefold():
        return 0.0
    prefix = prefix.lower()
    total = 0
    for p in sorted(comp_dir.iterdir()):
        if p.suffix.lower() not in VIDEO_EXTS:
            continue
        segment_parts = _legacy_segment_parts(p.stem.split("_", 1)[1] if "_" in p.stem else p.stem)
        if segment_parts is not None and segment_parts[0].lower() == prefix:
            total = max(total, segment_parts[1])
    if total <= 1:
        return 0.0
    try:
        dur = get_duration_sec(original_path, ffprobe)
    except _PROBE_FAILURES:
        return 0.0
    return round((seg_num - 1) * dur / total, 1)


def _cut_source_stem(video_path: Path, source: str) -> str:
    """Return the original source stem used by processing-state bookkeeping."""
    stem = video_path.stem
    if source == "original":
        return stem
    if "_" in stem:
        stem = stem.split("_", 1)[1]
    return SEGMENT_SUFFIX_RE.sub("", stem)


def _selected_cut_media(
    path: Path,
    project_selection: MediaSelection | None,
    *,
    artifact: bool = False,
) -> bool:
    return project_selection is None or _matches_selected_stem(path, project_selection, artifact=artifact)


def _cut_analysis_data(
    config: AppConfig,
    *,
    media_index: str,
    plan_index: str,
    project_selection: MediaSelection | None,
) -> dict[str, Any]:
    seen: set[Path] = set()
    for index in (media_index, plan_index):
        for path in _indexed_files(
            config.texts_dir,
            index,
            index_width=config.naming.index_width,
            suffix=".json",
        ):
            if path in seen:
                continue
            seen.add(path)
            if project_selection is not None and not _matches_selected_artifact(path, project_selection):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(data, dict):
                return data
    return {}


def _cut_compressed_candidates(
    config: AppConfig,
    comp_dir: Path,
    idx: str,
    project_selection: MediaSelection | None,
) -> list[Path]:
    return [
        path
        for path in _indexed_files(comp_dir, idx, index_width=config.naming.index_width)
        if path.suffix.lower() in VIDEO_EXTS and _selected_cut_media(path, project_selection, artifact=True)
    ]


def _legacy_media_owner(
    idx: str,
    aliases: Mapping[str, set[str]],
    *,
    index_width: int,
) -> str | None:
    """Resolve one legacy plan index to its unique current compressed index."""
    target_keys = expand_index_keys(idx, index_width=index_width)
    owners: set[str] = set()
    for alias, alias_owners in aliases.items():
        if target_keys.isdisjoint(expand_index_keys(alias, index_width=index_width)):
            continue
        owners.update(alias_owners)
    if len(owners) != 1:
        return None
    return next(iter(owners))


def _resolve_original_cut_media(
    config: AppConfig,
    compressed: Path,
    media_index: str,
    project_selection: MediaSelection | None,
) -> Path | None:
    # Prefer .vmeta: it directly identifies the original path (O(1), any depth).
    meta = VideoMeta.read(compressed)
    if meta is not None:
        src = meta.source_path_obj()
        if src.is_file():
            return src if _selected_cut_media(src, project_selection) else None

    # Reuse MediaIdentity for vindex/videos.json resolution before filename fallback.
    try:
        identity = resolve_identity(compressed, media_index, config.project_dir)
    except (OSError, ValueError):
        identity = None
    if identity is not None and identity.original_path:
        src = Path(identity.original_path)
        if src.is_file():
            return src if _selected_cut_media(src, project_selection) else None

    # Fallback: reverse the compressed name and consult videos.json.
    suffix = compressed.stem.split("_", 1)[1].lower() if "_" in compressed.stem else compressed.stem.lower()
    from clio.tasks._video_loader import source_videos

    videos = source_videos(config)

    def _unique_stem_hit(needle: str) -> Path | None:
        hits = [p for p in videos if p.stem.lower() == needle and _selected_cut_media(p, project_selection)]
        return hits[0] if len(hits) == 1 else None

    hit = _unique_stem_hit(suffix)
    if hit is not None:
        return hit
    orig_stem = SEGMENT_SUFFIX_RE.sub("", suffix)
    if orig_stem != suffix:
        return _unique_stem_hit(orig_stem)
    return None


def _resolve_cut_media(
    config: AppConfig,
    comp_dir: Path,
    idx: str,
    source: str,
    project_selection: MediaSelection | None,
    media_aliases: Mapping[str, set[str]] | None = None,
) -> _ResolvedCutMedia | None:
    """Resolve a plan index to current compressed media, then to the cut source.

    Exact current indexes always win. When no current file uses the plan index,
    only a unique MediaIdentity alias from older analysis artifacts is accepted.
    """
    aliases = media_aliases if media_aliases is not None else collect_media_index_aliases(config)
    media_index = str(idx).strip()
    candidates = _cut_compressed_candidates(config, comp_dir, media_index, project_selection)
    if not candidates:
        owner = _legacy_media_owner(media_index, aliases, index_width=config.naming.index_width)
        if owner is None:
            return None
        media_index = owner
        candidates = _cut_compressed_candidates(config, comp_dir, media_index, project_selection)
    if not candidates:
        return None

    compressed = candidates[0]
    if source == "compressed":
        return _ResolvedCutMedia(video_path=compressed, compressed_path=compressed, media_index=media_index)

    original = _resolve_original_cut_media(config, compressed, media_index, project_selection)
    if original is None:
        return None
    return _ResolvedCutMedia(video_path=original, compressed_path=compressed, media_index=media_index)


def _resolve_cut_video_path(
    config: AppConfig,
    comp_dir: Path,
    idx: str,
    source: str,
    project_selection: MediaSelection | None,
    media_aliases: Mapping[str, set[str]] | None = None,
) -> Path | None:
    resolved = _resolve_cut_media(config, comp_dir, idx, source, project_selection, media_aliases)
    return resolved.video_path if resolved is not None else None


def _record_cut_skip(
    *,
    video_path: Path | None,
    source: str,
    state: ProcessingState,
    tracker: Any | None,
    message: str,
    tracker_message: str,
) -> None:
    print(message)
    if video_path is not None:
        state.mark(video_path, "cut", "skipped")
    if tracker is not None:
        tracker.next(message=tracker_message)


def _prepare_cut_range(
    *,
    video_path: Path,
    timeline: str,
    title: str,
    ffprobe: str,
    segment_number: int,
    source: str,
    state: ProcessingState,
    tracker: Any | None,
) -> tuple[float, float, float, float] | None:
    try:
        start, end = parse_time_range(timeline)
    except ValueError as e:
        _record_cut_skip(
            video_path=video_path,
            source=source,
            state=state,
            tracker=tracker,
            message=t("task.cut.skip_bad_time", {"timeline": timeline, "detail": e}),
            tracker_message=t("task.cut.skip_bad_time_tracker", {"index": segment_number}),
        )
        return None

    plan_start, plan_end = start, end
    if end <= start:
        _record_cut_skip(
            video_path=video_path,
            source=source,
            state=state,
            tracker=tracker,
            message=t("task.cut.skip_invalid_range", {"start": start, "end": end, "title": title}),
            tracker_message=t("task.cut.skip_invalid_range_tracker", {"index": segment_number}),
        )
        return None

    try:
        from clio.utils import get_duration_sec as _get_duration_sec
        from clio.utils import resolve_binary as _resolve_binary

        media_dur = _get_duration_sec(video_path, _resolve_binary(ffprobe or "", "ffprobe"))
        if end > media_dur:
            print(t("task.cut.clamp_end", {"end": end, "duration": media_dur}))
            end = media_dur
    except _PROBE_FAILURES:
        pass
    if end <= start:
        _record_cut_skip(
            video_path=video_path,
            source=source,
            state=state,
            tracker=tracker,
            message=t("task.cut.skip_beyond_duration", {"start": start, "end": end, "title": title}),
            tracker_message=t("task.cut.skip_beyond_duration_tracker", {"index": segment_number}),
        )
        return None
    return plan_start, plan_end, start, end


def _apply_cut_offset(
    *,
    config: AppConfig,
    comp_dir: Path,
    plan_index: str,
    media_index: str,
    video_path: Path,
    compressed_path: Path,
    ffprobe: str,
    source: str,
    project_selection: MediaSelection | None,
    start: float,
    end: float,
) -> tuple[float, float]:
    if source != "original":
        return start, end

    data = _cut_analysis_data(
        config,
        media_index=media_index,
        plan_index=plan_index,
        project_selection=project_selection,
    )
    offset = legacy_segment_offset_sec(load_identity(data)) if data else 0.0
    if offset == 0.0:
        offset = _compute_segment_offset(compressed_path.stem, comp_dir, video_path, ffprobe)
    if offset:
        return start + offset, end + offset
    return start, end


def _write_cut_sidecar(
    *,
    config: AppConfig,
    out_root: Path,
    plan_index: str,
    media_index: str,
    seg_index: int,
    clip_stem: str,
    timeline: str,
    plan_start: float,
    plan_end: float,
    start: float,
    end: float,
    project_selection: MediaSelection | None,
) -> str:
    data = dict(
        _cut_analysis_data(
            config,
            media_index=media_index,
            plan_index=plan_index,
            project_selection=project_selection,
        )
    )
    data["_cut_info"] = {
        "seg_index": seg_index,
        "timeline": timeline,
        "plan_start_sec": round(plan_start, 2),
        "plan_end_sec": round(plan_end, 2),
        "start_sec": round(start, 2),
        "end_sec": round(end, 2),
    }
    dst = out_root / f"{clip_stem}.json"
    replace_file_safely(dst, lambda p, d=data: write_json_atomic(p, d))
    return dst.name


def _process_cut_segment(
    *,
    config: AppConfig,
    comp_dir: Path,
    out_root: Path,
    source: str,
    ffmpeg: str,
    ffprobe: str,
    reencode: bool,
    cancel_event: threading.Event | None,
    state: ProcessingState,
    tracker: Any | None,
    project_selection: MediaSelection | None,
    media_aliases: Mapping[str, set[str]],
    seg: dict,
    segment_number: int,
    total: int,
    completed: int,
    elapsed_total: float,
) -> dict | None:
    idx = seg.get("index", "")
    title = seg.get("title", "").strip()
    timeline = (seg.get("use_timeline") or "").strip()
    if not idx or not timeline:
        _record_cut_skip(
            video_path=None,
            source=source,
            state=state,
            tracker=tracker,
            message=t("task.cut.skip_no_index", {"index": segment_number}),
            tracker_message=t("task.cut.skip_no_index_tracker", {"index": segment_number}),
        )
        return None

    resolved_media = _resolve_cut_media(config, comp_dir, idx, source, project_selection, media_aliases)
    if resolved_media is None:
        src = "compressed" if source != "original" else "original"
        _record_cut_skip(
            video_path=None,
            source=source,
            state=state,
            tracker=tracker,
            message=t("task.cut.skip_video_missing", {"index": idx, "source": src, "title": seg.get("title", "")}),
            tracker_message=t("task.cut.skip_video_missing_tracker", {"index": segment_number}),
        )
        return None

    video_path = resolved_media.video_path
    prepared = _prepare_cut_range(
        video_path=video_path,
        timeline=timeline,
        title=title,
        ffprobe=ffprobe,
        segment_number=segment_number,
        source=source,
        state=state,
        tracker=tracker,
    )
    if prepared is None:
        return None
    plan_start, plan_end, start, end = prepared
    start, end = _apply_cut_offset(
        config=config,
        comp_dir=comp_dir,
        plan_index=idx,
        media_index=resolved_media.media_index,
        video_path=video_path,
        compressed_path=resolved_media.compressed_path,
        ffprobe=ffprobe,
        source=source,
        project_selection=project_selection,
        start=start,
        end=end,
    )

    clip_stem = _cut_clip_stem(idx, title, segment_number)
    clip_path = out_root / f"{clip_stem}.mp4"
    print(
        _eta_line(
            t("task.cut.eta_label"),
            segment_number,
            total,
            clip_stem,
            completed,
            elapsed_total,
        )
    )
    try:

        def _write_clip(dest: Path) -> None:
            cut_one(
                video_path,
                dest,
                start,
                end,
                ffmpeg,
                reencode=reencode,
                cancel_event=cancel_event,
                ffprobe=ffprobe,
                # Optional overrides let a deployment tune cut quality without
                # changing the analysis-compression budget in config.yaml.
                video_preset=str(getattr(config.compress, "cut_video_preset", "medium") or "medium"),
                video_crf=int(getattr(config.compress, "cut_video_crf", 18) or 18),
                audio_bitrate_kbps=int(getattr(config.compress, "cut_audio_bitrate_kbps", 192) or 192),
                fade_sec=float(getattr(config.compress, "cut_fade_sec", 0.02) or 0.02),
            )

        replace_file_safely(clip_path, _write_clip)
        state.mark(video_path, "cut", "done")
    except Exception:
        state.mark(video_path, "cut", "error")
        raise

    text_file = _write_cut_sidecar(
        config=config,
        out_root=out_root,
        plan_index=idx,
        media_index=resolved_media.media_index,
        seg_index=segment_number,
        clip_stem=clip_stem,
        timeline=timeline,
        plan_start=plan_start,
        plan_end=plan_end,
        start=start,
        end=end,
        project_selection=project_selection,
    )
    print(f"  -> texts: {text_file}")
    return {
        "seg_index": segment_number,
        "video_index": idx,
        "title": title,
        "timeline": timeline,
        "plan_start_sec": round(plan_start, 2),
        "plan_end_sec": round(plan_end, 2),
        "start_sec": round(start, 2),
        "end_sec": round(end, 2),
        "duration_sec": round(end - start, 2),
        "output_file": clip_path.name,
        "text_file": text_file,
    }


def run_cut_all(
    config: AppConfig,
    day_label: str = "day1",
    output_dir: Path | None = None,
    reencode: bool = True,
    source: str = "original",
    cancel_event: threading.Event | None = None,
    overwrite: bool = True,
    tracker: Any | None = None,
) -> list[dict]:
    """根据 plan 按时间区间裁剪视频片段。

    读取 plans/<day_label>_plan.json，对 sequence[] 中每个 segment
    用 ffmpeg 从对应压缩视频中裁剪 [use_timeline] 段。

    输出：剪好的 clip 文件 + 对应 texts JSON + manifest.md。
    overwrite=False 时若输出目录已有视频则抛 FileExistsError（不改写）。
    overwrite=True 时对每个目标文件先备份再写，成功后删备份。
    """
    plan_path = config.plans_dir / f"{plan_day_stem(day_label)}_plan.json"
    if not plan_path.is_file():
        raise FileNotFoundError(t("task.cut.plan_missing", {"path": plan_path}))

    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    seq = plan.get("sequence", [])
    if not seq:
        print(t("task.cut.plan_empty_sequence", {"name": plan_path.name}))
        return []
    if tracker is not None:
        tracker.update(phase="cut", current=0, total=len(seq), message=t("task.cut.preparing", {"count": len(seq)}))

    out_root = resolve_cut_output_dir(config, day_label, output_dir)
    existing = list_existing_cut_videos(out_root)
    if existing and not overwrite:
        raise FileExistsError(t("task.cut.output_exists", {"count": len(existing), "path": out_root}))
    out_root.mkdir(parents=True, exist_ok=True)
    ffmpeg = resolve_binary(config.paths.ffmpeg, "ffmpeg")
    ffprobe = resolve_binary(config.paths.ffprobe, "ffprobe")
    stale_backups: list[Path] = []
    if overwrite:
        expected_names, preserved_positions = _cut_artifact_plan(seq)
        stale_backups = _move_stale_cut_artifacts(out_root, expected_names, preserved_positions)
    cancelled = False
    result: list[dict] = []
    try:
        comp_dir = config.compressed_dir
        project_selection = _project_selection_stems(config)
        media_aliases = collect_media_index_aliases(config)
        source_label = str(comp_dir if source == "compressed" else (config.project_dir or ""))

        print(t("task.cut.header_plan", {"name": plan_path.name, "count": len(seq)}))
        print(t("task.cut.header_output", {"path": out_root}))
        print(t("task.cut.header_source", {"source": source, "label": source_label}))

        state = ProcessingState(config.paths.output_dir)
        clips: list[dict] = []
        completed = 0
        elapsed_total = 0.0

        with timed(t("task.cut.timed_label", {"day": day_label, "count": len(seq)})):
            for i, seg in enumerate(seq, start=1):
                if cancel_event and cancel_event.is_set():
                    print(t("task.cut.cancelled", {"index": i}))
                    cancelled = True
                    break
                t0 = time.monotonic()
                clip = _process_cut_segment(
                    config=config,
                    comp_dir=comp_dir,
                    out_root=out_root,
                    source=source,
                    ffmpeg=ffmpeg,
                    ffprobe=ffprobe,
                    reencode=reencode,
                    cancel_event=cancel_event,
                    state=state,
                    tracker=tracker,
                    project_selection=project_selection,
                    media_aliases=media_aliases,
                    seg=seg,
                    segment_number=i,
                    total=len(seq),
                    completed=completed,
                    elapsed_total=elapsed_total,
                )
                if clip is not None:
                    elapsed_total += time.monotonic() - t0
                    completed += 1
                    clips.append(clip)
                    if tracker is not None:
                        tracker.next(message=t("task.cut.segment_done", {"index": i, "total": len(seq)}))

        manifest_path = out_root / "manifest.md"
        lines = [
            t("cut.manifest_title", {"title": plan.get("day_title", day_label)}),
            "",
            t("plan.md_theme", {"theme": plan.get("theme", "")}),
            t("plan.md_estimated", {"seconds": plan.get("total_estimated_sec", "")}),
            t("cut.manifest_output", {"path": out_root}),
            "",
            t("cut.manifest_header"),
            "|---|------|------|---------|------|---------|-------|",
        ]
        for c in clips:
            lines.append(
                f"| {c['seg_index']} | {c['video_index']} | {c['title']} "
                f"| {c['timeline']} | {format_duration(c['duration_sec'])} "
                f"| {c['output_file']} | {c['text_file'] or '-'} |"
            )
        write_text_atomic(manifest_path, "\n".join(lines) + "\n")
        print(f"  -> manifest: {manifest_path.name}")
        print(t("task.cut.done", {"count": len(clips), "path": out_root}))
        result = clips
    except BaseException:
        # A failed/cancelled re-cut must leave the archived old clips intact.
        _restore_cut_backups(stale_backups)
        raise
    else:
        if cancelled:
            _restore_cut_backups(stale_backups)
        else:
            for backup in stale_backups:
                backup.unlink(missing_ok=True)
    return result
