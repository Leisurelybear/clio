from __future__ import annotations

import copy
import json
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from math import ceil
from pathlib import Path
from typing import Any

from clio._constants import VIDEO_EXTENSIONS
from clio.ai.base import TaskName
from clio.analyze_windows import build_analyze_windows
from clio.artifact_guard import artifact_requires_overwrite_confirmation, read_reusable_artifact
from clio.asr.readiness import check_asr_ready
from clio.compress import _resolve_upload_max_mb, analysis_compress_warnings, estimate_analysis_upload_mb
from clio.config.models import AppConfig
from clio.i18n import t
from clio.identity import is_legacy_split_path
from clio.index import ArtifactIndex
from clio.tasks._helpers import (
    MediaSelection,
    _matches_selected_artifact,
    _matches_selected_stem,
    _path_key,
    _project_selection_stems,
    _selection_from_files,
)
from clio.tasks.analyze import (
    _build_stem_to_path,
    _collect_project_items,
    _collect_single_file_items,
    _effective_analysis_context,
    _filter_selected_items,
    _legacy_analysis_lineage_fingerprint,
    _load_transcript_context,
    _uses_multiple_windows,
    analysis_artifact_overwrite_required,
    analysis_cache_status,
    analysis_skip_reason,
    reanalyze_if_needed,
    transcribe_needed,
)
from clio.tasks.compress import _find_reusable, _scan_existing_compressed, _select_compress_videos
from clio.tasks.consistency import entity_consistency_paths, load_entity_consistency
from clio.tasks.label import _find_compressed_video, _label_index
from clio.tasks.plan import (
    _collect_plan_clips,
    _no_analyzed_media_for_day_message,
    _plan_lineage_fingerprint,
    _resolve_filter_by_day,
    discover_day_labels,
    plan_artifact_overwrite_required,
    plan_overwrite_confirmation_required,
)
from clio.tasks.scripts import (
    _load_plan_voiceover_inputs,
    _load_script_template,
    _plan_voiceover_lineage_fingerprint,
    _voiceover_lineage_fingerprint,
    plan_voiceover_artifact_overwrite_required,
    voiceover_analysis_inputs,
    voiceover_artifact_overwrite_required,
)
from clio.ui.services.run_estimate import (
    ANALYZE_CALL_COMPLETION_TOKENS,
    ANALYZE_CALL_PROMPT_OVERHEAD_TOKENS,
    ANALYZE_SUMMARY_COMPLETION_TOKENS,
    ANALYZE_SUMMARY_PROMPT_TOKENS,
    EstimatedCall,
    combine_usage,
    consistency_call,
    estimate_usage,
    not_applicable_usage,
    plan_calls,
    plan_voiceover_call,
    voiceover_call,
)
from clio.utils import get_duration_sec, plan_day_stem, resolve_binary
from clio.vmeta import VMETA_EXT, VideoMeta


def _step_label(name: str) -> str:
    """Step label for the run preview, resolved from the active locale."""
    return t(f"run.step.{name}.label", fallback=name)


_RUN_PREVIEW_STAGES = (
    ("source_prep", ("compress", "transcribe")),
    ("ai_analysis", ("analyze",)),
    ("plan_alignment", ("consistency", "voiceover", "plan")),
    ("voiceover_delivery", ("plan_voiceover", "label")),
)

# Runtime order. Preview rows follow what the pipeline will actually execute so
# cascade review cannot report a downstream artifact as safely reusable.
PIPELINE_PREVIEW_ORDER = (
    "compress",
    "transcribe",
    "analyze",
    "consistency",
    "voiceover",
    "plan",
    "plan_voiceover",
    "label",
)

# Upstream step -> steps whose cached artifacts its rerun can invalidate.
# A changed/new analysis feeds label as well: labeling reads every current
# analysis JSON, so a same-run analysis invalidates its "reusable" answer.
_PIPELINE_CASCADE_EDGES = {
    "compress": ("analyze", "transcribe"),
    "transcribe": ("analyze",),
    "analyze": ("consistency", "voiceover", "plan", "label"),
    "consistency": ("plan",),
    "voiceover": ("plan",),
    "plan": ("plan_voiceover",),
}

# Step -> upstream steps that must produce their artifact before the step has an
# input at all. Unlike the cascade graph this ignores cache identity rules: a
# missing transcript or analysis is simply unproducible until its producer runs.
_PIPELINE_INPUT_EDGES = {
    "transcribe": ("compress",),
    "analyze": ("compress", "transcribe"),
    "consistency": ("analyze",),
    "voiceover": ("analyze",),
    "plan": ("analyze",),
    "plan_voiceover": ("plan",),
    "label": ("analyze",),
}

_DAY_SCOPED_PREVIEW_STEPS = frozenset({"consistency", "plan", "plan_voiceover"})

# Rows whose whole input artifact is rewritten by a same-run producer. Even
# with a stale artifact on disk their reuse cannot be decided before that
# producer finishes, so they wait instead of being reported as reusable.
_DEFER_WHEN_PRODUCER_RUNS = frozenset({"plan_voiceover"})

# Video cost estimate. Runtime samples frames at 3 fps, so the old "tokens per
# video second" table under-counted by roughly one order of magnitude. Google's
# video-understanding/token docs (checked 2026-11) give 66 tokens per low-
# resolution frame, 258 per frame otherwise, plus 32 audio tokens per second.
# Values are per model family with a conservative default; they are budgets for
# a preview, not a provider invoice.
ANALYZE_SAMPLING_FPS = 3
ANALYZE_AUDIO_TOKENS_PER_SEC = 32
_ANALYZE_FRAME_TOKENS_BY_MODEL: dict[str, dict[str, int]] = {
    "gemini-4": {"low": 66, "medium": 258, "high": 258},
    "gemini-3": {"low": 66, "medium": 258, "high": 258},
    "gemini-2": {"low": 66, "medium": 258, "high": 258},
    "gemini-1.5": {"low": 66, "medium": 258, "high": 258},
}
_ANALYZE_FRAME_TOKENS_DEFAULT = {"low": 66, "medium": 258, "high": 258}


def _video_token_params(config: AppConfig) -> tuple[int, int, str]:
    """Return ``(tokens_per_frame, audio_tokens_per_sec, model_label)``."""
    tasks = getattr(getattr(config, "ai", None), "tasks", {}) or {}
    task = tasks.get("video_analyze") if isinstance(tasks, dict) else None
    model = str(getattr(task, "model", "") or "")
    family = next(
        (name for name in _ANALYZE_FRAME_TOKENS_BY_MODEL if model.lower().startswith(name)),
        "",
    )
    table = _ANALYZE_FRAME_TOKENS_BY_MODEL.get(family, _ANALYZE_FRAME_TOKENS_DEFAULT)
    resolution = str(getattr(config.analyze, "media_resolution", "medium") or "medium").lower()
    return table.get(resolution, table["medium"]), ANALYZE_AUDIO_TOKENS_PER_SEC, model or "default"


def _analyze_cost_formula(config: AppConfig) -> str:
    per_frame, audio_per_sec, model = _video_token_params(config)
    resolution = str(getattr(config.analyze, "media_resolution", "medium") or "medium").lower()
    return (
        f"video_tokens = ceil(duration_sec) x {ANALYZE_SAMPLING_FPS} fps x {per_frame} tokens/frame "
        f"+ duration_sec x {audio_per_sec} audio tokens/sec "
        f"({model}/{resolution}; Gemini static-mode docs, checked 2026-11)"
    )


def _analyze_usage(
    config: AppConfig,
    running: list[tuple[Path, Path, float]],
) -> dict[str, Any]:
    """Estimate analyze calls with the 3-fps frame/audio token formula."""
    per_frame, audio_per_sec, _model = _video_token_params(config)
    calls: list[EstimatedCall] = []
    upload_bytes = 0
    for compressed, _original, duration_sec in running:
        duration_sec = max(0.0, duration_sec)
        source_bytes = _file_size(compressed)
        windows = (
            []
            if is_legacy_split_path(compressed) or duration_sec <= 0
            else build_analyze_windows(
                duration_sec,
                int(getattr(config.analyze, "window_max_min", 15) or 15),
                int(getattr(config.analyze, "window_overlap_sec", 20) or 0),
            )
        )
        if is_legacy_split_path(compressed) or not windows:
            calls.append(_analyze_call(config, duration_sec, per_frame, audio_per_sec))
            upload_bytes += source_bytes
            continue
        calls.extend(_analyze_call(config, window.duration_sec, per_frame, audio_per_sec) for window in windows)
        if len(windows) > 1:
            calls.append(
                EstimatedCall(
                    TaskName.REFINE_TEXT,
                    prompt_tokens=ANALYZE_SUMMARY_PROMPT_TOKENS,
                    completion_tokens=ANALYZE_SUMMARY_COMPLETION_TOKENS,
                )
            )
            upload_bytes += round(source_bytes * sum(window.duration_sec for window in windows) / duration_sec)
        else:
            upload_bytes += source_bytes
    usage = estimate_usage(config, calls, upload_bytes=upload_bytes)
    return {**usage, "estimate_formula": _analyze_cost_formula(config)}


