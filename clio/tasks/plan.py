"""Planning task - generate daily vlog editing plan."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from clio.ai.token_usage import FileTokenUsageStore
from clio.analyze import plan_daily_vlog, plan_validation_issues
from clio.artifact_guard import (
    ArtifactOverwriteConfirmationRequired,
    artifact_requires_overwrite_confirmation,
    backup_artifacts,
    clear_user_edited,
    read_reusable_artifact,
)
from clio.config import AppConfig
from clio.cut_snap import _normalize_index, snap_plan_ranges
from clio.gpmf import load_telemetry_summary
from clio.i18n import t
from clio.identity import SEGMENT_SUFFIX_RE, MediaIdentity, legacy_segment_offset_sec, load_identity
from clio.log import timed
from clio.plan_context import PlanContext
from clio.plan_input import build_plan_clips
from clio.plan_readiness import collect_media_index_aliases, expand_index_keys
from clio.processing_state import ProcessingState
from clio.progress import ProgressReporter
from clio.prompt_overrides import resolve_prompt_template
from clio.prompts import (
    PLAN_OUTLINE_CONTEXT,
    PLAN_OUTLINE_PROMPT,
    PLAN_PROMPT,
    PLAN_REVIEW_PROMPT,
    PLAN_SHORTLIST_PROMPT,
    TRANSCRIPT_CONTEXT,
    TRANSITION_REVIEW_PROMPT,
    VISUAL_TRANSITION_REVIEW_VERSION,
)
from clio.schema import add_schema_version
from clio.tasks._helpers import (
    _filename_capture_time,
    _localize_capture_time_text,
    _matches_selected_artifact,
    _probe_creation_time_text,
    _probe_creation_time_texts,
    _project_selection_stems,
    _selection_from_files,
    _task_lineage_settings,
)
from clio.tasks.consistency import load_entity_consistency
from clio.tasks.cut import _resolve_cut_media
from clio.transition_review import review_plan_transitions
from clio.utils import format_index, plan_day_stem, resolve_binary, write_json_atomic, write_text_atomic
from clio.vmeta import VideoMeta, read_archived_indices

_CAPTURE_TIME_KEYS = ("capture_time", "recorded_at", "creation_time", "date_time")


class PlanOverwriteConfirmationRequired(RuntimeError):
    """Raised when a selection-scoped plan would replace an existing day plan."""


def plan_overwrite_confirmation_required(config: AppConfig, day_label: str, files: list[str] | None) -> bool:
    """Return whether files= would replace an existing day plan."""
    if files is None:
        return False
    safe_day = plan_day_stem(day_label)
    return (config.plans_dir / f"{safe_day}_plan.json").exists() or (config.plans_dir / f"{safe_day}_plan.md").exists()


def plan_artifact_overwrite_required(
    config: AppConfig,
    day_label: str,
    files: list[str] | None = None,
    *,
    overwrite: bool = False,
    context_override: str | None = None,
    task_prompts: dict[str, str] | None = None,
) -> bool:
    """Return whether a run would replace a user-edited plan."""
    safe_day = plan_day_stem(day_label)
    out_json = config.plans_dir / f"{safe_day}_plan.json"
    out_md = config.plans_dir / f"{safe_day}_plan.md"
    if not artifact_requires_overwrite_confirmation(out_json):
        return False
    filter_by_day = _resolve_filter_by_day(config, files, None)
    if files is not None:
        clips, _, _ = _collect_plan_clips(
            config,
            day_label,
            files,
            filter_by_day=filter_by_day,
            cancel_event=None,
            report=False,
        )
        return bool(clips)
    if overwrite or not config.analyze.skip_existing or not out_json.is_file() or not out_md.is_file():
        return True
    existing, error = _read_json_object(out_json)
    if error is not None or existing is None:
        return True
    clips, _, _ = _collect_plan_clips(
        config,
        day_label,
        None,
        filter_by_day=filter_by_day,
        cancel_event=None,
        report=False,
    )
    if not clips:
        return False
    current = _plan_lineage_fingerprint(
        config,
        clips,
        day_label=day_label,
        task_prompts=task_prompts,
        context_override=context_override,
    )
    stored = existing.get("_lineage")
    return stored is not None and stored != current


def _positive_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _clip_duration_sec(config: AppConfig, data: dict[str, Any], identity: Any) -> float | None:
    """Resolve a usable source/segment duration without requiring ffprobe."""
    segment_duration = _positive_number(getattr(identity, "segment_duration_sec", None))
    if segment_duration is not None:
        return round(segment_duration, 3)

    for key in ("duration_sec", "source_duration_sec", "target_duration_sec"):
        duration = _positive_number(data.get(key))
        if duration is not None:
            return round(duration, 3)

    compressed_name = Path(str(data.get("compressed_file") or "")).name
    if not compressed_name:
        return None
    try:
        metadata = VideoMeta.read(config.compressed_dir / compressed_name)
    except (KeyError, OSError, TypeError, ValueError):
        return None
    if metadata is None:
        return None
    duration = _positive_number(metadata.source_duration_sec) or _positive_number(metadata.target_duration_sec)
    return round(duration, 3) if duration is not None else None


def _capture_time(
    data: dict[str, Any],
    source_stem: str,
    source_path: str = "",
    ffprobe: str = "",
    gpmf_capture_time: str | None = None,
    *,
    probed_capture_time: str | None = None,
) -> str:
    raw_metadata = data.get("metadata")
    metadata: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
    for key in _CAPTURE_TIME_KEYS:
        for values in (data, metadata):
            value = values.get(key)
            if isinstance(value, str) and value.strip():
                return _localize_capture_time_text(value)

    if gpmf_capture_time and gpmf_capture_time.strip():
        return _localize_capture_time_text(gpmf_capture_time)

    if source_path and ffprobe and Path(source_path).is_file():
        probed = (
            probed_capture_time
            if probed_capture_time is not None
            else _probe_creation_time_text(Path(source_path), ffprobe)
        )
        if probed:
            return _localize_capture_time_text(probed)

    captured = _filename_capture_time(source_stem)
    if captured is not None:
        return captured.isoformat(sep=" ", timespec="seconds")
    return ""


def _read_voiceover(config: AppConfig, analysis_path: Path) -> str:
    path = config.scripts_dir / f"{analysis_path.stem}_voiceover.json"
    if not path.is_file():
        # A title change can leave the voiceover under the previous analysis
        # stem. Prefer the numeric-index match so the edited text still links
        # to the plan (R-08).
        prefix = analysis_path.stem.split("_", 1)[0]
        if prefix.isdigit():
            legacy = sorted(config.scripts_dir.glob(f"{prefix}_*_voiceover.json"))
            if legacy:
                path = legacy[0]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return ""
    value = data.get("voiceover") if isinstance(data, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _read_json_object(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeError):
        return None, t("task.plan.json_unreadable")
    if not isinstance(data, dict):
        return None, t("task.plan.json_not_object")
    return data, None


def _report_skipped_inputs(skipped: list[tuple[str, str]]) -> None:
    if not skipped:
        return
    preview = ", ".join(f"{name} ({reason})" for name, reason in skipped[:5])
    suffix = t("task.plan.skipped_more", {"count": len(skipped)}) if len(skipped) > 5 else ""
    print(t("task.plan.skipped_files", {"count": len(skipped), "preview": preview, "suffix": suffix}))


def _unusable_inputs_error(skipped: list[tuple[str, str]]) -> RuntimeError:
    names = ", ".join(name for name, _ in skipped[:5])
    suffix = t("task.plan.unusable_more") if len(skipped) > 5 else ""
    return RuntimeError(t("task.plan.unusable_inputs", {"names": names, "suffix": suffix}))


def _analysis_day_label(data: dict[str, Any]) -> str:
    raw = data.get("day_label") or data.get("day") or data.get("dayLabel") or "day1"
    label = str(raw).strip()
    return label or "day1"


def _resolve_filter_by_day(
    config: AppConfig,
    files: list[str] | None,
    requested: bool | None,
) -> bool:
    """Resolve the effective day filter without surprising explicit callers.

    Project-wide planning passes ``True`` explicitly. A user-selected file set
    bypasses automatic day filtering because selection is the scope. Otherwise
    a multi-day project must not mix other days into the requested daily plan.
    """
    if requested is not None:
        return requested
    if files is not None:
        return False
    return len(_discover_day_labels(config)) > 1


def _source_inputs_from_clips(clips: list[dict]) -> list[dict[str, Any]]:
    """Build authoritative input-pool provenance for a generated plan."""
    rows: list[dict[str, Any]] = []
    for clip in clips:
        try:
            segment_offset_sec = float(clip.get("segment_offset_sec", 0.0) or 0.0)
        except (TypeError, ValueError):
            segment_offset_sec = 0.0
        rows.append(
            {
                "index": str(clip.get("index") or ""),
                "source_stem": str(clip.get("source_stem") or ""),
                "match_stem": str(clip.get("match_stem") or ""),
                "segment_offset_sec": segment_offset_sec,
            }
        )
    return rows


def _plan_lineage_fingerprint(
    config: AppConfig,
    clips: list[dict],
    day_label: str = "day1",
    task_prompts: dict[str, str] | None = None,
    context_override: str | None = None,
    consistency_report: dict[str, Any] | None = None,
) -> str:
    """Fingerprint everything that can change a cached plan result.

    Changing any planning-stage prompt, the task provider/model, the clip
    inputs, or the transcripts toggle invalidates the skip_existing cache so
    users never silently keep a plan generated under an older lineage.
    """
    from clio.analyze import _prompt_context_parts

    if consistency_report is None:
        consistency_report = load_entity_consistency(
            config,
            day_label,
            clips,
            task_prompts,
            context_override,
        )
    prompts: dict[str, str] = {}
    for prompt_name, builtin_template in (
        ("vlog_plan", PLAN_PROMPT),
        ("vlog_plan_shortlist", PLAN_SHORTLIST_PROMPT),
        ("plan_outline", PLAN_OUTLINE_PROMPT),
        ("plan_review", PLAN_REVIEW_PROMPT),
        ("transition_review", TRANSITION_REVIEW_PROMPT),
    ):
        try:
            prompts[prompt_name] = resolve_prompt_template(
                prompt_name, builtin_template, config, task_prompts=task_prompts
            )
        except (OSError, UnicodeError):
            prompts[prompt_name] = builtin_template
    prompts["plan_outline_context"] = PLAN_OUTLINE_CONTEXT
    transcripts_enabled = bool(getattr(config.plan, "use_transcripts", False)) and bool(
        getattr(config.whisper, "enabled", False)
    )
    selection = _project_selection_stems(config)
    transcript_lineage: list[dict[str, Any]] = []
    transcript_prompt = ""
    transcripts_dir = getattr(config, "transcripts_dir", None)
    if transcripts_enabled and isinstance(transcripts_dir, Path) and transcripts_dir.is_dir():
        transcript_prompt = resolve_prompt_template(
            "transcript_context", TRANSCRIPT_CONTEXT, config, task_prompts=task_prompts
        )
        for transcript in sorted(transcripts_dir.glob("*_transcript.json")):
            if selection is not None and not _matches_selected_artifact(transcript, selection):
                continue
            try:
                digest = hashlib.sha256(transcript.read_bytes()).hexdigest()
                transcript_lineage.append({"name": transcript.name, "sha256": digest})
            except OSError:
                continue

    payload = json.dumps(
        {
            "task": _task_lineage_settings(config, "vlog_plan"),
            "day_label": day_label,
            "prompts": prompts,
            "use_transcripts": transcripts_enabled,
            "max_clips_per_day": getattr(config.plan, "max_clips_per_day", 12),
            "max_segments": getattr(config.plan, "max_segments", 40),
            "target_duration_sec": getattr(config.plan, "target_duration_sec", 180),
            "max_timeline_rows_per_clip": getattr(config.plan, "max_timeline_rows_per_clip", 8),
            "max_key_moments_per_clip": getattr(config.plan, "max_key_moments_per_clip", 6),
            "max_candidate_clips": getattr(config.plan, "max_candidate_clips", 60),
            "shortlist_prompt": prompts["vlog_plan_shortlist"],
            "visual_transition_review": bool(getattr(config.plan, "visual_transition_review", False)),
            "transition_review_version": VISUAL_TRANSITION_REVIEW_VERSION,
            "transition_review_prompt": prompts["transition_review"],
            "transition_review_task": _task_lineage_settings(config, "video_analyze"),
            "max_transcript_segments_per_clip": (
                getattr(config.whisper, "max_segments_per_clip", 5) if transcripts_enabled else None
            ),
            "transcript_prompt": transcript_prompt,
            # Only projected fields affect the prompt. Detailed timeline rows
            # omitted by the budget must not invalidate an otherwise valid plan.
            "clips": build_plan_clips(clips, config),
            "transcripts": transcript_lineage,
            "entity_consistency": consistency_report,
            "context": _prompt_context_parts(config, context_override),
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _archived_index_keys(config: AppConfig) -> set[str]:
    """Index keys whose analysis artifacts belong to a superseded compress."""
    width = config.naming.index_width
    keys: set[str] = set()
    for index in read_archived_indices(config.compressed_dir):
        keys.update(expand_index_keys(format_index(index, width), index_width=width))
    return keys


def _file_index_keys(path: Path, config: AppConfig, data: dict[str, Any] | None = None) -> set[str]:
    """Normalized index keys for an analysis artifact."""
    raw = (data or {}).get("index")
    if raw is None:
        prefix = path.stem.split("_", 1)[0]
        raw = prefix if prefix.isdigit() else None
    try:
        index = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return set()
    width = config.naming.index_width
    return expand_index_keys(format_index(index, width), index_width=width)


def discover_day_labels(config: AppConfig) -> list[str]:
    """Return sorted day labels present in usable project analysis artifacts."""
    labels, _ = _discover_day_labels_with_errors(config)
    return labels


def _no_analyzed_media_for_day_message(
    config: AppConfig,
    day_label: str,
    *,
    available: list[str] | None = None,
) -> str | None:
    """Explain an invalid requested day without treating an empty project as invalid."""
    available_days = discover_day_labels(config) if available is None else available
    if not available_days or day_label in available_days:
        return None
    return t(
        "task.day_scope.no_analyzed_media",
        {"day": day_label, "available": ", ".join(available_days)},
    )


def _no_analyzed_media_for_day_error(config: AppConfig, day_label: str) -> RuntimeError | None:
    message = _no_analyzed_media_for_day_message(config, day_label)
    return RuntimeError(message) if message is not None else None


def _discover_day_labels(config: AppConfig) -> list[str]:
    return discover_day_labels(config)


def _discover_day_labels_with_errors(config: AppConfig) -> tuple[list[str], list[tuple[str, str]]]:
    labels: set[str] = set()
    skipped: list[tuple[str, str]] = []
    selection = _project_selection_stems(config)
    archived = _archived_index_keys(config)
    for json_file in sorted(config.texts_dir.glob("*.json")):
        if selection is not None and not _matches_selected_artifact(json_file, selection):
            continue
        if _file_index_keys(json_file, config) & archived:
            continue
        data, error = _read_json_object(json_file)
        if error is not None:
            skipped.append((json_file.name, error))
            continue
        if data is None:
            skipped.append((json_file.name, t("task.plan.json_not_object")))
            continue
        labels.add(_analysis_day_label(data))
    return sorted(labels), skipped


@dataclass(slots=True)
class _PlanClipEntry:
    """One validated analysis JSON row collected before clip assembly."""

    json_file: Path
    data: dict[str, Any]
    index: int
    source_stem: str
    match_stem: str
    media_index: str
    compressed_path: Path
    segment_offset_sec: float
    capture_source: str
    compressed_source: str
    identity: MediaIdentity | None


def _same_media_index(left: Any, right: Any, *, index_width: int) -> bool:
    return bool(expand_index_keys(left, index_width=index_width) & expand_index_keys(right, index_width=index_width))


def _collect_plan_clips(
    config: AppConfig,
    day_label: str,
    files: list[str] | None,
    *,
    filter_by_day: bool,
    cancel_event: threading.Event | None,
    report: bool = True,
) -> tuple[list[dict[str, Any]], list[tuple[str, str]], bool]:
    selected = _selection_from_files(files) if files is not None else None
    project_selection = _project_selection_stems(config)
    media_aliases = collect_media_index_aliases(config)
    archived = _archived_index_keys(config)
    if report and selected is not None:
        print(t("task.plan.filter_selected", {"count": len(selected)}))

    clips: list[dict[str, Any]] = []
    skipped_inputs: list[tuple[str, str]] = []
    entries: list[_PlanClipEntry] = []
    ffprobe = ""
    ffprobe_resolved = False
    for json_file in sorted(config.texts_dir.glob("*.json")):
        if cancel_event and cancel_event.is_set():
            return clips, skipped_inputs, True
        if selected is not None and not _matches_selected_artifact(json_file, selected):
            continue
        if project_selection is not None and not _matches_selected_artifact(json_file, project_selection):
            continue
        data, error = _read_json_object(json_file)
        if error is not None:
            skipped_inputs.append((json_file.name, error))
            continue
        if data is None:
            skipped_inputs.append((json_file.name, t("task.plan.json_not_object")))
            continue
        if filter_by_day and _analysis_day_label(data) != day_label:
            continue
        # A recompress that moved this source to a new index archives the old
        # slot in .vmeta; its analysis would otherwise enter the plan twice.
        if _file_index_keys(json_file, config, data) & archived:
            continue
        raw_idx = data.get("index")
        if raw_idx is None:
            raw_idx = json_file.stem[:3]
        try:
            idx = int(raw_idx)
        except (ValueError, TypeError):
            if report:
                print(t("task.plan.invalid_index", {"index": raw_idx, "name": json_file.name}))
            skipped_inputs.append((json_file.name, t("task.plan.index_invalid_reason")))
            continue
        resolved_media = _resolve_cut_media(
            config,
            config.compressed_dir,
            str(idx),
            "compressed",
            project_selection,
            media_aliases,
        )
        if resolved_media is None:
            skipped_inputs.append((json_file.name, t("task.plan.media_missing_reason")))
            continue
        identity = load_identity(data)
        if identity is not None:
            source_stem = identity.original_stem
            match_stem = identity.compressed_stem
            segment_offset = legacy_segment_offset_sec(identity)
        else:
            source_stem = Path(data.get("source_file", "")).stem or json_file.stem
            match_stem = source_stem
            segment_offset = 0.0
        capture_source = str(getattr(identity, "original_path", "") or data.get("source_file", "") or "")
        compressed_source = str(
            getattr(identity, "compressed_path", "")
            or data.get("compressed_file", "")
            or resolved_media.compressed_path
        )
        if capture_source and Path(capture_source).is_file() and not ffprobe_resolved:
            ffprobe_resolved = True
            with contextlib.suppress(OSError):
                ffprobe = resolve_binary(config.paths.ffprobe, "ffprobe")
        entries.append(
            _PlanClipEntry(
                json_file=json_file,
                data=data,
                index=idx,
                source_stem=source_stem,
                match_stem=match_stem,
                media_index=resolved_media.media_index,
                compressed_path=resolved_media.compressed_path,
                segment_offset_sec=segment_offset,
                capture_source=capture_source,
                compressed_source=compressed_source,
                identity=identity,
            )
        )

    # When an old analysis row and a current analysis row point at the same
    # compressed file, keep the row whose index is the current media index.
    # A legacy row is still useful when it is the only analysis available.
    current_media = {
        entry.compressed_path
        for entry in entries
        if _same_media_index(entry.index, entry.media_index, index_width=config.naming.index_width)
    }
    if current_media:
        current_entries: list[_PlanClipEntry] = []
        for entry in entries:
            if entry.compressed_path in current_media and not _same_media_index(
                entry.index,
                entry.media_index,
                index_width=config.naming.index_width,
            ):
                skipped_inputs.append((entry.json_file.name, t("task.plan.media_missing_reason")))
                continue
            current_entries.append(entry)
        entries = current_entries

    if cancel_event and cancel_event.is_set():
        return clips, skipped_inputs, True
    # Container creation_time probes cost one ffprobe spawn per clip and are
    # far worse against network shares; batch the first pass on a small pool.
    probed_capture_times = _probe_creation_time_texts((entry.capture_source for entry in entries), ffprobe)
    for entry in entries:
        if cancel_event and cancel_event.is_set():
            return clips, skipped_inputs, True
        capture_source = entry.capture_source
        telemetry = load_telemetry_summary(Path(capture_source)) if capture_source else None
        clip: dict[str, Any] = {
            "index": format_index(entry.index, config.naming.index_width),
            "title": entry.data.get("title", ""),
            "summary": entry.data.get("summary", ""),
            "location": entry.data.get("location", ""),
            "duration_sec": _clip_duration_sec(config, entry.data, entry.identity),
            "capture_time": _capture_time(
                entry.data,
                entry.source_stem,
                capture_source,
                ffprobe,
                telemetry.capture_time if telemetry is not None else None,
                probed_capture_time=probed_capture_times.get(capture_source),
            ),
            "mood": entry.data.get("mood", ""),
            "voiceover": _read_voiceover(config, entry.json_file),
            "timeline": entry.data.get("timeline", []),
            "highlights": entry.data.get("highlights", []),
            "key_moments": entry.data.get("key_moments", []),
            "suggested_use": entry.data.get("suggested_use", ""),
            "source_stem": entry.source_stem,
            "match_stem": entry.match_stem,
            "segment_offset_sec": entry.segment_offset_sec,
            "_original_path": capture_source,
            "_compressed_path": entry.compressed_source,
        }
        if telemetry is not None and telemetry.latitude is not None and telemetry.longitude is not None:
            clip["gps"] = {"latitude": telemetry.latitude, "longitude": telemetry.longitude}
        clips.append(clip)
    return clips, skipped_inputs, False


def _try_reuse_existing_plan(
    config: AppConfig,
    day_label: str,
    clips: list[dict[str, Any]],
    out_json: Path,
    out_md: Path,
    *,
    files: list[str] | None,
    overwrite: bool,
    task_prompts: dict[str, str] | None,
    context_override: str | None,
) -> dict[str, Any] | None:
    # files= means a selection-scoped plan; never short-circuit with a prior full plan (I1).
    if files is not None or overwrite or not config.analyze.skip_existing:
        return None
    if not (out_json.exists() and out_md.exists()):
        return None
    current = _plan_lineage_fingerprint(
        config,
        clips,
        day_label=day_label,
        task_prompts=task_prompts,
        context_override=context_override,
    )
    existing = read_reusable_artifact(out_json, current, allow_legacy=True)
    if existing is not None:
        # Legacy cache without lineage: accept it (best effort) by stamping
        # a fresh marker so only genuinely-new inputs invalidate it.
        if existing.get("_lineage") is None:
            existing["_lineage"] = current
            write_json_atomic(out_json, existing)
        print(t("task.plan.skip_existing", {"day": day_label}))
        return existing
    _, error = _read_json_object(out_json)
    print(t("task.plan.replan_corrupt" if error else "task.plan.replan_lineage", {"day": day_label}))
    return None


def _load_plan_transcripts(config: AppConfig) -> dict[str, dict]:
    transcripts_map: dict[str, dict] = {}
    trans_dir = config.transcripts_dir
    if trans_dir.is_dir() and config.whisper.enabled and config.plan.use_transcripts:
        project_selection = _project_selection_stems(config)
        for tf in sorted(trans_dir.glob("*_transcript.json")):
            if project_selection is not None and not _matches_selected_artifact(tf, project_selection):
                continue
            data, error = _read_json_object(tf)
            if error is not None or data is None:
                continue
            identity = load_identity(data)
            if identity is not None:
                stem = identity.compressed_stem
            else:
                stem = data.get("source_stem", "")
                if not isinstance(stem, str):
                    continue
                if "_" in stem:
                    stem = stem.split("_", 1)[1]
                stem = SEGMENT_SUFFIX_RE.sub("", stem)
            if stem:
                transcripts_map[stem.lower()] = data
    if config.plan.use_transcripts and not transcripts_map:
        print(t("task.plan.transcripts_missing"))
        print(t("task.plan.transcripts_missing_hint"))
    return transcripts_map


def _build_plan_markdown(plan: dict[str, Any], day_label: str) -> list[str]:
    lines = [
        f"# {plan.get('day_title', day_label)}",
        "",
        t("plan.md_theme", {"theme": plan.get("theme", "")}),
        t("plan.md_estimated", {"seconds": plan.get("total_estimated_sec", "")}),
        "",
    ]
    source_inputs = plan.get("source_inputs") or []
    if source_inputs:
        lines.append(t("plan.md_source_section"))
        lines.append("")
        for entry in source_inputs:
            idx = entry.get("index", "?")
            stem = entry.get("source_stem", "")
            lines.append(f"- `{idx}` {stem}")
        lines.append("")
    lines.append(t("plan.md_sequence_section"))
    for item in plan.get("sequence", []):
        lines.extend(
            [
                f"### {item.get('index', '?')} {item.get('title', '')}",
                t("plan.md_reason", {"reason": item.get("reason", "")}),
                t("plan.md_timeline", {"timeline": item.get("use_timeline", "")}),
                t("plan.md_voiceover", {"hint": item.get("voiceover_hint", "")}),
                "",
            ]
        )
    lines.extend(
        [
            t("plan.md_opening_section"),
            plan.get("opening_tip", ""),
            "",
            t("plan.md_ending_section"),
            plan.get("ending_tip", ""),
        ]
    )
    return lines


def _finalize_plan(
    ctx: PlanContext,
    plan: dict[str, Any],
    clips: list[dict[str, Any]],
    out_json: Path,
    out_md: Path,
    *,
    snapped_count: int,
    protected_overwrite: bool,
    transcripts_map: dict[str, dict],
    reviewed_count: int = 0,
) -> dict[str, Any]:
    from clio.plan_model import Plan

    config = ctx.config
    day_label = ctx.day_label
    tracker = ctx.tracker

    plan_obj = Plan.from_dict(plan)
    if snapped_count or reviewed_count:
        plan_obj.recalculate_total_estimated_sec()
    plan = plan_obj.to_dict()
    plan["source_inputs"] = _source_inputs_from_clips(clips)
    if config.plan.use_transcripts:
        plan["_transcripts_missing"] = not transcripts_map
    plan = add_schema_version(plan)
    clear_user_edited(plan)
    plan["_lineage"] = _plan_lineage_fingerprint(
        config,
        clips,
        day_label=day_label,
        task_prompts=ctx.task_prompts,
        context_override=ctx.context_override,
        consistency_report=ctx.entity_consistency,
    )
    if protected_overwrite:
        backup_artifacts([out_json, out_md])
    write_json_atomic(out_json, plan)
    if tracker:
        tracker.log(t("task.plan.log_done", {"day": day_label}))

    write_text_atomic(out_md, "\n".join(_build_plan_markdown(plan, day_label)))
    print(f"  -> {out_md.name}")

    state = ProcessingState(config.paths.output_dir)
    for clip in clips:
        source_stem = clip.get("source_stem", "")
        if not source_stem:
            continue
        source_path = clip.get("_original_path") or clip.get("_compressed_path")
        state.mark(Path(str(source_path)) if source_path else source_stem, "plan", "done")
    return plan


def run_plan_vlog(
    config: AppConfig,
    day_label: str = "day1",
    tracker: ProgressReporter | None = None,
    cancel_event: threading.Event | None = None,
    files: list[str] | None = None,
    overwrite: bool = False,
    confirm_plan_overwrite: bool = False,
    confirm_artifact_overwrite: bool = False,
    context_override: str | None = None,
    filter_by_day: bool | None = None,
    task_prompts: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Public entry point; the 11 run options travel in one PlanContext."""
    ctx = PlanContext.for_task(
        config,
        day_label=day_label,
        tracker=tracker,
        cancel_event=cancel_event,
        files=files,
        overwrite=overwrite,
        confirm_plan_overwrite=confirm_plan_overwrite,
        confirm_artifact_overwrite=confirm_artifact_overwrite,
        context_override=context_override,
        filter_by_day=filter_by_day,
        task_prompts=task_prompts,
    )
    return _run_plan_vlog(ctx)


