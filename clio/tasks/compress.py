"""Compression task — compress source videos (one file per original)."""

from __future__ import annotations

import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from clio._constants import VIDEO_EXTS
from clio.compress import compress_video
from clio.config import AppConfig
from clio.i18n import t
from clio.identity import is_legacy_split_path
from clio.log import timed
from clio.processing_state import ProcessingState
from clio.progress import ProgressReporter
from clio.tasks._helpers import (
    ClipRecord,
    _eta_line,
    _matches_selected_stem,
    _media_capture_time,
    _next_index,
    _selection_from_files,
)
from clio.utils import format_index, get_duration_sec, parallel_map, resolve_binary
from clio.vmeta import VMETA_EXT, SegmentEntry, VideoIndex, VideoMeta

_PROBE_FAILURES = (OSError, subprocess.SubprocessError, TypeError, ValueError)


class CompressResult(list[ClipRecord]):
    """Successful compression records plus per-file failures (R-09)."""

    def __init__(self, records: list[ClipRecord] | None = None, *, failures: list[str] | None = None) -> None:
        super().__init__(records or [])
        self.failures: list[str] = list(failures or [])
        # Mirrors AnalyzeResult so strict pipeline runs still report incomplete
        # work even though one bad source no longer aborts the whole batch.
        self.failed = len(self.failures)
        self.failure_details = "; ".join(self.failures[:5])


def _safe_duration(path: Path, ffprobe: str) -> float:
    try:
        return get_duration_sec(path, ffprobe)
    except _PROBE_FAILURES:
        return 0.0


def _sort_items_by_capture_time(items: list[tuple[Path, Path]], ffprobe: str) -> list[tuple[Path, Path]]:
    """Order new compressions by capture time so indexes follow shooting order.

    Files without a usable timestamp sort last and keep their input order.
    """
    keyed: list[tuple[bool, datetime, int, tuple[Path, Path]]] = []
    for position, item in enumerate(items):
        captured = _media_capture_time(item[0], ffprobe)
        keyed.append((captured is None, captured or datetime.min, position, item))
    keyed.sort(key=lambda row: (row[0], row[1], row[2]))
    return [row[3] for row in keyed]


_BITRATE_FINGERPRINT_KEYS = ("min_video_kbps", "max_video_kbps")


def _compress_settings_fingerprint(config: AppConfig) -> dict:
    return {
        "max_width": config.compress.max_width,
        "fps": config.compress.fps,
        "target_size_mb": config.compress.target_size_mb,
        "min_video_kbps": config.compress.min_video_kbps,
        "max_video_kbps": config.compress.max_video_kbps,
        "remove_audio": config.compress.remove_audio,
        "codec": config.compress.codec,
        "crf": config.compress.crf if config.compress.target_size_mb <= 0 else None,
    }


def _meta_matches_settings(meta: VideoMeta, config: AppConfig) -> bool:
    """True when the stored compress settings still match the current config.

    Legacy vmeta files without audio settings are stale when audio is now kept
    by default. Legacy vmeta files without bitrate bounds are also stale in
    size-budget mode because their short clips may exceed the new cap; they are
    re-compressed once before being reused.
    """
    stored = meta.compress_settings or {}
    if stored.get("codec") != config.compress.codec:
        return False
    if config.compress.target_size_mb <= 0 and stored.get("crf") != config.compress.crf:
        return False
    if "remove_audio" not in stored and not config.compress.remove_audio:
        return False
    if config.compress.target_size_mb > 0 and any(key not in stored for key in _BITRATE_FINGERPRINT_KEYS):
        return False
    return all(stored.get(k, v) == v for k, v in _compress_settings_fingerprint(config).items())


def _meta_source_key(stem_part: str, meta: VideoMeta | None) -> str:
    """Distinct cache key for one compressed file's source identity.

    Prefer the resolved source path recorded in the .vmeta sidecar so videos
    that share a basename resolve to different entries; fall back to the
    bare basename only when no sidecar exists (legacy files).
    """
    if meta and meta.source_path:
        return f"src:{meta.source_path}"
    return f"stem:{stem_part}"