def _analyze_call(config: AppConfig, duration_sec: float, per_frame: int, audio_per_sec: int) -> EstimatedCall:
    seconds = ceil(max(0.0, duration_sec))
    video_tokens = seconds * ANALYZE_SAMPLING_FPS * per_frame + ceil(max(0.0, duration_sec) * audio_per_sec)
    return EstimatedCall(
        TaskName.VIDEO_ANALYZE,
        prompt_tokens=ANALYZE_CALL_PROMPT_OVERHEAD_TOKENS + video_tokens,
        completion_tokens=ANALYZE_CALL_COMPLETION_TOKENS,
    )


def _ordered_steps(steps: Iterable[str]) -> list[str]:
    """Return unique step names in canonical pipeline order; unknown steps last."""
    unique: list[str] = []
    for step in steps:
        if step not in unique:
            unique.append(step)
    in_order = [step for step in PIPELINE_PREVIEW_ORDER if step in unique]
    return in_order + [step for step in unique if step not in PIPELINE_PREVIEW_ORDER]


def _cascade_sources(config: AppConfig, *, use_transcripts: bool) -> dict[str, tuple[str, ...]]:
    """Reverse the cascade graph, dropping edges that do not apply to this run.

    Transcript audio comes from the compressed video only while compression keeps
    audio; with ``remove_audio`` transcription reads the original footage, so a
    compress rerun cannot invalidate an existing transcript.
    """
    sources: dict[str, list[str]] = {}
    for upstream, targets in _PIPELINE_CASCADE_EDGES.items():
        for target in targets:
            if upstream == "compress" and target == "transcribe" and config.compress.remove_audio:
                continue
            if upstream == "transcribe" and not use_transcripts:
                continue
            sources.setdefault(target, []).append(upstream)
    return {target: tuple(items) for target, items in sources.items()}


def _input_sources(config: AppConfig, *, use_transcripts: bool) -> dict[str, tuple[str, ...]]:
    """Reverse the input graph: which earlier steps unlock a step's missing input."""
    sources: dict[str, list[str]] = {}
    for target, upstreams in _PIPELINE_INPUT_EDGES.items():
        for upstream in upstreams:
            if upstream == "transcribe" and not use_transcripts:
                continue
            sources.setdefault(target, []).append(upstream)
    return {target: tuple(items) for target, items in sources.items()}


def _row_is_reusable(row: dict[str, Any]) -> bool:
    """A row is reusable only when every item is a verified existing artifact."""
    total = int(row.get("total") or 0)
    return (
        total > 0
        and not row.get("disabled")
        and not row.get("deferred")
        and not row.get("blocking")
        and not row.get("warnings")
        and not row.get("cascade_assumed")
        and int(row.get("will_run") or 0) == 0
        and int(row.get("will_skip") or 0) == total
    )


def _steps_that_run(preview_steps: list[dict[str, Any]]) -> set[str]:
    """Steps with confirmed work in this request."""
    return {
        str(row.get("name")) for row in preview_steps if not row.get("disabled") and int(row.get("will_run") or 0) > 0
    }


def _defer_same_run_inputs(
    *,
    sources: dict[str, tuple[str, ...]],
    selected_steps: list[str],
    producers: set[str],
    preview_steps: list[dict[str, Any]],
    day_labels: list[str],
    media_max: int,
    new_media_count: int = 0,
) -> set[str]:
    """Turn "input not produced yet" into a wait instead of a blocker.

    When the same request runs the step that creates the missing input, the row is
    not actionable and not blocked: it simply follows that upstream step. Volume
    stays a maximum because it depends on output that does not exist yet.
    Returns every step that may produce output in this run, including the rows
    that were just deferred.
    """
    rows_by_name = {str(row.get("name")): row for row in preview_steps}
    selected = set(selected_steps)
    may_run = set(producers)
    for name in PIPELINE_PREVIEW_ORDER:
        row = rows_by_name.get(name)
        if row is None:
            continue
        if row.get("disabled"):
            may_run.discard(name)
            continue
        providers = [src for src in sources.get(name, ()) if src in selected and src in may_run]
        if not providers:
            continue
        total = int(row.get("total") or 0)
        if total > 0 and name not in _DEFER_WHEN_PRODUCER_RUNS:
            # A stale artifact may be invalidated by the producer, but the row
            # still has a usable input shape, so the cascade pass covers it.
            continue
        # Waiting is the only user-facing meaning for a deferred row, so a
        # cascade marker left by an earlier pass must not survive it.
        row.pop("cascade_from", None)
        row.pop("cascade_assumed", None)
        if total > 0:
            # Keep the current skip count as a maximum, never as a promise.
            row.update(
                {
                    "deferred": True,
                    "waiting_on": providers,
                    "warnings": [],
                    "will_run": 0,
                    "will_run_max": total,
                    "will_skip_min": 0,
                    "estimate_is_minimum": True,
                    **not_applicable_usage(),
                }
            )
            may_run.add(name)
            continue
        row.update(
            {
                "deferred": True,
                "waiting_on": providers,
                "warnings": [],
                "estimate_is_minimum": True,
            }
        )
        # The expected volume follows upstream output that does not exist yet, so
        # it stays an upper bound; the confirmed minimum remains zero.
        expected = len(day_labels) if name in _DAY_SCOPED_PREVIEW_STEPS and day_labels else media_max
        # Upstream work in this run creates new items that downstream steps must
        # process even though no artifact exists for them yet.
        if name not in _DAY_SCOPED_PREVIEW_STEPS:
            expected += new_media_count
        if expected > 0:
            row.update(
                {
                    "total": expected,
                    "will_run": 0,
                    "will_skip": 0,
                    "will_run_max": expected,
                    "will_skip_min": 0,
                }
            )
        may_run.add(name)
    return may_run


def _new_upstream_item_count(reuse: _PreviewReuse, selected_steps: list[str]) -> int:
    """Count source identities that gain their first analysis in this run."""
    known_stems = {compressed.stem.split("_", 1)[-1].lower() for compressed in reuse.compressed_videos}
    for path in reuse.all_analysis_jsons:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        for value in (data.get("source_file"), data.get("source_path")):
            if value:
                known_stems.add(Path(str(value)).stem.lower())
        identity = data.get("media_identity")
        if isinstance(identity, dict) and identity.get("original_stem"):
            known_stems.add(str(identity["original_stem"]).lower())

    new_analyses = sum(
        1 for _compressed, original, _idx in reuse.analysis_items if original.stem.lower() not in known_stems
    )
    new_compress = 0
    if "compress" in selected_steps and "analyze" in selected_steps:
        new_compress = sum(
            1
            for source in reuse.available_compress_sources
            if source.stem.lower() not in known_stems and _path_key(source.resolve()) in reuse.pending_compressed_keys
        )
    return max(new_analyses, new_compress)


def _include_new_upstream_items(
    preview_steps: list[dict[str, Any]],
    *,
    new_media_count: int,
    upstream: set[str],
) -> None:
    """Add items created by same-run upstream steps to downstream media rows.

    New analyses are not on disk yet, so a step that normally reads analysis
    JSONs would otherwise report a reusable/empty row while the runtime processes
    every newly produced path. The extra items are confirmed work, not just an
    upper bound.
    """
    if new_media_count <= 0 or not upstream.intersection({"compress", "analyze"}):
        return
    for row in preview_steps:
        if row.get("name") not in {"voiceover", "label"} or row.get("disabled") or row.get("deferred"):
            continue
        total = int(row.get("total") or 0)
        will_run = int(row.get("will_run") or 0)
        will_run_max = int(row.get("will_run_max", will_run))
        row.update(
            {
                "total": total + new_media_count,
                "will_run": will_run + new_media_count,
                "will_run_max": will_run_max + new_media_count,
                "estimate_is_minimum": True,
            }
        )


def _apply_run_cascade(
    *,
    sources: dict[str, tuple[str, ...]],
    selected_steps: list[str],
    producers: set[str],
    preview_steps: list[dict[str, Any]],
) -> set[str]:
    """Mark reusable artifacts that same-run upstream work may invalidate.

    ``will_run`` stays the confirmed minimum. A cascaded row keeps its reusable
    count in ``will_skip`` as a maximum, so ``will_run_max``/``will_skip_min``
    describe the real range instead of pretending the cache is final. Only a
    selected step that may actually run propagates the risk.
    """
    rows_by_name = {str(row.get("name")): row for row in preview_steps}
    selected = set(selected_steps)
    may_run = set(producers)
    for name in PIPELINE_PREVIEW_ORDER:
        row = rows_by_name.get(name)
        if row is None:
            continue
        if row.get("deferred"):
            # Waiting rows already expose their own maximum; a cascade marker
            # would describe the same uncertainty twice.
            may_run.add(name)
            continue
        will_run = int(row.get("will_run") or 0)
        will_skip = int(row.get("will_skip") or 0)
        upstream = tuple(src for src in sources.get(name, ()) if src in selected and src in may_run)
        if upstream and will_skip > 0 and not row.get("disabled") and int(row.get("total") or 0) > 0:
            row["cascade_from"] = list(upstream)
            row["cascade_assumed"] = will_skip
            row["will_run_max"] = will_run + will_skip
            row["will_skip_min"] = 0
            row["estimate_is_minimum"] = True
        if will_run > 0 or row.get("cascade_assumed"):
            may_run.add(name)
    return may_run


