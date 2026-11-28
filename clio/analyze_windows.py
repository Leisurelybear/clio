"""Logical analyze windows: geometry, time shift, merge, and legacy slice helpers.

Physical video split is deprecated. Long clips are analyzed as sliding
windows inside analyze only; see
docs/superpowers/specs/2026-07-18-remove-physical-split-design.md.
"""

from __future__ import annotations

import contextlib
import copy
import json
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from difflib import SequenceMatcher
from itertools import pairwise
from math import ceil, isfinite
from pathlib import Path
from typing import Any

from clio.i18n import t
from clio.utils import get_duration_sec, write_json_atomic

MAX_ANALYZE_WINDOWS = 1000


@dataclass(frozen=True)
class AnalyzeWindow:
    index: int
    start_sec: float
    end_sec: float

    @property
    def duration_sec(self) -> float:
        return max(0.0, self.end_sec - self.start_sec)


def build_analyze_windows(
    duration_sec: float,
    window_max_min: int,
    overlap_sec: int,
) -> list[AnalyzeWindow]:
    if duration_sec <= 0:
        return [AnalyzeWindow(0, 0.0, 0.0)]
    window_max = max(1, int(window_max_min)) * 60
    overlap = max(0, int(overlap_sec))
    if overlap >= window_max:
        overlap = max(0, window_max - 1)
    if duration_sec <= window_max:
        return [AnalyzeWindow(0, 0.0, float(duration_sec))]
    # Fail closed on pathological overlaps that would have produced an
    # unreasonable number of sliding windows before the even-split rewrite.
    raw_step = max(1, window_max - overlap)
    raw_count = 1 + ceil((duration_sec - window_max) / raw_step)
    window_count = ceil(duration_sec / window_max)
    if max(raw_count, window_count) > MAX_ANALYZE_WINDOWS:
        raise ValueError(
            t(
                "analyze.too_many_windows",
                {"count": max(raw_count, window_count), "max": MAX_ANALYZE_WINDOWS},
            )
        )
    # Split the whole duration into equal windows. Keep the requested overlap
    # by shortening the effective overlap when even windows would not fit;
    # the last window then ends exactly at duration_sec instead of becoming a
    # tiny tail slice.
    max_overlap = max(0.0, (window_count * window_max - duration_sec) / (window_count - 1))
    effective_overlap = min(float(overlap), max_overlap)
    span = (duration_sec + (window_count - 1) * effective_overlap) / window_count
    step = span - effective_overlap
    return [AnalyzeWindow(i, float(i * step), float(min(duration_sec, i * step + span))) for i in range(window_count)]


_TIME_KEYS = ("start", "end", "time", "t", "timestamp", "cover_timestamp")