def _run_plan_vlog(ctx: PlanContext) -> dict[str, Any] | None:
    config = ctx.config
    day_label = ctx.day_label
    tracker = ctx.tracker
    cancel_event = ctx.cancel_event
    files = ctx.files
    overwrite = ctx.overwrite
    confirm_plan_overwrite = ctx.confirm_plan_overwrite
    confirm_artifact_overwrite = ctx.confirm_artifact_overwrite
    context_override = ctx.context_override
    filter_by_day = ctx.filter_by_day
    task_prompts = ctx.task_prompts
    config.plans_dir.mkdir(parents=True, exist_ok=True)
    filter_by_day = _resolve_filter_by_day(config, files, filter_by_day)
    token_store = FileTokenUsageStore(str(config.paths.output_dir))
    safe_day = plan_day_stem(day_label)

    out_json = config.plans_dir / f"{safe_day}_plan.json"
    out_md = config.plans_dir / f"{safe_day}_plan.md"
    if not confirm_plan_overwrite and plan_overwrite_confirmation_required(config, day_label, files):
        raise PlanOverwriteConfirmationRequired(t("task.plan.overwrite_confirmation_required", {"day": day_label}))

    clips, skipped_inputs, cancelled = _collect_plan_clips(
        config,
        day_label,
        files,
        filter_by_day=filter_by_day,
        cancel_event=cancel_event,
    )
    if cancelled:
        print(t("task.plan.cancelled"))
        return None

    _report_skipped_inputs(skipped_inputs)
    if not clips:
        if skipped_inputs:
            raise _unusable_inputs_error(skipped_inputs)
        if filter_by_day:
            scope_error = _no_analyzed_media_for_day_error(config, day_label)
            if scope_error is not None:
                raise scope_error
        print(t("task.plan.no_usable_media"))
        return None

    consistency_report = load_entity_consistency(
        config,
        day_label,
        clips,
        task_prompts,
        context_override,
    )
    existing = _try_reuse_existing_plan(
        config,
        day_label,
        clips,
        out_json,
        out_md,
        files=files,
        overwrite=overwrite,
        task_prompts=task_prompts,
        context_override=context_override,
    )
    if existing is not None:
        return existing

    protected_overwrite = artifact_requires_overwrite_confirmation(out_json)
    if protected_overwrite and not confirm_artifact_overwrite:
        raise ArtifactOverwriteConfirmationRequired(
            t("task.artifact.overwrite_confirmation_required", {"items": out_json.name}),
            [out_json, out_md],
        )

    transcripts_map = _load_plan_transcripts(config)
    plan_clips = build_plan_clips(clips, config)
    timeline_rows = sum(len(clip.get("timeline", [])) for clip in plan_clips)
    projected_chars = len(json.dumps(plan_clips, ensure_ascii=False, separators=(",", ":")))

    if tracker:
        tracker.update(phase="plan", total=1, current=0, message=t("task.plan.progress_message", {"day": day_label}))
    with timed(t("task.plan.timed_label", {"day": day_label, "count": len(clips)})):
        print(t("task.plan.material_count", {"day": day_label, "count": len(clips)}))
        print(
            t(
                "task.plan.budget_projection",
                {
                    "clips": len(plan_clips),
                    "rows": timeline_rows,
                    "chars": projected_chars,
                },
            )
        )
        plan = plan_daily_vlog(
            plan_clips,
            config,
            day_label,
            transcripts_map=transcripts_map,
            use_transcripts=config.plan.use_transcripts,
            token_store=token_store,
            context_override=context_override,
            task_prompts=task_prompts,
            full_clips=clips,
            entity_consistency=consistency_report,
            cancel_event=cancel_event,
        )
    sequence = plan.get("sequence")
    pre_snap_timelines = (
        [segment.get("use_timeline") for segment in sequence if isinstance(segment, dict)]
        if isinstance(sequence, list)
        else []
    )
    video_paths: dict[str, str] = {}
    for clip in clips:
        if not isinstance(clip, dict):
            continue
        video = clip.get("_compressed_path") or clip.get("_original_path")
        if video:
            video_paths[_normalize_index(clip.get("index"))] = str(video)
    snapped_count = snap_plan_ranges(
        plan,
        clips,
        transcripts_map,
        video_paths=video_paths,
        ffmpeg=str(getattr(config.paths, "ffmpeg", "") or ""),
    )
    if snapped_count:
        # Snapping is post-processing: re-check ranges and same-source overlap
        # against the full clip set, and roll back if it broke either.
        issues = plan_validation_issues(
            plan,
            clips,
            0.0,
            min_segment_sec=float(getattr(config.plan, "min_segment_sec", 3.0) or 3.0),
        )
        if issues:
            for segment, original in zip(
                (item for item in plan.get("sequence", []) if isinstance(item, dict)),
                pre_snap_timelines,
                strict=False,
            ):
                segment["use_timeline"] = original
            print(t("task.plan.snap_postcheck_failed", {"errors": "；".join(issues)}))
            snapped_count = 0
        else:
            print(t("task.plan.snap_summary", {"count": snapped_count}))

    # Visual transition review runs after snapping (the observation step) so
    # its start/end micro-adjustments survive into the written plan and cuts.
    reviewed_count = 0
    if bool(getattr(config.plan, "visual_transition_review", False)):
        pre_review = [segment.get("use_timeline") for segment in plan.get("sequence", []) if isinstance(segment, dict)]
        reviewed = review_plan_transitions(
            plan,
            config,
            clips,
            cancel_event=cancel_event,
            task_prompts=task_prompts,
        )
        post_review = [
            segment.get("use_timeline") for segment in reviewed.get("sequence", []) if isinstance(segment, dict)
        ]
        reviewed_count = sum(1 for before, after in zip(pre_review, post_review, strict=False) if before != after)
        plan = reviewed
        if reviewed_count:
            issues = plan_validation_issues(
                plan,
                clips,
                0.0,
                min_segment_sec=float(getattr(config.plan, "min_segment_sec", 3.0) or 3.0),
            )
            if issues:
                for segment, original in zip(
                    (item for item in plan.get("sequence", []) if isinstance(item, dict)),
                    pre_review,
                    strict=False,
                ):
                    segment["use_timeline"] = original
                print(t("task.plan.snap_postcheck_failed", {"errors": "；".join(issues)}))
                reviewed_count = 0
    ctx_with_ai = ctx.with_ai_inputs(
        clips=clips,
        transcripts_map=transcripts_map,
        full_clips=clips,
        entity_consistency=consistency_report,
    )
    return _finalize_plan(
        ctx_with_ai,
        plan,
        clips,
        out_json,
        out_md,
        snapped_count=snapped_count,
        protected_overwrite=protected_overwrite,
        transcripts_map=transcripts_map,
        reviewed_count=reviewed_count,
    )


