"""UI-facing config field schema.

Single source of truth for which fields appear in the settings page, in
which group (basic / analysis_quality / advanced / hidden), and with which
control type. Generated from the section dataclasses so new fields default
to the "advanced" group and remain visible unless explicitly hidden.

Quality-of-analysis fields use the ``analysis_quality`` group: they are
shown without the "show advanced" toggle and are collected in the
"Analysis quality" card. The schema response also carries three preset
definitions (fast / balanced / detailed) with the exact config paths each
preset writes, so clients can offer one-click quality presets.
"""

from __future__ import annotations

from dataclasses import fields as dc_fields
from functools import lru_cache
from typing import Any

from clio.config.loader import _GLOBAL_SECTION_DC_MAP, _PROJECT_SECTION_DC_MAP
from clio.config.models import PreviewConfig, PreviewSubtitlesConfig
from clio.i18n import t

BASIC = "basic"
ANALYSIS_QUALITY = "analysis_quality"
ADVANCED = "advanced"
HIDDEN = "hidden"

# Analysis-quality presets exposed through /api/config/schema. Values are
# grouped by config layer so callers write to the right file. ``compress.fps``
# is global; all other quality fields live in project.yaml.
ANALYSIS_QUALITY_PRESETS: list[dict[str, Any]] = [
    {
        "id": "fast",
        "label_key": "settings.quality_preset.fast",
        "values": {
            "project": {
                "compress.max_width": 640,
                "compress.min_video_kbps": 800,
                "compress.max_video_kbps": 4000,
                "analyze.media_resolution": "low",
                "analyze.window_max_min": 10,
                "plan.use_transcripts": False,
            },
            "global": {"compress.fps": 5},
        },
    },
    {
        "id": "balanced",
        "label_key": "settings.quality_preset.balanced",
        "values": {
            "project": {
                "compress.max_width": 1280,
                "compress.min_video_kbps": 800,
                "compress.max_video_kbps": 8000,
                "analyze.media_resolution": "medium",
                "analyze.window_max_min": 15,
                "plan.use_transcripts": True,
            },
            "global": {"compress.fps": 15},
        },
    },
    {
        "id": "detailed",
        "label_key": "settings.quality_preset.detailed",
        "values": {
            "project": {
                "compress.max_width": 1920,
                "compress.min_video_kbps": 1200,
                "compress.max_video_kbps": 8000,
                "analyze.media_resolution": "high",
                "analyze.window_max_min": 5,
                "plan.use_transcripts": True,
            },
            "global": {"compress.fps": 30},
        },
    },
]