def _preview_signature(preview_steps: list[dict[str, Any]]) -> tuple[Any, ...]:
    """Snapshot the fields that defer/cascade passes can change."""
    fields = (
        "total",
        "will_run",
        "will_run_max",
        "will_skip",
        "will_skip_min",
        "deferred",
        "waiting_on",
        "cascade_from",
        "cascade_assumed",
        "estimate_is_minimum",
        "warnings",
        "blocking",
        "disabled",
    )
    return tuple(
        (str(row.get("name")), tuple((field, repr(row.get(field))) for field in fields)) for row in preview_steps
    )


def _build_stage_summary(selected_steps: list[str], preview_steps: list[dict[str, Any]]) -> dict[str, Any]:
    """Project step previews into the four user-facing stages.

    The detailed step rows remain in the response for custom execution and
    compatibility. This compact projection gives the guided UI one authoritative
    status/next-action contract without making it repeat cache rules locally.

    Stage-level count fields remain additive for status decisions and older
    clients. They are not comparable across day-scoped and media-scoped steps,
    so the UI uses ``step_counts`` for presentation.
    """
    rows_by_name = {str(row.get("name")): row for row in preview_steps}
    selected = set(selected_steps)
    stages: list[dict[str, Any]] = []
    blockers: list[str] = []
    for key, stage_steps in _RUN_PREVIEW_STAGES:
        steps = [step for step in stage_steps if step in selected]
        rows = [rows_by_name[step] for step in steps if step in rows_by_name]
        required_rows = [row for row in rows if not row.get("disabled")]
        deferred_rows = [row for row in required_rows if row.get("deferred")]
        total = sum(int(row.get("total") or 0) for row in rows)
        will_run = sum(int(row.get("will_run") or 0) for row in rows)
        will_skip = sum(int(row.get("will_skip") or 0) for row in rows)
        will_run_max = sum(int(row.get("will_run_max", row.get("will_run") or 0)) for row in rows)
        will_skip_min = sum(int(row.get("will_skip_min", row.get("will_skip") or 0)) for row in rows)
        cascade_assumed = sum(int(row.get("cascade_assumed") or 0) for row in rows)
        warnings = list(dict.fromkeys(str(item) for row in rows for item in (row.get("warnings") or [])))
        # Optional steps that are disabled for this run must not block the stage:
        # they carry an explanatory warning but no work or artifact requirement.
        required_warnings = list(
            dict.fromkeys(str(item) for row in required_rows for item in (row.get("warnings") or []))
        )
        waiting_on = sorted({str(item) for row in deferred_rows for item in (row.get("waiting_on") or [])})
        known = len(rows) == len(steps)
        cascade_from = sorted({str(item) for row in required_rows for item in (row.get("cascade_from") or [])})
        reusable = bool(required_rows) and known and all(_row_is_reusable(row) for row in required_rows)
        missing_inputs = any(int(row.get("total") or 0) == 0 for row in required_rows if not row.get("deferred"))
        # A row that cannot use the requested scope blocks its stage even when a
        # sibling step can still run. Otherwise the run button would remain enabled
        # while the scoped consistency/plan work silently does nothing.
        blocked = any(row.get("blocking") for row in required_rows) or (
            will_run == 0 and (missing_inputs or (bool(required_warnings) and not reusable))
        )
        # A deferred stage is satisfied later in the same run, so it waits instead
        # of acting as a final blocker while nothing is actionable yet.
        waiting = not blocked and will_run == 0 and bool(deferred_rows)
        missing = list(required_warnings)
        if not steps:
            status = "excluded"
        elif not known:
            status = "unknown"
        elif not required_rows:
            status = "disabled"
        elif blocked:
            status = "blocked"
        elif waiting:
            status = "waiting"
        elif reusable:
            status = "reusable"
        else:
            status = "ready"
        if status in {"unknown", "blocked"}:
            blockers.extend(item for item in missing if item not in blockers)
        usage = combine_usage(rows)
        output_steps = [str(row["name"]) for row in required_rows]
        output_target = {
            "source_prep": "video",
            "ai_analysis": "texts",
            "plan_alignment": ("plan" if "plan" in steps else "voiceover" if "voiceover" in steps else "texts"),
            "voiceover_delivery": "plan" if "plan_voiceover" in steps else "video",
        }[key]
        stages.append(
            {
                "key": key,
                "steps": steps,
                "status": status,
                "total": total,
                "will_run": will_run,
                "will_run_max": will_run_max,
                "will_skip": will_skip,
                "will_skip_min": will_skip_min,
                "step_counts": [
                    {
                        "name": str(row.get("name") or ""),
                        "label": str(row.get("label") or ""),
                        "total": int(row.get("total") or 0),
                        "will_run": int(row.get("will_run") or 0),
                        "will_run_max": int(row.get("will_run_max", row.get("will_run") or 0)),
                        "will_skip": int(row.get("will_skip") or 0),
                        "will_skip_min": int(row.get("will_skip_min", row.get("will_skip") or 0)),
                        "deferred": bool(row.get("deferred")),
                        "disabled": bool(row.get("disabled")),
                        "waiting_on": [str(item) for item in (row.get("waiting_on") or [])],
                        "warnings": [str(item) for item in (row.get("warnings") or [])],
                        "blocking": bool(row.get("blocking")),
                        "cascade_from": [str(item) for item in (row.get("cascade_from") or [])],
                        "cascade_assumed": int(row.get("cascade_assumed") or 0),
                        "estimate_is_minimum": bool(row.get("estimate_is_minimum")),
                    }
                    for row in rows
                ],
                "warnings": warnings,
                "blockers": missing if status in {"unknown", "blocked"} else [],
                "estimate": usage,
                "estimate_is_minimum": bool(cascade_assumed or deferred_rows),
                "deferred": bool(deferred_rows) and len(deferred_rows) == len(required_rows),
                "waiting_on": waiting_on,
                "cascade_from": cascade_from,
                "output": {"target": output_target, "steps": output_steps} if output_steps else None,
            }
        )
    next_stage = next(
        (stage["key"] for stage in stages if stage["status"] not in {"excluded", "disabled", "reusable", "waiting"}),
        None,
    )
    return {
        "stages": stages,
        "next_stage": next_stage,
        "blockers": blockers,
        "outputs": [stage["output"] for stage in stages if stage["status"] == "reusable" and stage["output"]],
    }


@dataclass
class _PreviewReuse:
    """Reuse decisions computed once per preview request and shared by every step.

    Without this, each step re-scans artifacts, re-builds the stem map and
    re-probes media. A 600-video project then spends minutes on duplicated work;
    a single build here keeps ffprobe calls proportional to the video count.
    """

    config: AppConfig
    selected: MediaSelection | None
    selected_paths: frozenset[str] | None
    source_input_info: dict[str, Any]
    compressed_input_info: dict[str, Any]
    source_videos: list[Path]
    compressed_videos: list[Path]
    analysis_items: list[tuple[Path, Path, str]]
    analysis_jsons: list[Path]
    all_analysis_jsons: list[Path]
    index: ArtifactIndex
    stem_cache: dict[str, Path | None]
    available_compress_sources: list[Path]
    pending_compressed_keys: set[str]
    pending_transcript_stems: set[str]
    asr_ready: bool
    durations: dict[tuple[Path, Path], float] = field(default_factory=dict)
    upload_warnings: list[str] = field(default_factory=list)
    metadata_warnings: list[str] = field(default_factory=list)

    @property
    def compressed_inputs(self) -> list[Path]:
        return [compressed for compressed, _original, _idx in self.analysis_items]


def _reuse_duration(reuse: _PreviewReuse, compressed: Path, original: Path) -> float:
    key = (compressed, original)
    if key not in reuse.durations:
        reuse.durations[key] = _analysis_duration_sec(reuse.config, compressed, original)
    return reuse.durations[key]