def _find_reusable(
    source: Path,
    existing_map: dict[str, list[tuple[int, Path, VideoMeta | None]]],
    config: AppConfig,
    ffprobe: str,
) -> tuple[int | None, Path | None, VideoMeta | None, str | None]:
    """Look up an existing compressed file for `source`.

    Iterates every candidate sharing the key so a stale file scanned first on
    disk can never hide a fresh sibling (iterdir order is not guaranteed).
    Returns (index, path, meta, reason) when a fresh, settings-matching output
    exists (reason is None), otherwise (None, None, None, reason) so the caller
    re-compresses, with the reason from the first rejected candidate.
    """
    resolved = str(source.resolve())
    first_reason: str | None = None
    for key in (f"src:{resolved}", f"stem:{source.stem}"):
        for use_idx, use_out, meta in existing_map.get(key, ()):
            reason: str | None = None
            if meta is not None:
                if meta.is_stale(source, use_out):
                    reason = t("task.compress.reject_source_changed", {"name": use_out.name})
                elif not _meta_matches_settings(meta, config):
                    reason = t("task.compress.reject_settings_changed", {"name": use_out.name})
            # No sidecar: legacy file, only trust it if ffprobe can still read it.
            if reason is None:
                try:
                    if get_duration_sec(use_out, ffprobe) <= 0:
                        reason = t("task.compress.reject_duration_unreadable", {"name": use_out.name})
                except _PROBE_FAILURES:
                    reason = t("task.compress.reject_duration_unreadable", {"name": use_out.name})
            if reason is None:
                return use_idx, use_out, meta, None
            if first_reason is None:
                first_reason = reason
    return None, None, None, first_reason


def _prune_stale_siblings(
    source: Path,
    committed: Path,
    existing_map: dict[str, list[tuple[int, Path, VideoMeta | None]]],
    config: AppConfig,
    force: bool = False,
) -> None:
    """Drop stale same-source compressed files once a fresh one is committed.

    Mirrors analyze.py: a stale candidate with the same cache key must not
    shadow the fresh output on re-run (setdefault used to keep whichever the OS
    iterated first, so stale-first order re-encoded every run and the
    compressed dir grew without bound).

    `force=True` (overwrite mode) additionally drops every other candidate that
    provably belongs to the same source, keeping exactly one compressed output
    per source. Candidates without a sidecar (legacy) or recording a different
    source are never removed, so a same-basename video stays untouched.
    """
    resolved = str(source.resolve())
    refreshed: dict[str, list[tuple[int, Path, VideoMeta | None]]] = {}
    for key in (f"src:{resolved}", f"stem:{source.stem}"):
        for idx, path, meta in existing_map.get(key, ()):
            if path.resolve() == committed.resolve():
                refreshed.setdefault(key, []).append((idx, path, meta))
                continue
            if force:
                same_source = (
                    meta is not None
                    and meta.source_path is not None
                    and Path(meta.source_path).resolve() == Path(resolved)
                )
                if same_source:
                    print(t("task.compress.prune_overwrite", {"name": path.name}))
                    path.unlink(missing_ok=True)
                    path.with_suffix(VMETA_EXT).unlink(missing_ok=True)
                    continue
            elif meta is not None and (meta.is_stale(source, path) or not _meta_matches_settings(meta, config)):
                print(t("task.compress.prune_replaced", {"name": path.name}))
                path.unlink(missing_ok=True)
                path.with_suffix(VMETA_EXT).unlink(missing_ok=True)
                continue
            refreshed.setdefault(key, []).append((idx, path, meta))
    existing_map.update(refreshed)


def _archived_indices_for_source(
    source: Path,
    use_idx: int,
    existing_map: dict[str, list[tuple[int, Path, VideoMeta | None]]],
) -> list[int]:
    """Old numeric slots of the same source that a new encode replaces."""
    resolved = str(source.resolve())
    archived: set[int] = set()
    for key in (f"src:{resolved}", f"stem:{source.stem}"):
        for idx, _path, meta in existing_map.get(key, ()):
            if idx == use_idx:
                continue
            if meta is not None and meta.source_path:
                try:
                    if Path(meta.source_path).resolve() != Path(resolved):
                        continue
                except OSError:
                    continue
            archived.add(idx)
    return sorted(archived)


