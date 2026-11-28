"""JianYing Pro (剪映专业版) draft export.

Generates draft_content.json and subtitles.srt from plan.json output.
Target format: JianYing 5.9 (plain JSON, unencrypted).
"""

from __future__ import annotations

import json
import logging
import math
import platform
import time
import uuid
from pathlib import Path

from clio.config.models import CANVAS_PRESETS
from clio.cut import parse_time_range
from clio.i18n import t
from clio.identity import legacy_segment_offset_sec, load_identity
from clio.plan_readiness import expand_index_keys
from clio.utils import get_duration_sec, probe_media_details, write_text_atomic

logger = logging.getLogger("clio.export.jianying")


# Verified against pyJianYingDraft 0.3.1: JianYing attaches a transition to the
# segment *before* the cut point through extra_material_refs.
_TRANSITION_SPECS: dict[str, dict] = {
    "dissolve": {
        "name": "叠化",
        "effect_id": "322577",
        "resource_id": "6724845717472416269",
        "duration_us": 500_000,
        "is_overlap": True,
    },
}


def _to_microseconds(seconds: float) -> int:
    return int(seconds * 1_000_000)


def _format_srt_timestamp(microseconds: int) -> str:
    total_ms = max(0, microseconds) // 1_000
    hours, remainder = divmod(total_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}"


def _build_srt(materials: dict, tracks: list[dict]) -> str:
    text_by_id: dict[str, str] = {}
    for material in materials.get("texts", []):
        try:
            content = json.loads(material.get("content", ""))
        except (json.JSONDecodeError, TypeError):
            continue
        raw_text = content.get("text") if isinstance(content, dict) else None
        caption = "\n".join(line.strip() for line in str(raw_text or "").splitlines() if line.strip())
        if caption:
            text_by_id[str(material.get("id", ""))] = caption

    text_track = next((track for track in tracks if track.get("type") == "text"), None)
    if text_track is None:
        return ""

    cues: list[str] = []
    for segment in text_track.get("segments", []):
        segment_caption = text_by_id.get(str(segment.get("material_id", "")))
        timerange = segment.get("target_timerange", {})
        start = int(timerange.get("start", 0))
        duration = int(timerange.get("duration", 0))
        if not segment_caption or duration <= 0:
            continue
        timing = f"{_format_srt_timestamp(start)} --> {_format_srt_timestamp(start + duration)}"
        cues.append(f"{len(cues) + 1}\n{timing}\n{segment_caption}")
    return "\n\n".join(cues) + ("\n" if cues else "")


def _resolve_video_by_prefix(
    index: str,
    videos: list[Path],
    ffprobe: str | None = None,
    index_width: int = 3,
) -> tuple[Path, int] | None:
    """Fallback: find video by {index}_ prefix (e.g. '001' → '001_GL010683.mp4').

    Works for compressed files but not originals.
    """
    if ffprobe is None:
        return None
    index_keys = expand_index_keys(index, index_width=index_width)
    for v in videos:
        if v.stem.split("_", 1)[0] in index_keys:
            try:
                duration = get_duration_sec(v, ffprobe)
            except (OSError, RuntimeError, ValueError):
                return None
            return v.resolve(), _to_microseconds(duration)
    return None


