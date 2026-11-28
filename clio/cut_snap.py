"""Snap generated plan cut points to visual and speech boundaries."""

from __future__ import annotations

import bisect
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from clio.cut import _to_seconds, parse_time_range

SNAP_MAX_DISTANCE_SEC = 1.0
MIN_SNAP_DURATION_SEC = 0.5
# Used when the exact source frame rate is unknown: staying one frame before
# the cut is safer than risking a single frame of the following shot.
SNAP_FRAME_DURATION_SEC = 1.0 / 30.0
_SNAP_EPSILON = 1e-3
_OVERLAP_TOLERANCE_SEC = 0.05


@dataclass(frozen=True)
class SnapBoundaries:
    """Candidate local timestamps for one source clip."""

    shots: tuple[float, ...] = ()
    sentence_ends: tuple[float, ...] = ()
    speech: tuple[tuple[float, float], ...] = ()


@dataclass(frozen=True)
class SnappedRange:
    start: float
    end: float
    start_snapped: bool = False
    end_snapped: bool = False
    end_snapped_to_shot: bool = False


def _finite_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        seconds = float(_to_seconds(str(value))) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _nearest_boundary(
    value: float,
    candidates: Iterable[float],
    *,
    max_distance_sec: float,
    preferred: frozenset[float],
) -> float | None:
    best: tuple[float, int, float] | None = None
    for candidate in candidates:
        distance = abs(candidate - value)
        if distance > max_distance_sec:
            continue
        # Distance is primary; sentence ends only win an exact tie.
        key = (distance, 0 if candidate in preferred else 1, candidate)
        if best is None or key < best:
            best = key
    return None if best is None else best[2]


def _unique_non_negative(values: Iterable[float]) -> frozenset[float]:
    return frozenset(value for value in values if math.isfinite(value) and value >= 0)


def _shot_index(value: float, shots: tuple[float, ...]) -> int:
    """Return the shot interval containing ``value``; exact cuts count as the previous shot."""
    return bisect.bisect_right(shots, value) - 1


def _inside_speech(value: float, speech: Iterable[tuple[float, float]]) -> bool:
    """Speech endpoints themselves are safe cuts; only the interior is not."""
    return any(start + _SNAP_EPSILON < value < end - _SNAP_EPSILON for start, end in speech)


def _eligible_candidates(
    candidates: Iterable[float],
    *,
    reference: float,
    shots: tuple[float, ...],
    speech_ranges: tuple[tuple[float, float], ...],
    max_distance_sec: float,
) -> tuple[float, ...]:
    """Keep only nearby cuts that stay in the same shot and avoid speech."""
    if not shots:
        return ()
    reference_shot = _shot_index(reference, shots)
    return tuple(
        sorted(
            candidate
            for candidate in candidates
            if abs(candidate - reference) <= max_distance_sec
            and not _inside_speech(candidate, speech_ranges)
            and _shot_index(candidate, shots) == reference_shot
        )
    )