# Explicit UI overrides keyed by <section>.<field>.
# Anything not listed here gets type-based inference and the advanced group.
_FIELD_OVERRIDES: dict[str, dict[str, Any]] = {
    # project basic
    "paths.output_dir": {"group": BASIC, "ui": "folder"},
    "ai.context": {"group": BASIC, "ui": "textarea"},
    "compress.target_size_mb": {"group": BASIC},
    "compress.max_width": {"group": BASIC, "ui": "select_or_number", "choices": [640, 1280, 1920]},
    "compress.min_video_kbps": {"group": ANALYSIS_QUALITY},
    "compress.max_video_kbps": {"group": ANALYSIS_QUALITY},
    "plan.target_duration_sec": {"group": BASIC},
    "whisper.enabled": {"group": BASIC},
    "whisper.language": {"group": BASIC, "ui": "select", "choices": ["zh", "en", "auto"]},
    "export.canvas_ratio": {"group": BASIC, "ui": "select", "choices": ["16:9", "9:16", "1:1"]},
    # project advanced (empty override = advanced default)
    "analyze.skip_existing": {},
    "analyze.max_analyze_duration_min": {},
    "analyze.window_max_min": {"group": ANALYSIS_QUALITY},
    "analyze.window_overlap_sec": {"group": ANALYSIS_QUALITY},
    "analyze.media_resolution": {
        "group": ANALYSIS_QUALITY,
        "ui": "select",
        "choices": ["low", "medium", "high"],
    },
    "analyze.max_workers": {},
    "analyze.use_gpmf": {},
    "script.target_words": {},
    "script.template_file": {"ui": "file"},
    "plan.use_transcripts": {"group": ANALYSIS_QUALITY},
    "plan.max_clips_per_day": {},
    "plan.max_segments": {},
    "plan.max_timeline_rows_per_clip": {},
    "plan.max_key_moments_per_clip": {},
    "plan.max_candidate_clips": {},
    "plan.visual_transition_review": {},
    "plan.min_segment_sec": {},
    "whisper.model_size": {"ui": "select", "choices": ["small", "medium", "large-v3"]},
    "whisper.device": {"ui": "select", "choices": ["auto", "cpu", "cuda"]},
    "whisper.engine": {"group": BASIC, "ui": "select"},
    # global advanced
    "proxy.enabled": {},
    "proxy.url": {"visible_when": {"field": "proxy.enabled", "equals": True}},
    "server.api_token": {"ui": "password"},
    "server.task_retention_days": {},
    "server.task_max_terminal_tasks": {},
    "server.task_cleanup_interval_min": {},
    "server.access_log_mode": {"ui": "select", "choices": ["off", "errors", "api", "all"]},
    "server.access_log_slow_ms": {},
    "server.access_log_body_bytes": {},
    "server.log_retention_days": {},
    "naming.index_width": {},
    "ui.language": {"group": BASIC, "ui": "select", "choices": ["zh-CN", "en"]},
    "ui.desktop_notifications": {"group": BASIC},
    "paths.ffmpeg": {"ui": "exe"},
    "paths.ffprobe": {"ui": "exe"},
    "paths.logs_dir": {"ui": "folder"},
    "compress.fps": {"group": ANALYSIS_QUALITY},
    "compress.codec": {"ui": "select", "choices": ["libx264", "libx265"]},
    "compress.crf": {},
    "compress.remove_audio": {},
    "whisper.cache_dir": {"ui": "folder"},
    "whisper.hf_endpoint": {},
    "ai.debug_print_prompt": {},
    "ai.provider_ttl_min": {},
}


def _python_type_to_schema_type(annotation: Any) -> str:
    if annotation is bool:
        return "bool"
    if annotation is int:
        return "int"
    if annotation is float:
        return "float"
    type_name = getattr(annotation, "__name__", "") or str(annotation)
    if "Path" in type_name:
        return "path"
    origin = getattr(annotation, "__origin__", None)
    if origin is list or origin is dict:
        return "list"
    return "str"


@lru_cache(maxsize=1)
def build_config_schema() -> dict[str, list[dict[str, Any]]]:
    def layer(section_map: dict[str, type]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for key, dc in section_map.items():
            is_subtitles = dc is PreviewConfig
            field_list: list[dict[str, Any]] = []
            if is_subtitles:
                for sf in dc_fields(PreviewSubtitlesConfig):
                    path = f"{key}.subtitles.{sf.name}"
                    field_list.append(
                        {
                            "path": path,
                            "type": _python_type_to_schema_type(sf.type),
                            "group": HIDDEN,
                            "ui": "auto",
                        }
                    )
            else:
                for f in dc_fields(dc):
                    path = f"{key}.{f.name}"
                    override = _FIELD_OVERRIDES.get(path, {})
                    entry: dict[str, Any] = {
                        "path": path,
                        "type": _python_type_to_schema_type(f.type),
                        "group": override.get("group", ADVANCED),
                        "ui": override.get("ui", "auto"),
                    }
                    if override.get("choices") is not None:
                        entry["choices"] = override["choices"]
                    if override.get("visible_when"):
                        entry["visible_when"] = override["visible_when"]
                    field_list.append(entry)
            out.append(
                {
                    "key": key,
                    "label": t(f"settings.section.{key}", fallback=key),
                    "custom_ui": is_subtitles,
                    "fields": field_list,
                }
            )
        return out

    return {
        "project": layer(_PROJECT_SECTION_DC_MAP),
        "global": layer(_GLOBAL_SECTION_DC_MAP),
        "presets": ANALYSIS_QUALITY_PRESETS,
    }