def _build_index_to_source(texts_dir: Path, *, index_width: int = 3) -> dict[str, str]:
    """Read text JSONs to build {index_str: source_stem} mapping.

    Text JSON contains 'index' (int or str) and 'source_file' (e.g. 'GL010695.mp4').
    Returns mapping like {'001': 'GL010695', '1': 'GL010695', ...}.

    For v2 artifacts, prefers media_identity.original_stem over source_file.
    """
    mapping: dict[str, str] = {}
    if not texts_dir.is_dir():
        logger.debug(t("export.debug_texts_dir_missing", {"path": texts_dir}))
        return mapping
    for p in sorted(texts_dir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            logger.debug(t("export.debug_read_failed", {"path": p, "error": e}))
            continue
        raw_idx = data.get("index")
        if raw_idx is None:
            logger.debug(t("export.debug_skip_no_index", {"name": p.name}))
            continue

        # Prefer media_identity.original_stem for v2, fall back to source_file for v1
        identity = load_identity(data)
        if identity is not None:
            stem = identity.original_stem
            logger.debug(t("export.debug_file_identity", {"name": p.name, "index": repr(raw_idx), "stem": repr(stem)}))
        else:
            source = data.get("source_file", "")
            logger.debug(
                t("export.debug_file_source", {"name": p.name, "index": repr(raw_idx), "source": repr(source)})
            )
            if not source:
                logger.debug(t("export.debug_skip_no_source"))
                continue
            stem = Path(source).stem

        for key in expand_index_keys(raw_idx, index_width=index_width):
            mapping[key] = stem
        logger.debug(
            t(
                "export.debug_mapping",
                {"keys": sorted(expand_index_keys(raw_idx, index_width=index_width)), "stem": stem},
            )
        )
    return mapping


def _build_index_to_offset(texts_dir: Path, *, index_width: int = 3) -> dict[str, float]:
    """Read segment offsets from analysis JSON media_identity blocks.

    Returns {index_str: offset_sec} for split clips, empty dict for non-split.
    """
    offsets: dict[str, float] = {}
    if not texts_dir.is_dir():
        return offsets
    for p in sorted(texts_dir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        identity = load_identity(data)
        if identity is None:
            continue
        off = legacy_segment_offset_sec(identity)
        if off:
            for key in expand_index_keys(identity.index, index_width=index_width):
                offsets[key] = off
    return offsets


def _resolve_video(
    source_stem: str,
    videos: list[Path],
    ffprobe: str | None = None,
) -> tuple[Path, int] | None:
    """Find original video by source_stem (e.g. 'GL010695').

    Returns (absolute_path, duration_us) or None if not found.
    """
    if ffprobe is None:
        print(t("export.skip_ffprobe_missing"))
        return None
    # Case-insensitive stem match
    target_lower = source_stem.lower()
    for v in videos:
        if v.stem.lower() == target_lower:
            try:
                duration = get_duration_sec(v, ffprobe)
            except (OSError, RuntimeError, ValueError):
                return None
            return v.resolve(), _to_microseconds(duration)
    return None


def _build_materials(
    plan_data: dict,
    source_videos: list[Path],
    ffprobe: str | None = None,
    index_to_source: dict[str, str] | None = None,
    index_width: int = 3,
) -> tuple[dict, dict[str, str], dict[int, str]]:
    """Build materials.videos and materials.texts.

    index_to_source maps plan index to source_stem (from texts/*.json source_file).
    Falls back to {index}_ prefix matching if mapping unavailable.

    Returns (materials_dict, index_to_material_id, seq_text_ids).
    """
    videos: list[dict] = []
    texts: list[dict] = []
    index_to_material_id: dict[str, str] = {}
    seen_indices: set[str] = set()
    seq_text_ids: dict[int, str] = {}

    index_to_source = index_to_source or {}

    for i, seg in enumerate(plan_data.get("sequence", [])):
        idx = seg.get("index", "")
        if not idx:
            continue

        # Video material (one per unique index)
        if idx not in seen_indices:
            seen_indices.add(idx)
            source_stem = index_to_source.get(idx)
            if source_stem:
                resolved = _resolve_video(source_stem, source_videos, ffprobe)
            else:
                # Fallback: try matching by {index}_ prefix (works for compressed files)
                resolved = _resolve_video_by_prefix(idx, source_videos, ffprobe, index_width=index_width)
            if resolved is None:
                print(t("export.skip_material_missing", {"index": idx}))
                continue
            vid_path, duration_us = resolved
            mat_id = str(uuid.uuid4())
            index_to_material_id[idx] = mat_id
            videos.append(
                {
                    "id": mat_id,
                    "type": "video",
                    "path": str(vid_path),
                    "duration": duration_us,
                }
            )

        # Text material: on-screen captions come from plan.subtitle only.
        # voiceover_hint is narration/preview and must not drive CapCut text tracks (P2-P51).
        caption = (seg.get("subtitle") or "").strip()
        if caption:
            text_id = str(uuid.uuid4())
            content = {
                "text": caption,
                "font_color": "#FFFFFF",
                "font_size": 18,
                "bold": False,
            }
            texts.append(
                {
                    "id": text_id,
                    "content": json.dumps(content, ensure_ascii=False),
                }
            )
            seq_text_ids[i] = text_id

    return (
        {
            "videos": videos,
            "texts": texts,
            "audios": [],
            "stickers": [],
            "video_effects": [],
            "material_animations": [],
            "transitions": [],
            "masks": [],
            "common_masks": [],
            "canvases": [],
            "speeds": [],
            "audio_fades": [],
            "placeholder_infos": [],
            "vocal_separations": [],
        },
        index_to_material_id,
        seq_text_ids,
    )


def _build_transition_material(spec: dict) -> dict:
    return {
        "category_id": "",
        "category_name": "",
        "duration": spec["duration_us"],
        "effect_id": spec["effect_id"],
        "id": str(uuid.uuid4()),
        "is_overlap": spec["is_overlap"],
        "name": spec["name"],
        "platform": "all",
        "resource_id": spec["resource_id"],
        "type": "transition",
    }


def _build_tracks(
    plan_data: dict,
    index_to_material_id: dict[str, str],
    seq_text_ids: dict[int, str] | None = None,
    index_to_offset: dict[str, float] | None = None,
    index_to_duration_us: dict[str, int] | None = None,
    transition_materials: list[dict] | None = None,
) -> list[dict]:
    """Build video and text tracks from plan sequence.

    index_to_duration_us clamps each timeline to the material's real length so
    a plan that overshoots the source never references missing footage.

    A segment's transition describes the cut into that segment, so the
    transition material is attached to the previous video segment. Segments
    shorter than the transition are skipped instead of producing an invalid
    overlap.
    """
    video_segments: list[dict] = []
    text_segments: list[dict] = []
    accumulated_us = 0
    skipped_count = 0
    index_to_offset = index_to_offset or {}
    index_to_duration_us = index_to_duration_us or {}
    previous_video: dict | None = None

    for i, seg in enumerate(plan_data.get("sequence", [])):
        idx = seg.get("index", "")
        if idx not in index_to_material_id:
            skipped_count += 1
            continue

        timeline_str = (seg.get("use_timeline") or "").strip()
        try:
            start_sec, end_sec = parse_time_range(timeline_str)
        except (ValueError, TypeError):
            skipped_count += 1
            print(t("export.skip_invalid_timeline", {"index": idx, "timeline": timeline_str}))
            continue

        duration_us = _to_microseconds(end_sec - start_sec)
        if duration_us <= 0:
            skipped_count += 1
            print(t("export.skip_zero_duration", {"index": idx, "timeline": timeline_str}))
            continue

        offset = index_to_offset.get(idx, 0.0)
        source_start_us = _to_microseconds(start_sec + offset)
        material_duration_us = index_to_duration_us.get(idx)
        if material_duration_us is not None:
            remaining_us = material_duration_us - source_start_us
            if remaining_us <= 0:
                skipped_count += 1
                print(t("export.skip_zero_duration", {"index": idx, "timeline": timeline_str}))
                continue
            duration_us = min(duration_us, remaining_us)

        material_id = index_to_material_id[idx]
        seg_uuid = str(uuid.uuid4())

        video_segment = {
            "id": seg_uuid,
            "material_id": material_id,
            "target_timerange": {
                "start": accumulated_us,
                "duration": duration_us,
            },
            "source_timerange": {
                "start": source_start_us,
                "duration": duration_us,
            },
        }
        transition_kind = str(seg.get("transition") or "").strip().lower()
        spec = _TRANSITION_SPECS.get(transition_kind)
        if spec is not None and transition_materials is not None and previous_video is not None:
            prev_duration = previous_video["target_timerange"]["duration"]
            if prev_duration > spec["duration_us"] and duration_us > spec["duration_us"]:
                material = _build_transition_material(spec)
                transition_materials.append(material)
                previous_video.setdefault("extra_material_refs", []).append(material["id"])
        video_segments.append(video_segment)
        previous_video = video_segment

        # Text segment for the on-screen caption
        text_mat_id = (seq_text_ids or {}).get(i)
        if text_mat_id:
            text_segments.append(
                {
                    "id": str(uuid.uuid4()),
                    "material_id": text_mat_id,
                    "target_timerange": {
                        "start": accumulated_us,
                        "duration": duration_us,
                    },
                }
            )

        accumulated_us += duration_us

    tracks = []
    if video_segments:
        tracks.append(
            {
                "id": str(uuid.uuid4()),
                "type": "video",
                "segments": video_segments,
            }
        )
    if text_segments:
        tracks.append(
            {
                "id": str(uuid.uuid4()),
                "type": "text",
                "segments": text_segments,
            }
        )

    if skipped_count:
        print(t("export.skipped_summary", {"count": skipped_count}))

    return tracks


def _draft_fps(materials: dict, ffprobe: str | None) -> int:
    """Derive the draft frame rate from every selected material.

    Using only the first clip loses higher-rate sources in a mixed set; an
    integer draft fps that can carry all of them is the safe timeline base.
    """
    videos = materials.get("videos")
    if not ffprobe or not isinstance(videos, list) or not videos:
        return 30
    rates: list[float] = []
    for material in videos:
        if not isinstance(material, dict):
            continue
        path = material.get("path")
        if not path:
            continue
        try:
            details = probe_media_details(Path(path), ffprobe)
        except (OSError, RuntimeError, ValueError):
            continue
        fps = details.get("fps")
        if isinstance(fps, bool) or not isinstance(fps, (int, float)) or not math.isfinite(float(fps)) or fps <= 0:
            continue
        rates.append(float(fps))
    if not rates:
        return 30
    return max(1, int(round(max(rates))))


def _draft_os() -> str:
    return {
        "Windows": "windows",
        "Darwin": "mac",
        "Linux": "linux",
    }.get(platform.system(), platform.system().lower() or "windows")


def _build_draft_meta(draft: dict, output_dir: Path) -> dict:
    """Minimal draft_meta_info.json for JianYing 5.9 draft discovery."""
    now_us = int(time.time() * 1_000_000)
    return {
        "draft_id": draft["id"],
        "draft_name": draft["name"],
        "draft_root_path": str(output_dir),
        "draft_fold_path": str(output_dir),
        "draft_cover": "",
        "draft_timeline_materials_size": 0,
        "tm_duration": draft["duration"],
        "tm_draft_create": now_us,
        "tm_draft_modified": now_us,
        "draft_materials": [],
        "draft_virtual_store": [],
        "draft_settings": {},
    }


def export_plan_to_jianying(
    plan_path: Path,
    output_dir: Path,
    media_dir: Path | None = None,
    day_label: str = "day1",
    ffprobe: str | None = None,
    texts_dir: Path | None = None,
    canvas_ratio: str = "16:9",
    index_width: int = 3,
    *,
    project_dir: Path | None = None,
    input_dir: Path | None = None,
) -> Path:
    """Generate JianYing draft from plan JSON.

    texts_dir is used to resolve plan index → source_file → original video.
    Falls back to {index}_ prefix matching if not provided.

    Preferred media source: project_dir/videos.json.
    Legacy: media_dir / input_dir scanned with find_videos when project_dir is unset.

    Returns path to the output draft directory.
    """
    if not plan_path.is_file():
        raise FileNotFoundError(t("export.plan_missing", {"path": plan_path}))

    plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
    sequence = plan_data.get("sequence", [])
    if not sequence:
        print(t("export.plan_empty_sequence", {"path": plan_path}))

    index_to_source = _build_index_to_source(texts_dir, index_width=index_width) if texts_dir else {}
    index_to_offset = _build_index_to_offset(texts_dir, index_width=index_width) if texts_dir else {}
    logger.debug("texts_dir=%s, index_to_source=%s", texts_dir, index_to_source)
    if texts_dir:
        logger.debug("texts_dir exists=%s, files=%s", texts_dir.is_dir(), list(texts_dir.glob("*.json")))

    legacy_media = input_dir if input_dir is not None else media_dir
    if project_dir:
        from clio.tasks._video_loader import load_selected_videos

        videos = list(load_selected_videos(project_dir))
        if not videos:
            print(t("export.project_videos_empty", {"path": project_dir / "videos.json"}))
    else:
        from clio.utils import find_videos

        videos = list(find_videos(legacy_media, recursive=True)) if legacy_media else []
        if not videos:
            print(t("export.no_source_videos"))
    materials, index_to_material_id, seq_text_ids = _build_materials(
        plan_data, videos, ffprobe, index_to_source, index_width=index_width
    )
    duration_by_material_id = {mat["id"]: mat["duration"] for mat in materials["videos"]}
    index_to_duration_us = {
        idx: duration_by_material_id[mat_id]
        for idx, mat_id in index_to_material_id.items()
        if mat_id in duration_by_material_id
    }
    transition_materials: list[dict] = []
    tracks = _build_tracks(
        plan_data,
        index_to_material_id,
        seq_text_ids,
        index_to_offset,
        index_to_duration_us,
        transition_materials=transition_materials,
    )
    materials["transitions"] = transition_materials

    if sequence and not materials["videos"]:
        raise RuntimeError(t("export.no_usable_materials", {"count": len(sequence)}))

    total_duration_us = 0
    for track in tracks:
        for seg in track.get("segments", []):
            seg_end = seg["target_timerange"]["start"] + seg["target_timerange"]["duration"]
            if seg_end > total_duration_us:
                total_duration_us = seg_end

    draft = {
        "id": str(uuid.uuid4()),
        "name": plan_data.get("day_title", day_label),
        "duration": total_duration_us,
        "fps": _draft_fps(materials, ffprobe),
        "canvas_config": CANVAS_PRESETS.get(canvas_ratio, CANVAS_PRESETS["16:9"]),
        "platform": {
            "app_source": "lv",
            "app_version": "5.9.0",
            "os": _draft_os(),
        },
        "materials": materials,
        "tracks": tracks,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    draft_path = output_dir / "draft_content.json"
    write_text_atomic(draft_path, json.dumps(draft, indent=2, ensure_ascii=False))
    write_text_atomic(
        output_dir / "draft_meta_info.json",
        json.dumps(_build_draft_meta(draft, output_dir), indent=2, ensure_ascii=False),
    )

    srt_path = output_dir / "subtitles.srt"
    srt_content = _build_srt(materials, tracks)
    if srt_content:
        write_text_atomic(srt_path, srt_content)
    elif srt_path.exists():
        srt_path.unlink()

    print(t("export.draft_generated", {"path": output_dir}))
    total_sec = total_duration_us / 1_000_000
    print(
        t(
            "export.draft_summary",
            {
                "segments": len(sequence),
                "videos": len(materials["videos"]),
                "seconds": f"{total_sec:.1f}",
            },
        )
    )

    return output_dir