def _find_existing_slot(
    source: Path,
    existing_map: dict[str, list[tuple[int, Path, VideoMeta | None]]],
) -> tuple[int, Path] | None:
    """Return the current (index, output) for `source`, if any.

    Used by overwrite mode so a re-compress lands on the SAME slot instead of
    allocating a new index each run (which grew the dir with duplicate files).
    Resolves the deterministic earliest index for a stable name.
    """
    resolved = str(source.resolve())
    for key in (f"src:{resolved}", f"stem:{source.stem}"):
        candidates = existing_map.get(key)
        if candidates:
            idx, out, _ = min(candidates, key=lambda c: c[0])
            return idx, out
    return None


def _write_vindex(records: list[ClipRecord], config: AppConfig, ffprobe: str) -> None:
    from collections import defaultdict

    compressed_dir = config.compressed_dir
    groups: dict[Path, list[ClipRecord]] = defaultdict(list)
    for rec in records:
        if rec.compressed_path is not None:
            groups[rec.source_path].append(rec)

    for original, recs in groups.items():
        seg_entries: list[SegmentEntry] = []
        source_dur = 0.0
        for rec in recs:
            if rec.meta is None or rec.compressed_path is None:
                continue
            source_dur = rec.meta.source_duration_sec
            # New compresses are never physical segments.
            seg_entries.append(
                SegmentEntry(
                    index=format_index(rec.index, config.naming.index_width),
                    filename=rec.compressed_path.name,
                    offset_sec=0.0,
                    duration_sec=rec.meta.target_duration_sec,
                    segment_number=1,
                    total_segments=1,
                )
            )

        if not seg_entries:
            continue

        vindex = VideoIndex.build(
            source=original,
            source_duration=source_dur,
            segments=sorted(seg_entries, key=lambda s: s.segment_number),
        )
        vindex.write(compressed_dir)


def _select_compress_videos(
    config: AppConfig,
    single_file: Path | None,
    files: list[str] | None,
) -> list[Path]:
    if single_file:
        videos = [single_file]
    else:
        from clio.tasks._video_loader import source_videos

        videos = source_videos(config)
        offline = [v for v in videos if not v.is_file()]
        if offline:
            print(t("task.compress.skip_offline", {"count": len(offline)}))
            for v in offline[:5]:
                print(f"  - {v}")
            if len(offline) > 5:
                print(t("task.compress.offline_more", {"count": len(offline) - 5}))
        videos = [v for v in videos if v.is_file()]
    if files is not None:
        selected = _selection_from_files(files)
        videos = [v for v in videos if _matches_selected_stem(v, selected)]
    return videos


def _vmeta_records_completion(meta: VideoMeta | None, path: Path) -> bool:
    """True when a .vmeta sidecar proves an encode finished for this output.

    Short clips can legitimately compress to a few KB. The size guard is for
    partially written files from interrupted runs, which never get a sidecar.
    """
    return meta is not None and bool(meta.verify) and meta.target_path == path.name


def _scan_existing_compressed(
    config: AppConfig,
    ffprobe: str,
    *,
    quiet: bool = False,
) -> tuple[dict[str, list[tuple[int, Path, VideoMeta | None]]], dict[str, list[Path]]]:
    # Only drop small files without a completion sidecar: those are fragments
    # from interrupted runs. A .vmeta written after a successful encode makes
    # even a tiny finished clip a valid existing artifact.
    min_valid_size = 50 * 1024
    existing_map: dict[str, list[tuple[int, Path, VideoMeta | None]]] = {}
    # Files ffprobe could not read during scan. A probe timeout/fork failure is
    # NOT proof of corruption: keep the artifact and only remove it after a
    # fresh replacement commits (GAP-P1-07).
    unverifiable: dict[str, list[Path]] = {}
    if not config.compressed_dir.is_dir():
        return existing_map, unverifiable
    candidates: list[Path] = []
    for f in sorted(config.compressed_dir.iterdir()):
        if not f.is_file() or f.suffix.lower() not in VIDEO_EXTS:
            continue
        if is_legacy_split_path(f):
            continue
        meta = VideoMeta.read(f)
        if f.stat().st_size < min_valid_size and not _vmeta_records_completion(meta, f):
            continue
        candidates.append(f)
    # One ffprobe spawn per output is the scan bottleneck; batch the probes so
    # preview/scan wall time stays bounded while probe failures keep the
    # per-file unverifiable semantics below.
    durations = parallel_map(lambda f: _safe_duration(f, ffprobe), candidates)
    for f, dur in zip(candidates, durations, strict=True):
        if dur <= 0:
            meta = VideoMeta.read(f)
            if meta and meta.source_path:
                unverifiable.setdefault(str(Path(meta.source_path).resolve()), []).append(f)
            if not quiet:
                print(t("task.compress.keep_unverifiable", {"name": f.name}))
            continue
        if "_" not in f.stem:
            continue
        prefix, stem_part = f.stem.split("_", 1)
        if not prefix.isdigit():
            continue
        meta = VideoMeta.read(f)
        key = _meta_source_key(stem_part, meta)
        if key:
            existing_map.setdefault(key, []).append((int(prefix), f, meta))
    return existing_map, unverifiable