def snap_range(
    start: float,
    end: float,
    boundaries: SnapBoundaries,
    *,
    max_distance_sec: float = SNAP_MAX_DISTANCE_SEC,
    min_duration_sec: float = MIN_SNAP_DURATION_SEC,
    speech_plans: Iterable[tuple[float, float]] = (),
) -> SnappedRange:
    """Move range endpoints to nearby boundaries without changing selected shots."""
    shots = tuple(sorted(_unique_non_negative(boundaries.shots)))
    sentence_ends_set = _unique_non_negative(boundaries.sentence_ends)
    sentence_ends = tuple(sorted(sentence_ends_set))
    speech_ranges = tuple(
        (speech_start, speech_end)
        for speech_start, speech_end in (*boundaries.speech, *speech_plans)
        if math.isfinite(speech_start) and math.isfinite(speech_end) and 0 <= speech_start < speech_end
    )

    start_candidates = _eligible_candidates(
        (*shots, *sentence_ends),
        reference=start,
        shots=shots,
        speech_ranges=speech_ranges,
        max_distance_sec=max_distance_sec,
    )
    # Endpoints prefer a completed sentence. Shot boundaries are a fallback
    # only when no sentence end is close enough.
    end_candidates = _eligible_candidates(
        sentence_ends,
        reference=end,
        shots=shots,
        speech_ranges=speech_ranges,
        max_distance_sec=max_distance_sec,
    )
    if not end_candidates:
        end_candidates = _eligible_candidates(
            shots,
            reference=end,
            shots=shots,
            speech_ranges=speech_ranges,
            max_distance_sec=max_distance_sec,
        )

    snapped_start = _nearest_boundary(
        start,
        start_candidates,
        max_distance_sec=max_distance_sec,
        preferred=sentence_ends_set,
    )
    snapped_end = _nearest_boundary(
        end,
        end_candidates,
        max_distance_sec=max_distance_sec,
        preferred=sentence_ends_set,
    )
    result_start = start if snapped_start is None else snapped_start
    result_end = end if snapped_end is None else snapped_end
    if result_end - result_start < min_duration_sec:
        return SnappedRange(start=start, end=end)
    return SnappedRange(
        start=result_start,
        end=result_end,
        start_snapped=abs(result_start - start) > 1e-9,
        end_snapped=abs(result_end - end) > 1e-9,
        end_snapped_to_shot=snapped_end is not None and snapped_end in shots,
    )


def _format_time(seconds: float) -> str:
    total_ms = int(round(seconds * 1000))
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    whole_seconds, milliseconds = divmod(remainder, 1000)
    prefix = f"{hours:02d}:" if hours else ""
    suffix = f".{milliseconds:03d}".rstrip("0") if milliseconds else ""
    return f"{prefix}{minutes:02d}:{whole_seconds:02d}{suffix}"