def _build_preview_reuse(
    config: AppConfig,
    *,
    selected: MediaSelection | None,
    files: list[str] | None,
    all_source_videos: list[Path],
    all_compressed_videos: list[Path],
    source_input_info: dict[str, Any],
    compressed_input_info: dict[str, Any],
    force: bool,
) -> _PreviewReuse:
    """Collect artifacts and reuse verdicts once for all preview steps."""
    project_selection = _project_selection_stems(config)
    selected_paths = project_selection.paths if project_selection is not None else None
    stem_cache = _build_stem_to_path(config.project_dir)
    filtered_sources = _filter_stem_paths(all_source_videos, selected)
    filtered_compressed = _filter_stem_paths(all_compressed_videos, selected, artifact=True)

    # Runtime's own collector decides which compressed artifacts are analyzable;
    # preview must not count stale split files left in the output directory.
    if not config.compressed_dir.is_dir():
        items = []
    elif source_input_info.get("mode") == "file" and all_source_videos:
        items = _collect_single_file_items(all_source_videos[0], config)
    else:
        items = _collect_project_items(config, stem_cache, selected_paths, warn_missing=False)
    if files is not None and selected is not None:
        items = _filter_selected_items(items, selected)

    index = ArtifactIndex(
        output_dir=config.paths.output_dir,
        project_dir=config.project_dir or Path(),
        compressed_dir=config.compressed_dir,
        texts_dir=config.texts_dir,
        scripts_dir=config.scripts_dir,
        transcripts_dir=config.transcripts_dir,
    )
    index.build()

    # Validate every compressed sidecar once. A corrupt file becomes a warning
    # on the affected preview rows instead of an exception that 500s the API.
    metadata_warnings: list[str] = []
    if config.compressed_dir.is_dir():
        for compressed in sorted(config.compressed_dir.iterdir()):
            if compressed.is_file() and compressed.suffix.lower() in VIDEO_EXTENSIONS:
                _preview_video_meta(compressed, metadata_warnings)

    all_analysis_jsons = _analysis_jsons(config, files=files)
    # The voiceover task only sees analyses for videos still in the project.
    # Preview must use that identical list for counts and overwrite prompts.
    script_inputs = voiceover_analysis_inputs(config, files=files)
    allowed = {path.resolve() for path in script_inputs}
    analysis_jsons = [path for path in all_analysis_jsons if path.resolve() in allowed]

    available_sources = _available_compress_sources(config, filtered_sources, files)
    upload_warnings = _upload_budget_warnings(config, available_sources)
    ffprobe = ""
    existing: dict[str, list[tuple[int, Path, VideoMeta | None]]] | None = None
    try:
        ffprobe = resolve_binary(config.paths.ffprobe, "ffprobe")
        existing, _ = _scan_existing_compressed(config, ffprobe, quiet=True)
    except (OSError, RuntimeError):
        pass
    pending_compressed_keys = _pending_compressed_originals(
        config,
        available_sources,
        force=force,
        ffprobe=ffprobe,
        existing=existing,
    )

    compressed_inputs = [compressed for compressed, _original, _idx in items]
    asr_ready = True
    if config.whisper.enabled:
        try:
            asr_ready = bool(check_asr_ready(config).ready)
        except (OSError, TypeError, ValueError):
            asr_ready = False
    pending_transcripts = {
        compressed.stem for compressed in compressed_inputs if transcribe_needed(config, compressed, overwrite=force)
    }

    return _PreviewReuse(
        config=config,
        selected=selected,
        selected_paths=selected_paths,
        source_input_info=source_input_info,
        compressed_input_info=compressed_input_info,
        source_videos=filtered_sources,
        compressed_videos=filtered_compressed,
        analysis_items=items,
        analysis_jsons=analysis_jsons,
        all_analysis_jsons=all_analysis_jsons,
        index=index,
        stem_cache=stem_cache,
        available_compress_sources=available_sources,
        pending_compressed_keys=pending_compressed_keys,
        pending_transcript_stems=pending_transcripts,
        asr_ready=asr_ready,
        upload_warnings=upload_warnings,
        metadata_warnings=metadata_warnings,
    )


def build_run_preview(
    config: AppConfig,
    steps: Iterable[str],
    *,
    force: bool,
    use_transcripts: bool,
    files: list[str] | None = None,
    day_label: str = "day1",
    all_days: bool = False,
    context_override: str | None = None,
    task_prompts: dict[str, str] | None = None,
    episode_id: str | None = None,
) -> dict[str, Any]:
    config = copy.deepcopy(config)
    config.plan.use_transcripts = use_transcripts
    force = force or not config.analyze.skip_existing
    # Report rows in the order the pipeline executes so cascade review matches runtime.
    selected_steps = _ordered_steps(steps)
    if episode_id:
        from clio.episodes import EpisodeValidationError, episode_files

        try:
            members = episode_files(config, episode_id)
        except EpisodeValidationError as exc:
            return {"steps": [], "error": str(exc), "blocking": True}
        if files is not None:
            allowed = {alias.casefold() for item in members for alias in (item, Path(item).name, Path(item).stem)}
            files = [
                item
                for item in files
                if any(alias.casefold() in allowed for alias in (item, Path(item).name, Path(item).stem))
            ]
        else:
            files = members
        if not files:
            return {"steps": [], "error": f"episode {episode_id!r} has no matching selected media", "blocking": True}
        all_days = False
    selected = _selection_from_files(files) if files is not None else None
    preview_day_labels = _preview_day_labels(config, day_label, all_days)

    source_input_info, all_source_videos = _source_input_info(config)
    compressed_input_info, all_compressed_videos = _compressed_input_info(config)
    # One reuse scan for the whole request; every step below reads this snapshot.
    reuse = _build_preview_reuse(
        config,
        selected=selected,
        files=files,
        all_source_videos=all_source_videos,
        all_compressed_videos=all_compressed_videos,
        source_input_info=source_input_info,
        compressed_input_info=compressed_input_info,
        force=force,
    )
    filtered_source_videos = reuse.source_videos
    compressed_videos = reuse.compressed_videos

    input_info = compressed_input_info if _starts_from_compressed(selected_steps) else source_input_info
    input_info = {
        **input_info,
        "count": len(compressed_videos) if input_info["mode"] == "compressed" else len(filtered_source_videos),
    }

    preview_steps = [
        _step_preview(
            config,
            step,
            reuse=reuse,
            selected_steps=selected_steps,
            force=force,
            use_transcripts=use_transcripts,
            day_labels=preview_day_labels,
            files=files,
            context_override=context_override,
            task_prompts=task_prompts,
        )
        for step in selected_steps
    ]

    # A cascade can turn an initially reusable row into "may run", which can in
    # turn unlock another row that must wait on it. Iterate to a fixed point so
    # the reported status does not depend on the order of the two passes.
    input_sources = _input_sources(config, use_transcripts=use_transcripts)
    cascade_sources = _cascade_sources(config, use_transcripts=use_transcripts)
    media_max = max(len(filtered_source_videos), len(compressed_videos), len(reuse.all_analysis_jsons))
    # New media produced by this run must be part of downstream upper limits even
    # though its artifact does not exist yet (R-43). Only genuinely new sources
    # count; rerunning a stale analysis must not double-count its downstream row.
    new_media_count = _new_upstream_item_count(reuse, selected_steps)
    may_run = _steps_that_run(preview_steps)
    _include_new_upstream_items(preview_steps, new_media_count=new_media_count, upstream=set(selected_steps))
    for _ in range(len(PIPELINE_PREVIEW_ORDER) + 1):
        before = _preview_signature(preview_steps)
        may_run = _defer_same_run_inputs(
            sources=input_sources,
            selected_steps=selected_steps,
            producers=may_run,
            preview_steps=preview_steps,
            day_labels=preview_day_labels,
            media_max=media_max,
            new_media_count=new_media_count,
        )
        may_run = _apply_run_cascade(
            sources=cascade_sources,
            selected_steps=selected_steps,
            producers=may_run,
            preview_steps=preview_steps,
        )
        if _preview_signature(preview_steps) == before:
            break

    # Attach bad-sidecar warnings after cascade evaluation so they stay
    # informational (they must not turn a stage into "blocked").
    if reuse.metadata_warnings:
        for step in preview_steps:
            step["warnings"] = [*step.get("warnings", []), *reuse.metadata_warnings]

    # Surface empty selection so UI/CLI can prompt migrate / add-videos.
    # Attach once on input, not per-step, so totals.warnings stays step-scoped.
    empty_selection_note: str | None = None
    if input_info.get("mode") == "videos" and input_info.get("count", 0) == 0 and config.project_dir is not None:
        vjson = config.project_dir / "videos.json"
        empty_selection_note = (
            t("api.preview_no_videos_json") if not vjson.is_file() else t("api.preview_empty_videos_json")
        )
        input_info = {**input_info, "hint": empty_selection_note}

    totals = {
        "selected_steps": len(selected_steps),
        "will_run": sum(step["will_run"] for step in preview_steps),
        "will_skip": sum(step["will_skip"] for step in preview_steps),
        "will_run_max": sum(int(step.get("will_run_max", step["will_run"])) for step in preview_steps),
        "will_skip_min": sum(int(step.get("will_skip_min", step["will_skip"])) for step in preview_steps),
        "warnings": sum(len(step["warnings"]) for step in preview_steps),
        "deferred_steps": sum(1 for step in preview_steps if step.get("deferred")),
        "estimate_is_minimum": any(step.get("estimate_is_minimum") for step in preview_steps),
    }
    totals.update(combine_usage(preview_steps))
    result = {
        "input": input_info,
        "steps": preview_steps,
        "totals": totals,
    }
    result.update(_build_stage_summary(selected_steps, preview_steps))
    if "analyze" in selected_steps:
        result["estimate_formula"] = _analyze_cost_formula(config)
    if "plan" in selected_steps and plan_overwrite_confirmation_required(config, day_label, files):
        result["plan_overwrite"] = {"required": True, "day_label": day_label}
    overwrite_paths = artifact_overwrite_paths(
        config,
        selected_steps,
        force=force,
        use_transcripts=use_transcripts,
        files=files,
        day_label=day_label,
        all_days=all_days,
        context_override=context_override,
        task_prompts=task_prompts,
        reuse=reuse,
    )
    if overwrite_paths:
        result["artifact_overwrite"] = {
            "required": True,
            "items": [path.name for path in overwrite_paths],
        }
    legacy_audio_risk = legacy_audio_removal_risk(
        config,
        selected_steps,
        force=force,
        use_transcripts=use_transcripts,
        files=files,
        context_override=context_override,
        task_prompts=task_prompts,
        reuse=reuse,
    )
    if legacy_audio_risk is not None:
        result["legacy_audio_removal"] = legacy_audio_risk
    if "analyze" in selected_steps:
        analysis_risk = analysis_rerun_risk(
            config,
            selected_steps,
            force=force,
            use_transcripts=use_transcripts,
            files=files,
            context_override=context_override,
            task_prompts=task_prompts,
            reuse=reuse,
        )
        if analysis_risk is not None:
            result["analysis_rerun"] = analysis_risk
    # Surface the same compression-quality warning the config APIs return, so
    # the guided run can show it before any analysis work is queued.
    advice = analysis_compress_warnings(config)
    upload_warnings = reuse.upload_warnings if "compress" in selected_steps else []
    if advice:
        result["plan_advice"] = advice
    if advice or upload_warnings:
        result["warnings"] = [*advice, *upload_warnings]
    return result