def _compress_and_record(
    original: Path,
    source: Path,
    *,
    config: AppConfig,
    ffprobe: str,
    existing_map: dict[str, list[tuple[int, Path, VideoMeta | None]]],
    unverifiable: dict[str, list[Path]],
    tracker: ProgressReporter | None,
    state: ProcessingState,
    cancel_event: threading.Event | None,
    force_compress: bool,
    reject_reason: str | None,
    next_idx: int,
    completed: int,
    index: int,
    total: int,
    label_name: str,
    elapsed_total: float,
) -> tuple[ClipRecord, float]:
    overwrite_slot = _find_existing_slot(source, existing_map) if force_compress else None
    if overwrite_slot is not None:
        use_idx, use_out = overwrite_slot
    else:
        use_idx = next_idx + completed
        use_out = config.compressed_dir / f"{format_index(use_idx, config.naming.index_width)}_{source.stem}.mp4"
    if reject_reason:
        print(t("task.compress.recompress", {"name": source.stem, "reason": reject_reason}))
    if tracker:
        tracker.update(
            phase="compress",
            current=index,
            total=total,
            message=t("task.compress.progress", {"name": source.name}),
        )
        tracker.log(t("task.compress.start_log", {"label": label_name}))
    print(_eta_line(t("task.compress.eta_label"), index, total, label_name, completed, elapsed_total))
    t0 = time.monotonic()
    target_pre_existed = use_out.exists()
    try:
        if tracker:

            def _on_progress(_sec: float, total_dur: float, _i: int = index, _name: str = label_name):
                pct = int(_sec / total_dur * 100) if total_dur > 0 else 0
                tracker.update(
                    phase="compress",
                    current=_i,
                    total=total,
                    message=t("task.compress.progress_pct", {"name": _name, "pct": pct}),
                )

            compress_video(source, use_out, config, progress_callback=_on_progress, cancel_event=cancel_event)
        else:
            compress_video(source, use_out, config, cancel_event=cancel_event)
    except Exception:
        # Keep the last valid artifact when the encode fails: only the
        # atomic temp write is discarded, so a pre-existing target must
        # be left untouched (GAP-P1-07). A freshly-created partial
        # (non-atomic callers) is still cleaned up.
        if use_out.exists() and not target_pre_existed:
            use_out.unlink(missing_ok=True)
        raise
    elapsed = time.monotonic() - t0
    state.mark(original, "compress", "done")

    # Always write non-split identity for new compresses.
    src_dur = _safe_duration(original, ffprobe)
    tgt_dur = _safe_duration(use_out, ffprobe)
    meta = VideoMeta.build(
        source=original,
        target=use_out,
        source_duration=src_dur,
        target_duration=tgt_dur,
        compress_settings=_compress_settings_fingerprint(config),
        split_info=None,
    )
    # Record the superseded slots before pruning their compressed files so
    # analysis artifacts under those numbers can be filtered from planning.
    meta.archived_indices = _archived_indices_for_source(source, use_idx, existing_map)
    meta.write(use_out)

    _prune_stale_siblings(source, use_out, existing_map, config, force=force_compress)

    # Now that a fresh valid output is committed, drop previously
    # unverifiable same-source artifacts that were retained on scan
    # (GAP-P1-07: defer deletion until a replacement exists).
    resolved_src = str(source.resolve())
    for stale in unverifiable.pop(resolved_src, []):
        if stale.resolve() != use_out.resolve():
            print(t("task.compress.prune_committed", {"name": stale.name}))
            stale.unlink(missing_ok=True)
            stale.with_suffix(VMETA_EXT).unlink(missing_ok=True)

    record = ClipRecord(
        index=use_idx,
        stem=use_out.stem,
        source_path=original,
        compressed_path=use_out,
        meta=meta,
    )
    return record, elapsed