def _parse_ts(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    parts = value.strip().split(":")
    try:
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except ValueError:
        return None
    return None


def _format_ts(sec: float, original: Any) -> Any:
    if isinstance(original, bool):
        return sec
    if isinstance(original, int) and not isinstance(original, bool):
        return int(round(sec))
    if isinstance(original, float):
        return float(sec)
    if isinstance(original, str) and ":" in original:
        parts = original.strip().split(":")
        precision = len(parts[-1].partition(".")[2])
        scale = 10**precision
        shifted_units = int(round(sec * scale))
        hours, remainder = divmod(shifted_units, 3600 * scale)
        minutes, remainder = divmod(remainder, 60 * scale)
        seconds, fraction = divmod(remainder, scale)
        seconds_text = f"{seconds:02d}"
        if precision:
            seconds_text += f".{fraction:0{precision}d}"
        if len(parts) == 3 or hours:
            return f"{hours:02d}:{minutes:02d}:{seconds_text}"
        total_minutes = shifted_units // (60 * scale)
        return f"{total_minutes:02d}:{seconds_text}"
    return sec


def slice_transcript_context(transcript_context: str, start_sec: float, end_sec: float) -> str:
    """Clip transcript segments to a source-time window and rebase them to zero."""
    if not transcript_context or not isfinite(start_sec) or not isfinite(end_sec) or end_sec <= start_sec:
        return ""
    try:
        data = json.loads(transcript_context)
    except json.JSONDecodeError:
        return ""
    if not isinstance(data, dict) or not isinstance(data.get("segments"), list):
        return ""

    segments: list[dict[str, Any]] = []
    for raw in data["segments"]:
        if not isinstance(raw, dict):
            continue
        segment_start = _parse_ts(raw.get("start"))
        segment_end = _parse_ts(raw.get("end"))
        if segment_start is None or segment_end is None:
            continue
        clipped_start = max(start_sec, segment_start)
        clipped_end = min(end_sec, segment_end)
        if clipped_end <= clipped_start:
            continue
        segment = copy.deepcopy(raw)
        segment["start"] = _format_ts(clipped_start - start_sec, raw.get("start"))
        segment["end"] = _format_ts(clipped_end - start_sec, raw.get("end"))
        segments.append(segment)

    if not segments:
        return ""
    payload = copy.deepcopy(data)
    payload["segments"] = segments
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


WINDOW_TIME_TOLERANCE_SEC = 0.05


def analysis_window_time_issues(analysis: dict, window_duration_sec: float) -> list[str]:
    """Report timestamps that are not local to the analysis window.

    Models must return times relative to the window start: >= 0, <= the window
    duration, with ``start <= end``. Catching reversed or absolute times here
    prevents the window offset from being applied twice.
    """
    duration = float(window_duration_sec)
    if not isfinite(duration) or duration <= 0:
        return []
    issues: list[str] = []

    def check_time(path: str, value: Any) -> None:
        seconds = _parse_ts(value)
        if seconds is None or not isfinite(seconds):
            return
        if seconds < -WINDOW_TIME_TOLERANCE_SEC or seconds > duration + WINDOW_TIME_TOLERANCE_SEC:
            issues.append(f"{path}={seconds:.2f}s outside window [0, {duration:.2f}]")

    def visit(obj: Any, path: str) -> None:
        if isinstance(obj, dict):
            start = _parse_ts(obj.get("start"))
            end = _parse_ts(obj.get("end"))
            if start is not None and end is not None and start > end + WINDOW_TIME_TOLERANCE_SEC:
                issues.append(f"{path}: start {start:.2f}s > end {end:.2f}s")
            for key, value in obj.items():
                if key in ("start", "end") or key in _TIME_KEYS:
                    check_time(f"{path}.{key}", value)
                else:
                    visit(value, f"{path}.{key}" if path else key)
        elif isinstance(obj, list):
            for index, item in enumerate(obj):
                visit(item, f"{path}[{index}]")

    visit(analysis, "analysis")
    return list(dict.fromkeys(issues))


def shift_analysis_times(
    analysis: dict,
    offset_sec: float,
    *,
    window_duration_sec: float | None = None,
) -> dict:
    """Shift window-local timestamps into source time.

    When ``window_duration_sec`` is supplied, validate before shifting so bad
    model output fails fast instead of silently producing double offsets.
    """
    if window_duration_sec is not None:
        issues = analysis_window_time_issues(analysis, window_duration_sec)
        if issues:
            raise ValueError("; ".join(issues))
    data = copy.deepcopy(analysis)
    if not offset_sec:
        return data

    def shift_obj(obj: Any) -> None:
        if isinstance(obj, dict):
            for k, v in list(obj.items()):
                if k in _TIME_KEYS:
                    parsed = _parse_ts(v)
                    if parsed is not None:
                        obj[k] = _format_ts(parsed + offset_sec, v)
                else:
                    shift_obj(v)
        elif isinstance(obj, list):
            for item in obj:
                shift_obj(item)

    shift_obj(data)
    return data


def _timeline_list(analysis: dict) -> list:
    tl = analysis.get("timeline")
    return list(tl) if isinstance(tl, list) else []


@dataclass(frozen=True)
class TimelineGap:
    start_sec: float
    end_sec: float

    @property
    def duration_sec(self) -> float:
        return max(0.0, self.end_sec - self.start_sec)


@dataclass(frozen=True)
class TimelineCoverage:
    rows: int
    coverage_ratio: float
    max_gap_sec: float


SPARSE_RETRY_COVERAGE_RATIO = 0.80
SPARSE_RETRY_MAX_GAP_SEC = 90.0
SPARSE_RETRY_MIN_GAP_SEC = 30.0


def timeline_gaps(analysis: dict, start_sec: float, end_sec: float) -> list[TimelineGap]:
    """Return uncovered ranges inside a bounded timeline range."""
    if not isfinite(start_sec) or not isfinite(end_sec) or end_sec <= start_sec:
        return []

    intervals: list[tuple[float, float]] = []
    for item in _timeline_list(analysis):
        if not isinstance(item, dict):
            continue
        start = _parse_ts(item.get("start"))
        end = _parse_ts(item.get("end"))
        if start is None or end is None or not isfinite(start) or not isfinite(end):
            continue
        clipped_start = max(start_sec, start)
        clipped_end = min(end_sec, end)
        if clipped_end > clipped_start:
            intervals.append((clipped_start, clipped_end))

    merged: list[tuple[float, float]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1] + 0.05:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    gaps: list[TimelineGap] = []
    cursor = start_sec
    for start, end in merged:
        if start > cursor + 0.05:
            gaps.append(TimelineGap(cursor, start))
        cursor = max(cursor, end)
    if cursor < end_sec - 0.05:
        gaps.append(TimelineGap(cursor, end_sec))
    return gaps


def measure_timeline_coverage(analysis: dict, duration_sec: float) -> TimelineCoverage:
    """Measure valid timeline coverage without changing the analysis output."""
    rows = len(_timeline_list(analysis))
    if not isfinite(duration_sec) or duration_sec <= 0:
        return TimelineCoverage(rows=rows, coverage_ratio=0.0, max_gap_sec=0.0)

    gaps = timeline_gaps(analysis, 0.0, duration_sec)
    gap_sec = sum(gap.duration_sec for gap in gaps)
    return TimelineCoverage(
        rows=rows,
        coverage_ratio=max(0.0, min(1.0, 1.0 - gap_sec / duration_sec)),
        max_gap_sec=max((gap.duration_sec for gap in gaps), default=0.0),
    )


def select_sparse_retry_gap(analysis: dict, start_sec: float, end_sec: float) -> TimelineGap | None:
    """Choose one largest gap when a window is sparse enough to justify a retry."""
    duration_sec = end_sec - start_sec
    if not isfinite(duration_sec) or duration_sec <= 0:
        return None
    gaps = timeline_gaps(analysis, start_sec, end_sec)
    if not gaps:
        return None
    largest = max(gaps, key=lambda gap: gap.duration_sec)
    if largest.duration_sec < SPARSE_RETRY_MIN_GAP_SEC:
        return None
    coverage_ratio = 1.0 - sum(gap.duration_sec for gap in gaps) / duration_sec
    if coverage_ratio >= SPARSE_RETRY_COVERAGE_RATIO and largest.duration_sec < SPARSE_RETRY_MAX_GAP_SEC:
        return None
    return largest


def merge_timeline_completion(base: dict, completion: dict, gap: TimelineGap) -> dict:
    """Shift one gap completion into source time and merge it without overlap duplicates."""
    shifted = shift_analysis_times(completion, gap.start_sec)
    out = copy.deepcopy(base)

    def _within_gap(item: dict) -> bool:
        item_start = _item_start(item)
        return gap.start_sec - 0.05 <= item_start <= gap.end_sec + 0.05

    def _merge_items(key: str) -> None:
        existing = out.get(key)
        additions = shifted.get(key)
        items = list(existing) if isinstance(existing, list) else []
        if isinstance(additions, list):
            items.extend(copy.deepcopy(item) for item in additions if isinstance(item, dict) and _within_gap(item))
        items = [item for item in items if isinstance(item, dict)]
        items.sort(key=_item_start)
        deduped: list[dict] = []
        for item in items:
            duplicate_index = None
            for index in range(len(deduped) - 1, -1, -1):
                previous = deduped[index]
                delta = abs(_item_start(item) - _item_start(previous))
                if delta > 1.0:
                    break
                same_span = (
                    abs(_item_start(item) - _item_start(previous)) <= 0.5
                    and abs(_item_end(item) - _item_end(previous)) <= 0.5
                )
                if same_span or _similar_item_text(item, previous):
                    duplicate_index = index
                    break
            if duplicate_index is None:
                deduped.append(item)
            else:
                deduped[duplicate_index] = _merge_duplicate_item(deduped[duplicate_index], item)
        out[key] = _dedupe_overlapping_items(deduped, [])

    _merge_items("timeline")
    _merge_items("key_moments")

    summaries = [out.get("summary")]
    completion_summary = shifted.get("summary")
    if isinstance(completion_summary, str) and completion_summary.strip():
        summaries.append(completion_summary)
    out["summary"] = "\n".join(dict.fromkeys(summary for summary in summaries if isinstance(summary, str) and summary))

    highlights = out.get("highlights")
    merged_highlights = list(highlights) if isinstance(highlights, list) else []
    shifted_highlights = shifted.get("highlights")
    if isinstance(shifted_highlights, list):
        merged_highlights.extend(copy.deepcopy(item) for item in shifted_highlights if isinstance(item, (dict, str)))
    seen_highlights: set[Any] = set()
    unique_highlights: list[Any] = []
    for highlight in merged_highlights:
        key = highlight if isinstance(highlight, str) else str(highlight)
        if key in seen_highlights:
            continue
        seen_highlights.add(key)
        unique_highlights.append(highlight)
    out["highlights"] = unique_highlights

    if str(out.get("location") or "").strip() in ("", "未知"):
        location = shifted.get("location")
        if isinstance(location, str) and location.strip():
            out["location"] = location
    return out


def _item_start(item: dict) -> float:
    for k in ("start", "time", "t", "timestamp"):
        if k in item:
            p = _parse_ts(item[k])
            if p is not None:
                return p
    return 0.0


def _item_end(item: dict) -> float:
    parsed = _parse_ts(item.get("end"))
    return parsed if parsed is not None else _item_start(item)


def _item_text(item: dict) -> str:
    for k in ("text", "description", "title", "event"):
        if isinstance(item.get(k), str):
            return item[k]
    return ""


def _normalized_text(value: str) -> str:
    return re.sub(r"[\W_]+", "", value.casefold())


def _similar_item_text(left: dict, right: dict) -> bool:
    left_text = _normalized_text(_item_text(left))
    right_text = _normalized_text(_item_text(right))
    if not left_text or not right_text:
        return False
    shorter, longer = sorted((left_text, right_text), key=len)
    if len(shorter) >= 4 and shorter in longer:
        return True
    return SequenceMatcher(None, left_text, right_text).ratio() >= 0.72


def _item_score(item: dict) -> int:
    value = item.get("score")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(1, min(5, int(round(value))))


def _item_completeness(item: dict) -> int:
    fields = ("start", "end", "description", "title", "why", "score", "camera", "quality", "tags")
    return sum(1 for field in fields if item.get(field) not in (None, "", []))


def _merged_tags(left: dict, right: dict) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for source in (left, right):
        tags = source.get("tags")
        if not isinstance(tags, list):
            continue
        for tag in tags:
            if not isinstance(tag, str):
                continue
            key = tag.casefold()
            if tag and key not in seen:
                merged.append(tag)
                seen.add(key)
    return merged


def _merge_duplicate_item(left: dict, right: dict) -> dict:
    left_rank = (_item_completeness(left), _item_score(left), len(_item_text(left)))
    right_rank = (_item_completeness(right), _item_score(right), len(_item_text(right)))
    chosen, other = (right, left) if right_rank > left_rank else (left, right)
    merged = copy.deepcopy(chosen)
    tags = _merged_tags(chosen, other)
    if tags:
        merged["tags"] = tags
    return merged


def _single_window_result(window: tuple[AnalyzeWindow, dict], overlap_sec: int) -> dict:
    out = copy.deepcopy(window[1])
    w = window[0]
    out["analyze_windows"] = [
        {
            "i": w.index,
            "start_sec": w.start_sec,
            "end_sec": w.end_sec,
            "overlap_sec": overlap_sec,
            "status": "ok",
        }
    ]
    return out


def _collect_window_sections(
    windows: list[tuple[AnalyzeWindow, dict]],
) -> tuple[list[str], list[Any], list[str], list[dict], list[dict]]:
    summaries: list[str] = []
    highlights: list[Any] = []
    locations: list[str] = []
    timeline: list[dict] = []
    key_moments: list[dict] = []
    for _w, raw in windows:
        if isinstance(raw.get("summary"), str) and raw["summary"]:
            summaries.append(raw["summary"])
        if isinstance(raw.get("highlights"), list):
            highlights.extend(raw["highlights"])
        loc = raw.get("location")
        if isinstance(loc, str) and loc and loc != "未知":
            locations.append(loc)
        for item in _timeline_list(raw):
            if isinstance(item, dict):
                timeline.append(copy.deepcopy(item))
        raw_moments = raw.get("key_moments")
        if isinstance(raw_moments, list):
            key_moments.extend(copy.deepcopy(item) for item in raw_moments if isinstance(item, dict))
    return summaries, highlights, locations, timeline, key_moments


def _overlap_zones(windows: list[tuple[AnalyzeWindow, dict]]) -> list[tuple[float, float]]:
    zones: list[tuple[float, float]] = []
    for a, b in pairwise(w for w, _ in windows):
        lo = max(a.start_sec, b.start_sec)
        hi = min(a.end_sec, b.end_sec)
        if hi > lo:
            zones.append((lo, hi))
    return zones


def _time_overlap_ratio(left: dict, right: dict) -> float:
    """Fraction of the shorter row covered by the other row's time span."""
    left_start, left_end = _item_start(left), _item_end(left)
    right_start, right_end = _item_start(right), _item_end(right)
    shorter = min(left_end - left_start, right_end - right_start)
    if shorter <= 0:
        return 0.0
    overlap = min(left_end, right_end) - max(left_start, right_start)
    return max(0.0, overlap) / shorter


def _dedupe_overlapping_items(items: list[dict], zones: list[tuple[float, float]]) -> list[dict]:
    def _rows_overlap_zone(left: dict, right: dict) -> bool:
        lo = max(_item_start(left), _item_start(right))
        hi = min(_item_end(left), _item_end(right))
        return any(hi >= zone_lo and lo <= zone_hi for zone_lo, zone_hi in zones)

    deduped: list[dict] = []
    for item in items:
        t_item = _item_start(item)
        duplicate_index = None
        for index in range(len(deduped) - 1, -1, -1):
            previous = deduped[index]
            t_previous = _item_start(previous)
            if _item_end(previous) + 0.05 < t_item:
                break
            in_overlap_zone = _rows_overlap_zone(previous, item)
            same_shot = (
                in_overlap_zone
                and _time_overlap_ratio(previous, item) > 0.5
                and (
                    _similar_item_text(item, previous)
                    or (abs(t_item - t_previous) <= 0.5 and abs(_item_end(item) - _item_end(previous)) <= 2.0)
                )
            )
            same_nearby_shot = t_item - t_previous <= 5 and in_overlap_zone and _similar_item_text(item, previous)
            if same_shot or same_nearby_shot:
                duplicate_index = index
                break
        if duplicate_index is not None:
            deduped[duplicate_index] = _merge_duplicate_item(deduped[duplicate_index], item)
            continue
        deduped.append(item)
    return deduped


def _unique_highlights(highlights: list[Any]) -> list[Any]:
    seen: set[Any] = set()
    unique: list[Any] = []
    for highlight in highlights:
        key = highlight if not isinstance(highlight, dict) else str(highlight)
        if key in seen:
            continue
        seen.add(key)
        unique.append(highlight)
    return unique


def _window_metadata(windows: list[tuple[AnalyzeWindow, dict]], overlap_sec: int) -> list[dict]:
    return [
        {
            "i": w.index,
            "start_sec": w.start_sec,
            "end_sec": w.end_sec,
            "overlap_sec": overlap_sec,
            "status": "ok",
        }
        for w, _ in windows
    ]


def merge_window_analyses(
    windows: list[tuple[AnalyzeWindow, dict]],
    overlap_sec: int,
) -> dict:
    if not windows:
        return {"title": "", "summary": "", "timeline": []}
    if len(windows) == 1:
        return _single_window_result(windows[0], overlap_sec)

    base = copy.deepcopy(windows[0][1])
    summaries, highlights, locations, timeline, key_moments = _collect_window_sections(windows)
    timeline.sort(key=_item_start)
    zones = _overlap_zones(windows)

    # Only dedupe inside adjacent-window overlap bands (spec), not globally.
    base["timeline"] = _dedupe_overlapping_items(timeline, zones)
    key_moments.sort(key=_item_start)
    base["key_moments"] = _dedupe_overlapping_items(key_moments, zones)
    base["summary"] = "\n".join(summaries)
    base["highlights"] = _unique_highlights(highlights)
    if locations:
        uniq_loc = list(dict.fromkeys(locations))
        base["location"] = uniq_loc[0] if len(uniq_loc) == 1 else " / ".join(uniq_loc)
    base["analyze_windows"] = _window_metadata(windows, overlap_sec)
    transcript_payloads = [
        raw["transcript_context"] for _w, raw in windows if isinstance(raw.get("transcript_context"), dict)
    ]
    if transcript_payloads:
        segments: list[dict] = []
        seen: set[tuple[float, str]] = set()
        for payload in transcript_payloads:
            raw_segments = payload.get("segments")
            if not isinstance(raw_segments, list):
                continue
            for segment in raw_segments:
                if not isinstance(segment, dict):
                    continue
                start = _parse_ts(segment.get("start"))
                key = (round(start, 2) if start is not None else -1.0, str(segment.get("text") or ""))
                if key in seen:
                    continue
                seen.add(key)
                segments.append(segment)
        if segments:
            merged_payload = dict(transcript_payloads[0])
            merged_payload["segments"] = sorted(segments, key=_item_start)
            base["transcript_context"] = merged_payload
    return base


WINDOW_CACHE_VERSION = 3


def window_cache_dir(output_dir: Path, stem: str) -> Path:
    return output_dir / ".analyze_windows_cache" / stem


def _window_cache_path(cache_dir: Path, window: AnalyzeWindow) -> Path:
    return cache_dir / f"w{window.index:03d}_{int(window.start_sec)}-{int(window.end_sec)}.json"


def save_window_cache(
    cache_dir: Path,
    *,
    window: AnalyzeWindow,
    lineage: str,
    source_size: int,
    source_mtime_ns: int,
    analysis: dict,
) -> Path:
    """Persist one completed window so a failed run can resume without re-paying."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = _window_cache_path(cache_dir, window)
    write_json_atomic(
        path,
        {
            "version": WINDOW_CACHE_VERSION,
            "lineage": lineage,
            "window": {"index": window.index, "start_sec": window.start_sec, "end_sec": window.end_sec},
            "source_size": source_size,
            "source_mtime_ns": source_mtime_ns,
            "analysis": analysis,
        },
    )
    return path


def load_window_cache(
    cache_dir: Path,
    *,
    window: AnalyzeWindow,
    lineage: str,
    source_size: int,
    source_mtime_ns: int,
) -> dict | None:
    path = _window_cache_path(cache_dir, window)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("version") != WINDOW_CACHE_VERSION:
        return None
    if data.get("lineage") != lineage:
        return None
    if data.get("source_size") != source_size or data.get("source_mtime_ns") != source_mtime_ns:
        return None
    cached_window = data.get("window")
    if not isinstance(cached_window, dict):
        return None
    if (
        cached_window.get("index") != window.index
        or cached_window.get("start_sec") != window.start_sec
        or cached_window.get("end_sec") != window.end_sec
    ):
        return None
    analysis = data.get("analysis")
    return analysis if isinstance(analysis, dict) else None


def cleanup_window_cache_dir(cache_dir: Path) -> None:
    """Drop cached windows after the whole clip is committed to texts/."""
    shutil.rmtree(cache_dir, ignore_errors=True)


def slice_window_video(
    *,
    source: Path,
    window: AnalyzeWindow,
    dest_dir: Path,
    ffmpeg: str,
    max_bytes: int,
    ffprobe: str | None = None,
    run_ffmpeg: Callable[..., Any] | None = None,
    cancel_event: Any | None = None,
) -> Path:
    """Cut a temp slice from an already-compressed file for one analyze window.

    Prefer stream-copy; on failure or empty output, re-encode lightly so
    keyframe-misaligned cuts still produce a valid Gemini upload. ``max_bytes``
    is supplied by the caller from the provider upload limit so the slice cap
    follows configuration instead of a module-level constant.
    """
    from clio.utils import run_ffmpeg as _default_run_ffmpeg

    runner = run_ffmpeg or _default_run_ffmpeg
    dest_dir.mkdir(parents=True, exist_ok=True)
    start = max(0.0, float(window.start_sec))
    dur = max(0.01, float(window.duration_sec))
    out = dest_dir / f"{source.stem}_w{window.index:02d}_{int(start)}-{int(start + dur)}.mp4"

    def _run(args: list[str]) -> None:
        # run_ffmpeg accepts cancel_event; custom test doubles may not.
        try:
            runner(args, ffmpeg, cancel_event=cancel_event)
        except TypeError:
            runner(args, ffmpeg)

    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")

    def _has_output() -> bool:
        return out.is_file() and out.stat().st_size > 0

    def _valid_output(*, check_duration: bool) -> bool:
        if not _has_output() or out.stat().st_size > max_bytes:
            return False
        if not check_duration or ffprobe is None:
            return True
        try:
            actual_duration = get_duration_sec(out, ffprobe)
        except (OSError, RuntimeError, ValueError):
            return False
        return abs(actual_duration - dur) <= 0.5

    copy_args = [
        "-ss",
        str(start),
        "-i",
        str(source),
        "-t",
        str(dur),
        "-c",
        "copy",
        "-y",
        str(out),
    ]
    try:
        _run(copy_args)
        if _valid_output(check_duration=True):
            return out
        # empty or oversized copy → fall through to re-encode / shrink
        out.unlink(missing_ok=True)
    except InterruptedError:
        # User cancel must not fall through to re-encode (C1).
        out.unlink(missing_ok=True)
        raise
    except (OSError, RuntimeError, ValueError):
        out.unlink(missing_ok=True)

    reencode_args = [
        "-ss",
        str(start),
        "-i",
        str(source),
        "-t",
        str(dur),
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "28",
        "-c:a",
        "aac",
        "-ac",
        "1",
        "-b:a",
        "64k",
        "-y",
        str(out),
    ]
    _run(reencode_args)
    if not _has_output():
        raise RuntimeError(t("analyze.window_slice_empty", {"name": out.name}))
    if out.stat().st_size > max_bytes:
        out.unlink(missing_ok=True)
        shrink_args = [
            "-ss",
            str(start),
            "-i",
            str(source),
            "-t",
            str(dur),
            "-vf",
            "scale=min(480\\,iw):-2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "32",
            "-c:a",
            "aac",
            "-ac",
            "1",
            "-b:a",
            "64k",
            "-y",
            str(out),
        ]
        _run(shrink_args)
        if not _has_output():
            raise RuntimeError(t("analyze.window_slice_empty", {"name": out.name}))
        if out.stat().st_size > max_bytes:
            raise RuntimeError(
                t(
                    "analyze.window_slice_too_large",
                    {"size": f"{out.stat().st_size / 1024 / 1024:.0f}"},
                )
            )
    if not _valid_output(check_duration=True):
        out.unlink(missing_ok=True)
        raise RuntimeError(t("analyze.window_slice_duration", {"name": out.name}))
    return out


def cleanup_analyze_windows_dir(dest_dir: Path) -> None:
    if not dest_dir.is_dir():
        return
    for p in dest_dir.glob("*_w*.mp4"):
        with contextlib.suppress(OSError):
            p.unlink(missing_ok=True)