ANALYSIS_RERUN_REASON_ORDER = (
    "invalid",
    "source_mismatch",
    "provider_model",
    "prompt",
    "context",
    "transcript",
    "compressed_media",
    "window",
    "legacy",
    "upstream",
    "unknown",
)


def _available_compress_sources(
    config: AppConfig,
    source_videos: list[Path],
    files: list[str] | None,
) -> list[Path]:
    """Sources the compress task would actually see for this run.

    videos.json is an allowlist, not a live scan: a baseline recorded from an
    unplugged drive stays in the file but must not create phantom pending work.
    Reuse the runtime selector so preview and compression agree on offline
    sources and on the ``files`` selection.
    """
    input_info, input_videos = _source_input_info(config)
    single_file = input_videos[0] if input_info.get("mode") == "file" and input_videos else None
    selected = _select_compress_videos(config, single_file, files)
    # Match by resolved path, not by bare stem: identical names in different
    # directories must never inherit each other's processed state (R-42).
    selected_keys = {_path_key(source.resolve()) for source in selected}
    return [source for source in source_videos if _path_key(source.resolve()) in selected_keys]


def _pending_compressed_originals(
    config: AppConfig,
    source_videos: list[Path],
    *,
    force: bool,
    files: list[str] | None = None,
    ffprobe: str = "",
    existing: dict[str, list[tuple[int, Path, VideoMeta | None]]] | None = None,
) -> set[str]:
    """Resolved source paths whose compressed output this run will rewrite.

    Keys are absolute paths (not stems) so two same-named videos in different
    directories cannot share a pending/reusable verdict (R-42).
    """
    available = _available_compress_sources(config, source_videos, files)
    keys = {_path_key(source.resolve()) for source in available}
    if force:
        return keys
    if not ffprobe or existing is None:
        try:
            ffprobe = resolve_binary(config.paths.ffprobe, "ffprobe")
            existing, _ = _scan_existing_compressed(config, ffprobe, quiet=True)
        except (OSError, RuntimeError):
            # Unverifiable output is treated as pending, matching compress preview.
            return keys
    return {
        _path_key(source.resolve())
        for source in available
        if _find_reusable(source, existing, config, ffprobe)[1] is None
    }


def _upload_budget_warnings(config: AppConfig, sources: list[Path]) -> list[str]:
    """Warn when a source's bitrate floor alone projects above the upload cap.

    The estimate reuses the same size model as compression's budget selection,
    so a long source is flagged before the user commits to a compress run.
    """
    if not sources:
        return []
    cap_mb = _resolve_upload_max_mb(config)
    try:
        ffprobe = resolve_binary(config.paths.ffprobe, "ffprobe")
    except (OSError, TypeError, ValueError):
        return []
    warnings: list[str] = []
    for source in sources:
        try:
            duration_sec = get_duration_sec(source, ffprobe)
        except (OSError, subprocess.SubprocessError, TypeError, ValueError):
            continue
        estimated_mb = estimate_analysis_upload_mb(config, duration_sec)
        if estimated_mb > cap_mb:
            warnings.append(
                t(
                    "api.preview_upload_budget_overflow",
                    {
                        "name": source.name,
                        "minutes": f"{duration_sec / 60:.1f}",
                        "size": f"{estimated_mb:.0f}",
                        "limit": f"{cap_mb:g}",
                    },
                )
            )
    return warnings


def _pending_transcript_stems(config: AppConfig, compressed_videos: list[Path], *, force: bool = False) -> set[str]:
    """Compressed stems whose transcript this run will regenerate.

    Uses the runtime cache gate (metadata, corrupt JSON and model/language
    changes) instead of mere transcript file existence (R-41).
    """
    return {
        compressed.stem for compressed in compressed_videos if transcribe_needed(config, compressed, overwrite=force)
    }


def analysis_rerun_risk(
    config: AppConfig,
    steps: Iterable[str],
    *,
    force: bool,
    use_transcripts: bool,
    files: list[str] | None,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
    reuse: _PreviewReuse | None = None,
) -> dict[str, Any] | None:
    """Explain cache-invalidated analysis reruns before a run starts."""
    if force or not config.analyze.skip_existing or "analyze" not in set(steps):
        return None

    if reuse is None:
        source_info, source_videos = _source_input_info(config)
        compressed_info, compressed_videos = _compressed_input_info(config)
        selection = _selection_from_files(files) if files is not None else None
        reuse = _build_preview_reuse(
            config,
            selected=selection,
            files=files,
            all_source_videos=source_videos,
            all_compressed_videos=compressed_videos,
            source_input_info=source_info,
            compressed_input_info=compressed_info,
            force=force,
        )
    pairs = [(compressed, original) for compressed, original, _idx in reuse.analysis_items]

    # Same-run upstream work can rewrite analysis input even when the current
    # cache would otherwise be accepted; that is not a safe "reusable" answer.
    selected_names = set(steps)
    at_risk_stems: set[str] = set()
    if "compress" in selected_names:
        at_risk_stems |= {
            compressed.stem
            for compressed, original in pairs
            if _path_key(original.resolve()) in reuse.pending_compressed_keys
        }
    if "transcribe" in selected_names and use_transcripts and config.whisper.enabled and reuse.asr_ready:
        at_risk_stems |= {
            compressed.stem for compressed, _original in pairs if compressed.stem in reuse.pending_transcript_stems
        }

    reason_counts = {reason: 0 for reason in ANALYSIS_RERUN_REASON_ORDER}
    rerun_count = 0
    for compressed, original in pairs:
        status = analysis_cache_status(
            config,
            compressed,
            original,
            compressed.stem.split("_", 1)[0],
            overwrite=False,
            context_override=context_override,
            task_prompts=task_prompts,
            duration_sec=_reuse_duration(reuse, compressed, original),
            use_transcripts=use_transcripts,
        )
        if not status.rerun_required:
            if compressed.stem in at_risk_stems:
                rerun_count += 1
                reason_counts["upstream"] = reason_counts.get("upstream", 0) + 1
            continue
        reasons = list(status.reasons)
        if status.invalid:
            reasons.append("invalid")
        if status.source_mismatch:
            reasons.append("source_mismatch")
        if not reasons:
            reasons.append("unknown")
        rerun_count += 1
        for reason in dict.fromkeys(reasons):
            reason_counts[reason] = reason_counts.get(reason, 0) + 1

    if rerun_count == 0:
        return None
    return {
        "required": True,
        "count": rerun_count,
        "reasons": [
            {"key": reason, "count": reason_counts[reason]}
            for reason in ANALYSIS_RERUN_REASON_ORDER
            if reason_counts[reason]
        ],
    }


def legacy_audio_removal_risk(
    config: AppConfig,
    steps: Iterable[str],
    *,
    force: bool,
    use_transcripts: bool,
    files: list[str] | None,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
    reuse: _PreviewReuse | None = None,
) -> dict[str, int] | None:
    """Return counts for artifacts rerun only because audio removal changed.

    This is intentionally narrower than stale-artifact detection. It identifies
    results produced by the previous ``remove_audio=false`` default which a
    current ``remove_audio=true`` configuration would silently regenerate.
    """
    selected_steps = set(steps)
    if force or not config.analyze.skip_existing or not config.compress.remove_audio:
        return None
    if not selected_steps.intersection({"analyze", "voiceover", "compress"}):
        return None

    analysis_paths = (
        _legacy_audio_analysis_paths(
            config,
            files=files,
            use_transcripts=use_transcripts,
            context_override=context_override,
            task_prompts=task_prompts,
            reuse=reuse,
        )
        if "analyze" in selected_steps
        else []
    )
    voiceover_count = (
        _legacy_audio_voiceover_count(
            config,
            analysis_paths,
            files=files,
            context_override=context_override,
            task_prompts=task_prompts,
        )
        if "analyze" in selected_steps and "voiceover" in selected_steps
        else 0
    )
    compress_count = _legacy_audio_compress_count(config, files=files) if "compress" in selected_steps else 0
    counts = {
        "analyze_count": len(analysis_paths),
        "voiceover_count": voiceover_count,
        "compress_count": compress_count,
    }
    if not any(counts.values()):
        return None
    return {"required": True, **counts}