def _merge_trip_plan(existing: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    """Merge regenerated days into the previous trip plan.

    A rerun may only cover a subset of days (R-12). Replacing the whole file
    would silently drop the days that were not regenerated in this pass.
    """
    merged = dict(existing)
    days: dict[str, dict[str, Any]] = {}
    for day in existing.get("days", []):
        if isinstance(day, dict) and day.get("day_label") is not None:
            days[str(day["day_label"])] = day
    for day in summary.get("days", []):
        if isinstance(day, dict) and day.get("day_label") is not None:
            days[str(day["day_label"])] = day
    merged.update({key: value for key, value in summary.items() if key != "days"})
    merged["days"] = list(days.values())
    return merged


def run_plan_all_days(
    config: AppConfig,
    tracker: ProgressReporter | None = None,
    cancel_event: threading.Event | None = None,
    overwrite: bool = False,
    confirm_artifact_overwrite: bool = False,
    context_override: str | None = None,
    task_prompts: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    labels, skipped_inputs = _discover_day_labels_with_errors(config)
    if not labels:
        if skipped_inputs:
            _report_skipped_inputs(skipped_inputs)
            raise _unusable_inputs_error(skipped_inputs)
        print(t("task.plan.no_analysis"))
        return None

    summary: dict[str, Any] = {"days": []}
    for day_label in labels:
        if cancel_event and cancel_event.is_set():
            print(t("task.plan.all_days_cancelled"))
            break
        plan = run_plan_vlog(
            config,
            day_label=day_label,
            tracker=tracker,
            cancel_event=cancel_event,
            overwrite=overwrite,
            confirm_artifact_overwrite=confirm_artifact_overwrite,
            context_override=context_override,
            filter_by_day=True,
            task_prompts=task_prompts,
        )
        if plan is None:
            continue
        sequence = plan.get("sequence", [])
        summary["days"].append(
            {
                "day_label": day_label,
                "day_title": plan.get("day_title", day_label),
                "theme": plan.get("theme", ""),
                "clip_count": len(sequence) if isinstance(sequence, list) else 0,
                "total_estimated_sec": plan.get("total_estimated_sec", 0),
                "plan_file": f"{plan_day_stem(day_label)}_plan.json",
            }
        )

    if not summary["days"]:
        return None
    add_schema_version(summary)
    config.plans_dir.mkdir(parents=True, exist_ok=True)
    out_json = config.plans_dir / "trip_plan.json"
    # R-12: cancellation must never publish a truncated multi-day index.
    if cancel_event and cancel_event.is_set():
        print(t("task.plan.all_days_cancelled"))
        return summary
    previous: dict[str, Any] | None = None
    if out_json.is_file():
        try:
            loaded = json.loads(out_json.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                previous = loaded
        except (OSError, ValueError, TypeError):
            previous = None
    if previous is not None:
        summary = _merge_trip_plan(previous, summary)
        add_schema_version(summary)
    write_json_atomic(out_json, summary)
    print(f"  -> {out_json.name}")
    return summary