def _normalize_index(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        return str(int(raw))
    except (TypeError, ValueError):
        return raw.casefold()


def _timeline_boundaries(clip: dict[str, Any]) -> frozenset[float]:
    boundaries: list[float] = []
    timeline = clip.get("timeline")
    if not isinstance(timeline, list):
        return frozenset()
    for item in timeline:
        if not isinstance(item, dict):
            continue
        for field in ("start", "end"):
            seconds = _finite_seconds(item.get(field))
            if seconds is not None:
                boundaries.append(seconds)
    return _unique_non_negative(boundaries)


def _transcript_offset(clip: dict[str, Any]) -> float:
    try:
        return float(clip.get("segment_offset_sec", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _sentence_ends(clip: dict[str, Any], transcript: dict[str, Any] | None) -> frozenset[float]:
    if not isinstance(transcript, dict):
        return frozenset()
    raw_segments = transcript.get("segments")
    if not isinstance(raw_segments, list):
        return frozenset()
    offset = _transcript_offset(clip)
    endings: list[float] = []
    for segment in raw_segments:
        if not isinstance(segment, dict) or not str(segment.get("text") or "").strip():
            continue
        end = _finite_seconds(segment.get("end"))
        if end is not None and end - offset >= 0:
            endings.append(end - offset)
    return _unique_non_negative(endings)


def _speech_ranges(clip: dict[str, Any], transcript: dict[str, Any] | None) -> tuple[tuple[float, float], ...]:
    """Transcript segments with speech; cut points inside them split words."""
    if not isinstance(transcript, dict):
        return ()
    raw_segments = transcript.get("segments")
    if not isinstance(raw_segments, list):
        return ()
    offset = _transcript_offset(clip)
    ranges: list[tuple[float, float]] = []
    for segment in raw_segments:
        if not isinstance(segment, dict) or not str(segment.get("text") or "").strip():
            continue
        start = _finite_seconds(segment.get("start"))
        end = _finite_seconds(segment.get("end"))
        if start is not None and end is not None and end - offset > start - offset >= 0:
            ranges.append((start - offset, end - offset))
    return tuple(sorted(ranges))


def build_boundaries(
    clips: Iterable[dict[str, Any]],
    transcripts_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, SnapBoundaries]:
    """Build local shot/sentence/speech boundaries keyed by plan source index."""
    transcripts = transcripts_map or {}
    result: dict[str, SnapBoundaries] = {}
    for clip in clips:
        if not isinstance(clip, dict):
            continue
        key = _normalize_index(clip.get("index"))
        if not key:
            continue
        match_stem = str(clip.get("match_stem") or clip.get("source_stem") or "").strip().casefold()
        transcript = transcripts.get(match_stem) if match_stem else None
        result[key] = SnapBoundaries(
            shots=tuple(sorted(_timeline_boundaries(clip))),
            sentence_ends=tuple(sorted(_sentence_ends(clip, transcript))),
            speech=_speech_ranges(clip, transcript),
        )
    return result


def _ranges_overlap(left: tuple[float, float], right: tuple[float, float]) -> bool:
    return max(left[0], right[0]) < min(left[1], right[1]) - _OVERLAP_TOLERANCE_SEC


def _refine_shot_boundary(video_path: str | Path, value: float, ffmpeg: str) -> float | None:
    """Re-detect a shot cut at full frame rate; degrade to no refinement."""
    from clio.scene import refine_boundary

    try:
        return refine_boundary(video_path, value, ffmpeg=ffmpeg)
    except (OSError, RuntimeError, ValueError):
        return None


def snap_plan_ranges(
    plan: dict[str, Any],
    clips: Iterable[dict[str, Any]],
    transcripts_map: dict[str, dict[str, Any]] | None = None,
    *,
    video_paths: Mapping[str, str | Path] | None = None,
    ffmpeg: str = "",
    frame_duration_sec: float = SNAP_FRAME_DURATION_SEC,
) -> int:
    """Snap ``use_timeline`` ranges in a generated plan and return changed segments."""
    sequence = plan.get("sequence")
    if not isinstance(sequence, list):
        return 0
    boundaries = build_boundaries(clips, transcripts_map)
    original_ranges: dict[str, dict[int, tuple[float, float]]] = {}
    for position, segment in enumerate(sequence):
        if not isinstance(segment, dict):
            continue
        key = _normalize_index(segment.get("index"))
        try:
            start, end = parse_time_range(str(segment.get("use_timeline") or ""))
        except ValueError:
            continue
        original_ranges.setdefault(key, {})[position] = (start, end)

    changed = 0
    for position, segment in enumerate(sequence):
        if not isinstance(segment, dict):
            continue
        key = _normalize_index(segment.get("index"))
        boundaries_for_clip = boundaries.get(key)
        timeline = str(segment.get("use_timeline") or "").strip()
        if boundaries_for_clip is None or not timeline:
            continue
        try:
            start, end = parse_time_range(timeline)
        except ValueError:
            continue
        snapped = snap_range(start, end, boundaries_for_clip)
        if snapped.end_snapped_to_shot and snapped.end_snapped and video_paths:
            video_path = video_paths.get(key)
            if video_path is not None:
                precise = _refine_shot_boundary(video_path, snapped.end, ffmpeg)
                if precise is not None and not _inside_speech(precise, boundaries_for_clip.speech):
                    refined_end = precise - max(0.0, frame_duration_sec)
                    if snapped.start + MIN_SNAP_DURATION_SEC <= refined_end <= snapped.end + SNAP_MAX_DISTANCE_SEC:
                        snapped = SnappedRange(
                            start=snapped.start,
                            end=refined_end,
                            start_snapped=snapped.start_snapped,
                            end_snapped=True,
                            end_snapped_to_shot=True,
                        )
        if not (snapped.start_snapped or snapped.end_snapped):
            continue
        current = (snapped.start, snapped.end)
        # A snap must never turn two cuts from the same source into an overlap.
        if any(
            _ranges_overlap(current, other)
            for other_position, other in original_ranges.get(key, {}).items()
            if other_position != position
        ):
            continue
        segment["use_timeline"] = f"{_format_time(snapped.start)}-{_format_time(snapped.end)}"
        original_ranges.setdefault(key, {})[position] = current
        changed += 1
    return changed