def _legacy_audio_analysis_paths(
    config: AppConfig,
    *,
    files: list[str] | None,
    use_transcripts: bool,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
    reuse: _PreviewReuse | None = None,
) -> list[Path]:
    if not config.compressed_dir.is_dir():
        return []
    if reuse is None:
        source_info, source_videos = _source_input_info(config)
        compressed_info, compressed_videos = _compressed_input_info(config)
        selection = _selection_from_files(files) if files is not None else None
        reuse = _build_preview_reuse(
            config,
            selected=selection,
            files=files,
            all_source_videos=source_videos,
            all_compressed_videos=compressed_videos,
            source_input_info=source_info,
            compressed_input_info=compressed_info,
            force=False,
        )
    legacy_config = copy.deepcopy(config)
    legacy_config.global_cfg.compress.remove_audio = False
    risky: list[Path] = []

    for compressed, original, _idx in reuse.analysis_items:
        parts = compressed.stem.split("_", 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        duration_sec = _reuse_duration(reuse, compressed, original)
        effective_context = _effective_analysis_context(config, original, context_override)
        transcript_context = _load_transcript_context(config, compressed) if use_transcripts else ""
        multi_window = _uses_multiple_windows(compressed, duration_sec, config)
        legacy_fingerprint = _legacy_analysis_lineage_fingerprint(
            legacy_config,
            task_prompts,
            effective_context,
            transcript_context,
            multi_window=multi_window,
        )
        current_fingerprint = _legacy_analysis_lineage_fingerprint(
            config,
            task_prompts,
            effective_context,
            transcript_context,
            multi_window=multi_window,
        )
        if current_fingerprint == legacy_fingerprint:
            continue

        valid_lineages: list[object] = []
        legacy_path: Path | None = None
        rerun_would_be_skipped = False
        for candidate in sorted((config.texts_dir).glob(f"{parts[0]}_*.json")):
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError, UnicodeError):
                continue
            if not isinstance(data, dict) or data.get("source_file") != original.name:
                continue
            lineage = data.get("_lineage")
            valid_lineages.append(lineage)
            if lineage is None or lineage == current_fingerprint:
                rerun_would_be_skipped = True
            if lineage == legacy_fingerprint and legacy_path is None:
                legacy_path = candidate

        if rerun_would_be_skipped or legacy_path is None:
            continue
        if all(lineage == legacy_fingerprint for lineage in valid_lineages):
            risky.append(legacy_path)
    return risky


def _file_size(path: Path) -> int:
    try:
        return max(0, path.stat().st_size)
    except OSError:
        return 0


def _preview_video_meta(path: Path, warnings: list[str] | None = None) -> VideoMeta | None:
    """Read a compressed video's sidecar without letting one bad file abort preview.

    ``VideoMeta.read`` swallows malformed JSON, but a syntactically valid file
    with wrong value types still produces a usable-looking object. Those values
    are validated here before any step row consumes them, and the offending
    artifact gets a row-level warning instead of a 500 (R-50).
    """
    if not path.with_suffix(VMETA_EXT).is_file():
        return None
    meta = VideoMeta.read(path)
    if meta is not None:
        try:
            float(meta.source_duration_sec)
            duration = float(meta.target_duration_sec)
            if not isinstance(meta.source_path, str) or not isinstance(meta.target_path, str):
                raise ValueError("invalid sidecar path fields")
            if not isinstance(meta.compress_settings, dict):
                raise ValueError("invalid compress settings")
            meta = replace(meta, source_duration_sec=float(meta.source_duration_sec), target_duration_sec=duration)
        except (OSError, ValueError, TypeError, AttributeError):
            meta = None
    if meta is None and warnings is not None:
        warnings.append(t("api.preview_metadata_unreadable", {"name": path.name}))
    return meta


def _analysis_duration_sec(config: AppConfig, compressed: Path, original: Path) -> float:
    meta = _preview_video_meta(compressed)
    if meta is not None and meta.target_duration_sec > 0:
        return meta.target_duration_sec
    try:
        ffprobe = resolve_binary(config.paths.ffprobe, "ffprobe")
    except (OSError, TypeError, ValueError):
        return 0.0
    for candidate in (compressed, original):
        try:
            duration_sec = get_duration_sec(candidate, ffprobe)
        except (OSError, subprocess.SubprocessError, TypeError, ValueError):
            continue
        if duration_sec > 0:
            return duration_sec
    return 0.0


def _legacy_audio_voiceover_count(
    config: AppConfig,
    analysis_paths: list[Path],
    *,
    files: list[str] | None,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
) -> int:
    if not analysis_paths:
        return 0
    selected = _selection_from_files(files) if files is not None else None
    template = _load_script_template(config)
    count = 0
    for analysis_path in analysis_paths:
        if selected is not None and not _matches_selected_artifact(analysis_path, selected):
            continue
        try:
            data = json.loads(analysis_path.read_text(encoding="utf-8"))
            existing = json.loads(
                (config.scripts_dir / f"{analysis_path.stem}_voiceover.json").read_text(encoding="utf-8")
            )
        except (json.JSONDecodeError, OSError, UnicodeError):
            continue
        if not isinstance(data, dict) or not isinstance(existing, dict):
            continue
        lineage = existing.get("_lineage")
        if not isinstance(lineage, str) or not lineage:
            continue
        data["index"] = data.get("index", analysis_path.stem[:3])
        current = _voiceover_lineage_fingerprint(
            config,
            data,
            template,
            task_prompts,
            context_override,
        )
        if lineage == current:
            count += 1
    return count


def _legacy_audio_compress_count(config: AppConfig, *, files: list[str] | None) -> int:
    if not config.compressed_dir.is_dir():
        return 0
    selected = _selection_from_files(files) if files is not None else None
    _, source_videos = _source_input_info(config)
    source_videos = _filter_stem_paths(source_videos, selected)
    source_keys = {_path_key(source): source for source in source_videos}
    if not source_keys:
        return 0

    risky_sources: set[str] = set()
    for compressed in sorted(config.compressed_dir.iterdir()):
        if not compressed.is_file() or compressed.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        meta = _preview_video_meta(compressed)
        if meta is None or meta.compress_settings.get("remove_audio") is not False:
            continue
        source_key = _path_key(meta.source_path)
        if source_key in source_keys:
            risky_sources.add(source_key)
    return len(risky_sources)


def _analysis_artifact_overwrite_paths(
    config: AppConfig,
    *,
    force: bool,
    files: list[str] | None,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
    reuse: _PreviewReuse | None = None,
) -> list[Path]:
    """Return protected analysis JSON/TXT files this analyze run would replace."""
    if not config.compressed_dir.is_dir() or not config.texts_dir.is_dir():
        return []
    protected_indices = {
        candidate.stem.split("_", 1)[0]
        for candidate in config.texts_dir.glob("*.json")
        if candidate.stem.split("_", 1)[0].isdigit() and artifact_requires_overwrite_confirmation(candidate)
    }
    if not protected_indices:
        return []

    if reuse is None:
        source_info, source_videos = _source_input_info(config)
        compressed_info, compressed_videos = _compressed_input_info(config)
        selection = _selection_from_files(files) if files is not None else None
        reuse = _build_preview_reuse(
            config,
            selected=selection,
            files=files,
            all_source_videos=source_videos,
            all_compressed_videos=compressed_videos,
            source_input_info=source_info,
            compressed_input_info=compressed_info,
            force=force,
        )
    risky: list[Path] = []
    for compressed, original, idx_str in reuse.analysis_items:
        if idx_str not in protected_indices:
            continue
        risky.extend(
            analysis_artifact_overwrite_required(
                config,
                compressed,
                original,
                idx_str,
                overwrite=force,
                context_override=context_override,
                task_prompts=task_prompts,
                duration_sec=_reuse_duration(reuse, compressed, original),
            )
        )
    return risky


def artifact_overwrite_paths(
    config: AppConfig,
    steps: Iterable[str],
    *,
    force: bool,
    use_transcripts: bool,
    files: list[str] | None = None,
    day_label: str = "day1",
    all_days: bool = False,
    context_override: str | None = None,
    task_prompts: dict[str, str] | None = None,
    reuse: _PreviewReuse | None = None,
) -> list[Path]:
    """Return user-edited artifacts a run would replace."""
    selected_steps = set(steps)
    artifact_config = copy.deepcopy(config)
    artifact_config.plan.use_transcripts = use_transcripts
    day_labels = _preview_day_labels(artifact_config, day_label, all_days)
    paths: list[Path] = []
    if "analyze" in selected_steps:
        paths.extend(
            _analysis_artifact_overwrite_paths(
                artifact_config,
                force=force,
                files=files,
                context_override=context_override,
                task_prompts=task_prompts,
                reuse=reuse,
            )
        )
    if "plan" in selected_steps:
        for scoped_day in day_labels:
            if not plan_artifact_overwrite_required(
                artifact_config,
                scoped_day,
                files,
                overwrite=force,
                context_override=context_override,
                task_prompts=task_prompts,
            ):
                continue
            safe_day = plan_day_stem(scoped_day)
            paths.extend(
                path
                for path in (
                    artifact_config.plans_dir / f"{safe_day}_plan.json",
                    artifact_config.plans_dir / f"{safe_day}_plan.md",
                )
                if path.is_file()
            )
    if "voiceover" in selected_steps:
        paths.extend(
            voiceover_artifact_overwrite_required(
                artifact_config,
                files,
                overwrite=force,
                context_override=context_override,
                task_prompts=task_prompts,
            )
        )
    if "plan_voiceover" in selected_steps:
        for scoped_day in day_labels:
            paths.extend(
                plan_voiceover_artifact_overwrite_required(
                    artifact_config,
                    scoped_day,
                    overwrite=force,
                    context_override=context_override,
                    task_prompts=task_prompts,
                )
            )
    unique: dict[Path, Path] = {}
    for path in paths:
        unique.setdefault(path.resolve(), path)
    return list(unique.values())