def run_compress_all(
    config: AppConfig,
    tracker: ProgressReporter | None = None,
    single_file: Path | None = None,
    cancel_event: threading.Event | None = None,
    files: list[str] | None = None,
    overwrite: bool = False,
    **kwargs: Any,
) -> CompressResult:
    resolve_binary(config.paths.ffmpeg, "ffmpeg")  # fail fast if missing
    ffprobe = resolve_binary(config.paths.ffprobe, "ffprobe")

    videos = _select_compress_videos(config, single_file, files)
    config.compressed_dir.mkdir(parents=True, exist_ok=True)
    force_compress = overwrite or not config.analyze.skip_existing

    # Phase 1: one compressed file per original, newest index follows shooting order.
    items: list[tuple[Path, Path]] = [(video, video) for video in videos]
    if len(items) > 1:
        items = _sort_items_by_capture_time(items, ffprobe)

    # Phase 2: build existing lookup (source path or stem -> (index, Path, VideoMeta))
    # Match by resolved source path recorded in the .vmeta sidecar so two videos
    # sharing a basename never collide on the same existing file.
    existing_map, unverifiable = _scan_existing_compressed(config, ffprobe)

    # Phase 3: assign indices and compress each
    next_idx = _next_index(config.compressed_dir, config.naming.index_width)
    records: list[ClipRecord] = []
    failures: list[str] = []
    state = ProcessingState(config.paths.output_dir)
    comp_label = t("task.compress.phase_title", {"count": len(items)})
    try:
        with timed(comp_label):
            completed = 0
            elapsed_total = 0.0
            for i, (original, source) in enumerate(items, start=1):
                label_name = source.name if source == original else f"{original.name} → {source.name}"
                try:
                    # Reuse existing compressed file if it is fresh and still matches.
                    # Force/rerun mode re-compresses but keeps the existing numeric slot.
                    if not force_compress:
                        use_idx, use_out, _use_meta, reject_reason = _find_reusable(
                            source, existing_map, config, ffprobe
                        )
                        if use_idx is not None and use_out is not None:
                            if tracker:
                                tracker.update(
                                    phase="compress",
                                    current=i,
                                    total=len(items),
                                    message=t("task.compress.progress", {"name": source.name}),
                                )
                                tracker.log(t("task.compress.skip_log", {"label": label_name, "name": use_out.name}))
                            state.mark(original, "compress", "skipped")
                            print(t("task.compress.skip_exists", {"label": label_name, "name": use_out.name}))
                            records.append(
                                ClipRecord(
                                    index=use_idx, stem=use_out.stem, source_path=original, compressed_path=use_out
                                )
                            )
                            continue
                    else:
                        reject_reason = t("task.compress.reject_overwrite")

                    # Leftover *_segNN files do NOT satisfy whole-file compress; continue to create
                    # a new non-segment compressed file so the project can migrate forward.
                    record, elapsed = _compress_and_record(
                        original,
                        source,
                        config=config,
                        ffprobe=ffprobe,
                        existing_map=existing_map,
                        unverifiable=unverifiable,
                        tracker=tracker,
                        state=state,
                        cancel_event=cancel_event,
                        force_compress=force_compress,
                        reject_reason=reject_reason,
                        next_idx=next_idx,
                        completed=completed,
                        index=i,
                        total=len(items),
                        label_name=label_name,
                        elapsed_total=elapsed_total,
                    )
                except (InterruptedError, KeyboardInterrupt):
                    # Cancellation is not a per-file failure: stop the batch but
                    # still commit indexes for files already completed.
                    raise
                except Exception as e:  # noqa: BLE001 - one bad source must not abort the batch (R-09)
                    detail = f"{source.name}: {e}"
                    failures.append(detail)
                    print(f"[compress] failed: {detail}")
                    if tracker:
                        tracker.log(f"[compress] failed: {detail}")
                    state.mark(original, "compress", "error")
                    continue
                records.append(record)
                elapsed_total += elapsed
                completed += 1
    finally:
        # 写 .vindex（每个原始文件一个，汇总所有分段）
        _write_vindex(records, config, ffprobe)
    return CompressResult(records, failures=failures)