def _starts_from_compressed(steps: list[str]) -> bool:
    return bool(steps) and steps[0] in {"analyze", "transcribe"}


def _preview_day_labels(config: AppConfig, day_label: str, all_days: bool) -> list[str]:
    if not all_days:
        return [day_label]
    return discover_day_labels(config) or [day_label]


def _source_input_info(config: AppConfig) -> tuple[dict[str, Any], list[Path]]:
    raw_project_input = getattr(config, "input", None)
    project_input = Path(raw_project_input) if raw_project_input else None
    if project_input and project_input.is_file():
        videos = [project_input] if _is_video(project_input) else []
        return {"mode": "file", "path": str(project_input), "count": len(videos)}, videos

    from clio.tasks._video_loader import source_videos

    videos = source_videos(config)
    project_dir = config.project_dir
    return {
        "mode": "videos",
        "path": str(project_dir) if project_dir else "",
        "count": len(videos),
    }, videos


def _compressed_input_info(config: AppConfig) -> tuple[dict[str, Any], list[Path]]:
    compressed_dir = config.compressed_dir
    videos = _video_files(compressed_dir, recursive=False)
    return {"mode": "compressed", "path": str(compressed_dir), "count": len(videos)}, videos


def _step_preview(
    config: AppConfig,
    step: str,
    *,
    reuse: _PreviewReuse,
    selected_steps: list[str],
    force: bool,
    use_transcripts: bool,
    day_labels: list[str],
    files: list[str] | None,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
) -> dict[str, Any]:
    if step == "compress":
        return _compress_step(config, reuse, force=force)
    if step == "analyze":
        return _analyze_step(
            config,
            reuse,
            force=force,
            use_transcripts=use_transcripts,
            context_override=context_override,
            task_prompts=task_prompts,
            selected_steps=selected_steps,
        )
    if step == "transcribe":
        if not use_transcripts or not config.whisper.enabled:
            return {**_warning_step(step, t("api.preview_transcribe_disabled")), "disabled": True}
        return _transcribe_step(config, reuse, force=force)
    if step == "consistency":
        return _consistency_step(
            config,
            reuse.all_analysis_jsons,
            day_labels=day_labels,
            force=force,
            files=files,
            context_override=context_override,
            task_prompts=task_prompts,
        )
    if step == "voiceover":
        return _voiceover_step(
            config,
            reuse.analysis_jsons,
            force=force,
            context_override=context_override,
            task_prompts=task_prompts,
        )
    if step == "plan":
        return _plan_step(
            config,
            reuse.all_analysis_jsons,
            day_labels=day_labels,
            files=files,
            force=force,
            context_override=context_override,
            task_prompts=task_prompts,
        )
    if step == "plan_voiceover":
        return _plan_voiceover_step(
            config,
            reuse.all_analysis_jsons,
            day_labels=day_labels,
            force=force,
            context_override=context_override,
            task_prompts=task_prompts,
        )
    if step == "label":
        return _label_step(config, reuse.analysis_jsons, force=force)
    return _unknown_step(step)


def _compress_step(
    config: AppConfig,
    reuse: _PreviewReuse,
    *,
    force: bool,
) -> dict[str, Any]:
    available = reuse.available_compress_sources
    available_keys = {_path_key(source.resolve()) for source in available}
    missing = [source for source in reuse.source_videos if _path_key(source.resolve()) not in available_keys]
    warnings = [t("api.preview_compress_offline_sources", {"count": len(missing)})] if missing else []
    warnings.extend(reuse.upload_warnings)
    total = len(available)

    if force:
        step = _step("compress", total=total, will_run=total, will_skip=0, warnings=warnings)
    else:
        pending = {key for key in reuse.pending_compressed_keys if key in available_keys}
        step = _step(
            "compress",
            total=total,
            will_run=len(pending),
            will_skip=total - len(pending),
            warnings=warnings,
        )

    # The guided UI pauses on a row without usable sources instead of treating
    # an offline baseline as uncancelled compression work.
    step.update(
        {
            "source_path": [str(source) for source in available],
            "missing_source_path": [str(source) for source in missing],
            "by_build_preview": True,
            **({"paused": True} if not available else {}),
        }
    )
    return step


def _analyze_step(
    config: AppConfig,
    reuse: _PreviewReuse,
    *,
    force: bool,
    use_transcripts: bool,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
    selected_steps: list[str],
) -> dict[str, Any]:
    skipped_by_runtime: dict[str, list[Path]] = {"no_duration": [], "too_long": []}
    skipped = 0
    running: list[tuple[Path, Path, float]] = []
    # A transcript regenerated in this run changes the analysis lineage even
    # though today's cached analysis still looks reusable (R-41).
    transcript_redos: set[str] = set()
    if use_transcripts and config.whisper.enabled and reuse.asr_ready and "transcribe" in selected_steps:
        transcript_redos = set(reuse.pending_transcript_stems)

    for compressed, original, _idx in reuse.analysis_items:
        duration_sec = _reuse_duration(reuse, compressed, original)
        skip_reason = analysis_skip_reason(config, compressed, duration_sec)
        if skip_reason is not None:
            skipped_by_runtime[skip_reason].append(compressed)
            continue
        if force or compressed.stem in transcript_redos:
            running.append((compressed, original, duration_sec))
            continue
        if reanalyze_if_needed(
            config,
            compressed,
            original,
            duration_sec=duration_sec,
            use_transcripts=use_transcripts,
            context_override=context_override,
            task_prompts=task_prompts,
        ):
            running.append((compressed, original, duration_sec))
        else:
            skipped += 1

    warnings: list[str] = []
    if skipped_by_runtime["no_duration"]:
        warnings.append(
            t(
                "api.preview_analyze_skipped_no_duration",
                {"count": len(skipped_by_runtime["no_duration"])},
            )
        )
    if skipped_by_runtime["too_long"]:
        warnings.append(t("api.preview_analyze_skipped_too_long", {"count": len(skipped_by_runtime["too_long"])}))
    total = len(running) + skipped
    usage = _analyze_usage(config, running)
    return _step("analyze", total=total, will_run=len(running), will_skip=skipped, warnings=warnings, usage=usage)


def _transcribe_step(
    config: AppConfig,
    reuse: _PreviewReuse,
    *,
    force: bool,
) -> dict[str, Any]:
    inputs = reuse.compressed_inputs
    total = len(inputs)
    if not reuse.asr_ready:
        return _step(
            "transcribe",
            total=total,
            will_run=0,
            will_skip=total,
            warnings=[t("api.preview_transcribe_not_ready")],
        )
    if force:
        return _step("transcribe", total=total, will_run=total, will_skip=0)

    running = sum(1 for compressed in inputs if compressed.stem in reuse.pending_transcript_stems)
    return _step("transcribe", total=total, will_run=running, will_skip=total - running)


def _consistency_step(
    config: AppConfig,
    analysis_jsons: list[Path],
    *,
    day_labels: list[str],
    force: bool,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
    files: list[str] | None,
) -> dict[str, Any]:
    if not analysis_jsons:
        return _warning_step("consistency", t("api.preview_missing_analyze_consistency"))
    available_days = discover_day_labels(config)
    running_days: list[str] = []
    blocking_warnings: list[str] = []
    applicable_days = 0
    for scoped_day in day_labels:
        out_json, out_md = entity_consistency_paths(config, scoped_day)
        clips, _, _ = _collect_plan_clips(
            config, scoped_day, files, filter_by_day=files is None, cancel_event=None, report=False
        )
        if files is None and not clips:
            scope_warning = _no_analyzed_media_for_day_message(config, scoped_day, available=available_days)
            if scope_warning is not None:
                blocking_warnings.append(scope_warning)
                continue
        # A day with no usable material is not_applicable: it must not be
        # counted in the row's total or charged as a planned call (R-49).
        applicable_days += 1
        if (
            force
            or files is not None
            or load_entity_consistency(config, scoped_day, clips, task_prompts, context_override) is None
        ):
            running_days.append(scoped_day)
    usage = estimate_usage(config, (consistency_call() for _ in running_days))
    return _step(
        "consistency",
        total=applicable_days,
        will_run=len(running_days),
        will_skip=applicable_days - len(running_days),
        warnings=blocking_warnings,
        blocking=bool(blocking_warnings),
        usage=usage,
    )


def _voiceover_step(
    config: AppConfig,
    analysis_jsons: list[Path],
    *,
    force: bool,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
) -> dict[str, Any]:
    total = len(analysis_jsons)
    if total == 0:
        return _warning_step("voiceover", t("api.preview_missing_analyze_voiceover"))
    running = []
    template = _load_script_template(config)
    for analysis_json in analysis_jsons:
        try:
            data = json.loads(analysis_json.read_text(encoding="utf-8"))
            data["index"] = data.get("index", analysis_json.stem[:3])
            lineage = _voiceover_lineage_fingerprint(config, data, template, task_prompts, context_override)
            reusable = read_reusable_artifact(
                config.scripts_dir / f"{analysis_json.stem}_voiceover.json", lineage, allow_legacy=True
            )
        except (OSError, UnicodeError, ValueError, TypeError, AttributeError):
            reusable = None
        if force or reusable is None:
            running.append(analysis_json)
    usage = estimate_usage(config, (voiceover_call(config) for _ in running))
    return _step("voiceover", total=total, will_run=len(running), will_skip=total - len(running), usage=usage)


def _plan_step(
    config: AppConfig,
    analysis_jsons: list[Path],
    *,
    day_labels: list[str],
    files: list[str] | None,
    force: bool,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
) -> dict[str, Any]:
    if not analysis_jsons:
        return _warning_step("plan", t("api.preview_missing_analyze_plan"))
    # Without an explicit file selection the requested day defines the usable
    # material, even in a single-day project: a day with no clips is not
    # applicable and must not be charged as a plan (R-49).
    filter_by_day = files is None or _resolve_filter_by_day(config, files, None)
    available_days = discover_day_labels(config)
    running_days: list[str] = []
    blocking_warnings: list[str] = []
    applicable_days = 0
    for scoped_day in day_labels:
        safe_day = plan_day_stem(scoped_day)
        plan_json = config.plans_dir / f"{safe_day}_plan.json"
        plan_md = config.plans_dir / f"{safe_day}_plan.md"
        clips, _, _ = _collect_plan_clips(
            config,
            scoped_day,
            files,
            filter_by_day=filter_by_day,
            cancel_event=None,
            report=False,
        )
        if filter_by_day and not clips:
            scope_warning = _no_analyzed_media_for_day_message(config, scoped_day, available=available_days)
            if scope_warning is not None:
                blocking_warnings.append(scope_warning)
                continue
        # No material means no plan work at all; leave the row not_applicable
        # with a zero count instead of charging a phantom day (R-49).
        applicable_days += 1
        lineage = _plan_lineage_fingerprint(
            config, clips, day_label=scoped_day, task_prompts=task_prompts, context_override=context_override
        )
        if (
            force
            or files is not None
            or not plan_md.is_file()
            or read_reusable_artifact(plan_json, lineage, allow_legacy=True) is None
        ):
            running_days.append(scoped_day)
    calls = [call for _ in running_days for call in plan_calls()]
    usage = estimate_usage(config, calls)
    return _step(
        "plan",
        total=applicable_days,
        will_run=len(running_days),
        will_skip=applicable_days - len(running_days),
        warnings=blocking_warnings,
        blocking=bool(blocking_warnings),
        usage=usage,
    )


def _plan_voiceover_step(
    config: AppConfig,
    analysis_jsons: list[Path],
    *,
    day_labels: list[str],
    force: bool,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
) -> dict[str, Any]:
    planned_labels = []
    for scoped_day in day_labels:
        safe_day = plan_day_stem(scoped_day)
        if _valid_plan_object(config.plans_dir / f"{safe_day}_plan.json"):
            planned_labels.append(scoped_day)
    if not planned_labels:
        return _warning_step("plan_voiceover", t("api.preview_missing_plan_voiceover_plan"))
    if not analysis_jsons:
        return _warning_step("plan_voiceover", t("api.preview_missing_plan_voiceover_analysis"))

    total = len(planned_labels)
    running_days: list[str] = []
    for scoped_day in planned_labels:
        safe_day = plan_day_stem(scoped_day)
        out_json = config.scripts_dir / f"{safe_day}_plan_voiceover.json"
        out_md = config.scripts_dir / f"{safe_day}_plan_voiceover.md"
        plan = json.loads((config.plans_dir / f"{safe_day}_plan.json").read_text(encoding="utf-8"))
        _, _, inputs = _load_plan_voiceover_inputs(config, plan)
        lineage = _plan_voiceover_lineage_fingerprint(
            config, plan, inputs, _load_script_template(config), task_prompts, context_override
        )
        if force or not out_md.is_file() or read_reusable_artifact(out_json, lineage) is None:
            running_days.append(scoped_day)
    planned_calls = sum(
        _plan_sequence_length(config.plans_dir / f"{plan_day_stem(scoped_day)}_plan.json")
        for scoped_day in running_days
    )
    usage = estimate_usage(config, (plan_voiceover_call(config) for _ in range(planned_calls)))
    return _step(
        "plan_voiceover",
        total=total,
        will_run=len(running_days),
        will_skip=total - len(running_days),
        usage=usage,
    )


def _label_has_compressed_input(config: AppConfig, analysis_json: Path) -> bool:
    """Mirror run_label_videos input resolution for preview counts.

    Malformed or unreadable analysis should remain runnable in the preview so the
    runtime surfaces its concrete error instead of the row being silently reusable.
    """
    try:
        data = json.loads(analysis_json.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeError):
        return True
    if not isinstance(data, dict):
        return True
    index = _label_index(data, analysis_json, config.naming.index_width)
    compressed = _find_compressed_video(config.compressed_dir, index)
    return compressed is not None and compressed.exists()


def _label_step(config: AppConfig, analysis_jsons: list[Path], *, force: bool) -> dict[str, Any]:
    total = len(analysis_jsons)
    if total == 0:
        return _warning_step("label", t("api.preview_missing_analyze_label"))
    labeled_dir = config.paths.output_dir / "labeled"

    def will_skip(analysis_json: Path) -> bool:
        if not _label_has_compressed_input(config, analysis_json):
            return True
        if force or not config.analyze.skip_existing:
            return False
        return (labeled_dir / f"{analysis_json.stem}_labeled.mp4").exists()

    skipped = sum(1 for analysis_json in analysis_jsons if will_skip(analysis_json))
    return _step("label", total=total, will_run=total - skipped, will_skip=skipped)


def _warning_step(step: str, warning: str) -> dict[str, Any]:
    return _step(step, total=0, will_run=0, will_skip=0, warnings=[warning])


def _unknown_step(step: str) -> dict[str, Any]:
    return _step(step, total=0, will_run=0, will_skip=0, warnings=[t("api.preview_unknown_step", {"step": step})])


def _step(
    name: str,
    *,
    total: int,
    will_run: int,
    will_skip: int,
    warnings: list[str] | None = None,
    usage: dict[str, Any] | None = None,
    blocking: bool = False,
) -> dict[str, Any]:
    return {
        "name": name,
        "label": _step_label(name),
        "total": total,
        "will_run": will_run,
        "will_skip": will_skip,
        "warnings": warnings or [],
        **({"blocking": True} if blocking else {}),
        **not_applicable_usage(),
        **(usage or {}),
    }


def _analysis_jsons(config: AppConfig, files: list[str] | None = None) -> list[Path]:
    # Only the configured texts directory is an input. A nested directory with
    # the same name under output is never adopted as a fallback (R-51).
    if not config.texts_dir.is_dir():
        return []
    paths = sorted(path for path in config.texts_dir.iterdir() if path.suffix.lower() == ".json")
    if not paths:
        return []
    # Re-analysis can leave two artifacts for the same source identity under
    # different numeric indexes. Preview counts and downstream rows must use
    # one current artifact per identity rather than every historical JSON.
    from clio.run_scope import resolve_run_scope

    resolved = resolve_run_scope(config, all_days=True, files=files, steps=["preview"])
    # Preview also needs selected analyses whose current compressed media is
    # missing so label/plan rows can report them as skipped instead of silently
    # dropping them. Planning scopes continue to use ``resolved.analyses``.
    return resolved.all_deduplicated_analyses


def _filter_stem_paths(paths: list[Path], selected: MediaSelection | None, *, artifact: bool = False) -> list[Path]:
    if selected is None:
        return paths
    return [path for path in paths if _matches_selected_stem(path, selected, artifact=artifact)]


def _filter_artifact_paths(paths: list[Path], selected: MediaSelection | None) -> list[Path]:
    if selected is None:
        return paths
    return [path for path in paths if _matches_selected_artifact(path, selected)]


def _video_files(path: Path, *, recursive: bool) -> list[Path]:
    if not path.is_dir():
        return []
    candidates = path.rglob("*") if recursive else path.iterdir()
    return sorted(item for item in candidates if item.is_file() and _is_video(item))


def _valid_json_file(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return False
    return True


def _valid_plan_object(path: Path) -> bool:
    try:
        return isinstance(json.loads(path.read_text(encoding="utf-8")), dict)
    except (OSError, UnicodeError, ValueError):
        return False


def _plan_sequence_length(path: Path) -> int:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return 0
    if not isinstance(data, dict) or not isinstance(data.get("sequence"), list):
        return 0
    return sum(1 for segment in data["sequence"] if isinstance(segment, dict))


def _is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTENSIONS
