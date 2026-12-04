"""Route handlers: /api/run/start, /api/rerun"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from clio._constants import VIDEO_EXTS
from clio.config import load_config
from clio.i18n import t
from clio.pipeline import (
    PIPELINE_STEPS,
    SINGLE_VIDEO_RERUN_STEPS,
    run_analyze_all,
    run_compress_all,
    run_generate_scripts,
    run_pipeline_steps,
    should_skip_transcribe,
)
from clio.progress import ProgressTracker
from clio.scope import resolve_scope
from clio.task_center.executor import TaskHandlerNotRegisteredError, project_artifact_key
from clio.task_center.manager import TaskAlreadyRunningError, TaskManager
from clio.task_center.models import TaskKind, TaskStatus
from clio.task_center.reporter import TaskCancelled, TaskProgressReporter
from clio.task_center.store import TaskQuery
from clio.tasks._video_loader import load_selected_videos
from clio.tasks.plan import plan_overwrite_confirmation_required
from clio.tasks.transcribe import find_compressed_videos_for_original, run_transcribe_one
from clio.ui.services.file_service import _find_original_for_compressed, _find_texts_dirs, _is_safe_basename
from clio.ui.services.project_service import _project_output_dir, collect_allowed_project_paths
from clio.ui.services.run_manifest import run_manifest_fingerprint
from clio.ui.services.run_preview import (
    analysis_rerun_risk,
    artifact_overwrite_paths,
    build_run_preview,
    legacy_audio_removal_risk,
)
from clio.ui.services.run_recovery import pipeline_config_fingerprint
from clio.utils import media_dependencies_for_steps, media_dependency_error, preflight_config_media_deps
from clio.vmeta import VideoMeta

if TYPE_CHECKING:
    from clio.ui.handler_protocol import HandlerProtocol


def _managed_task_manager(handler: Any) -> TaskManager | None:
    """Return the real manager on an HTTP handler; legacy test doubles return MagicMock."""
    try:
        manager = handler._get_task_manager()
    except (AttributeError, TypeError):
        return None
    return manager if isinstance(manager, TaskManager) else None


def _active_managed_run(manager: TaskManager, project_id: str):
    tasks = manager.store.list(
        TaskQuery(
            project_id=project_id,
            statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.CANCELLING),
            kinds=(TaskKind.PIPELINE, TaskKind.RERUN),
            visibility=None,
            limit=1,
        )
    )
    return tasks[0] if tasks else None


def _run_project_busy(handler: HandlerProtocol, proj_dir: Path) -> bool:
    """Check the project's artifact concurrency key before any overwrite probing.

    The project-artifact key is shared across run, plan and export tasks, so a
    cheap store lookup here prevents expensive indexing/ffprobe work in the
    request thread for a project that is already busy.
    """
    manager = _managed_task_manager(handler)
    if manager is None:
        return False
    _ensure_run_handlers(manager)
    key = project_artifact_key(
        SimpleNamespace(project_id=str(proj_dir.resolve()), project_path=None)  # type: ignore[arg-type]
    )
    if key is None:
        return False
    for task in manager.store.active_tasks():
        try:
            registration = manager.registry.require(task.kind)
        except TaskHandlerNotRegisteredError:
            continue
        if registration.key_for(task) == key:
            return True
    return False


def _ensure_run_handlers(manager: TaskManager) -> None:
    manager.ensure_registered(
        TaskKind.PIPELINE,
        _run_pipeline_task,
        concurrency_key=project_artifact_key,
        max_concurrency=1,
        cancellable=True,
        prepare_retry=_prepare_pipeline_retry,
    )
    manager.ensure_registered(
        TaskKind.RERUN,
        _run_rerun_task,
        concurrency_key=project_artifact_key,
        max_concurrency=1,
        cancellable=True,
        prepare_retry=_prepare_rerun,
    )


def _task_config(context) -> Any:
    inherited = context.input_data.get("_config")
    if inherited is not None:
        return copy.deepcopy(inherited)
    config_path = context.input_data.get("config_path") or "config.yaml"
    project_path = Path(context.task.project_path or context.input_data["project_dir"])
    cfg = load_config(config_path, project_dir=project_path)
    cfg = copy.deepcopy(cfg)
    if "use_transcripts" in context.input_data:
        cfg.plan.use_transcripts = bool(context.input_data["use_transcripts"])
    return cfg


def _prepare_pipeline_retry(task, cfg=None, *, confirm: bool = False) -> dict[str, Any]:
    """Continue validated caches, without carrying old overwrite approvals forward.

    An explicit ``confirm`` (or a ``confirm`` field carried on the retry input)
    re-validates the overwrite gates for the replayed run instead of blocking
    file-scoped plan retries forever.
    """
    data = dict(task.input_data)
    if cfg is None:
        cfg = load_config(
            data.get("config_path") or "config.yaml", project_dir=Path(task.project_path or data["project_dir"])
        )
    cfg = copy.deepcopy(cfg)
    if "use_transcripts" in data:
        cfg.plan.use_transcripts = data["use_transcripts"]
    if not data.get("run_config_fingerprint") or pipeline_config_fingerprint(cfg) != data["run_config_fingerprint"]:
        raise ValueError(t("task.resume_config_changed"))
    cfg.analyze.skip_existing = True
    # Force/overwrite is an explicit user choice: keep it for the items this
    # continuation still has to process, so a stale artifact cannot make an
    # unfinished item look complete. Approvals are never carried forward.
    force = bool(data.get("overwrite", False))
    confirmed = bool(confirm) or bool(data.get("confirm", False))
    for key in (
        "confirm_plan_overwrite",
        "confirm_artifact_overwrite",
        "confirm_legacy_audio_removal",
        "confirm_analysis_rerun",
    ):
        data[key] = confirmed
    data["overwrite"] = force
    data["resume"] = True
    options = _RunStartOptions(
        proj_dir=Path(task.project_path or data["project_dir"]),
        config_path=None,
        cfg=cfg,
        day_label=data.get("day_label", "day1"),
        steps=data.get("steps"),
        files_list=data.get("files"),
        all_days=bool(data.get("all_days")),
        overwrite=force,
        confirm_plan_overwrite=confirmed,
        confirm_artifact_overwrite=confirmed,
        confirm_legacy_audio_removal=confirmed,
        confirm_analysis_rerun=confirmed,
        context_override=None,
        task_prompts=None,
        episode_id=data.get("episode_id"),
        scope_kind=data.get("scope_kind"),
        scope_id=data.get("scope_id"),
    )
    error = _run_start_confirmation_error(options)
    if error:
        raise ValueError(t("task.resume_confirmation_required"))
    preflight = preflight_config_media_deps(cfg, required=media_dependencies_for_steps(options.steps))
    if not preflight["ok"]:
        raise ValueError(str(media_dependency_error(preflight)["error"]))
    return data


def _prepare_rerun(task, cfg=None) -> dict[str, Any]:
    """Revalidate a single-video rerun's overwrite approval before replaying it.

    A retry must not reuse the confirmation given for an earlier failure: the
    user may have edited the artifact in between. The approval is cleared and
    the same overwrite scan used by submission runs again.
    """
    data = dict(task.input_data)
    data["confirm_artifact_overwrite"] = False
    proj_dir = Path(task.project_path or data["project_dir"])
    if cfg is None:
        cfg = load_config(data.get("config_path") or "config.yaml", project_dir=proj_dir)
    cfg = copy.deepcopy(cfg)
    original_raw = str(data.get("original_video") or "")
    if not original_raw:
        raise ValueError(f"original video not found: {data.get('video_basename', '')}")
    options = _RerunOptions(
        proj_dir=proj_dir,
        cfg=cfg,
        config_path=Path(data["config_path"]) if data.get("config_path") else None,
        proj_out=_project_output_dir(proj_dir),
        video_basename=str(data.get("video_basename") or ""),
        task=str(data.get("task") or ""),
        source_view="compressed",
        index_value=None,
        abspath_raw=original_raw,
        confirm_artifact_overwrite=False,
    )
    confirmation = _rerun_artifact_confirmation(options, Path(original_raw))
    if confirmation is not None:
        payload, _status = confirmation
        raise ValueError(str(payload["error"]))
    data["rerun_confirmation_checked"] = True
    return data


def _run_pipeline_task(context) -> dict[str, Any]:
    cfg = _task_config(context)
    input_data = context.input_data
    if input_data.get("resume"):
        # Revalidate under task ownership as files/config may change after retry submission.
        _prepare_pipeline_retry(context.task, cfg)
        cfg.analyze.skip_existing = True
    legacy = ProgressTracker(cfg.paths.output_dir)
    tracker = TaskProgressReporter(context.reporter, legacy)
    try:
        result = run_pipeline_steps(
            cfg,
            input_data.get("day_label", "day1"),
            input_data.get("steps"),
            tracker=tracker,
            cancel_event=context.cancel_event,
            files=input_data.get("files"),
            all_days=bool(input_data.get("all_days", False)),
            overwrite=bool(input_data.get("overwrite", False)),
            confirm_plan_overwrite=bool(input_data.get("confirm_plan_overwrite", False)),
            confirm_artifact_overwrite=bool(input_data.get("confirm_artifact_overwrite", False)),
            context_override=input_data.get("context_override"),
            task_prompts=input_data.get("task_prompts"),
            strict=True,
            episode_id=input_data.get("episode_id"),
            scope_kind=input_data.get("scope_kind"),
            scope_id=input_data.get("scope_id"),
        )
    except TaskCancelled:
        tracker.cancelled(t("task.cancelled"))
        raise
    except Exception as e:
        cancel_event = getattr(context, "cancel_event", None)
        if cancel_event is not None and cancel_event.is_set():
            tracker.cancelled(t("task.cancelled"))
        else:
            tracker.error(f"pipeline failed: {e}")
        raise
    if input_data.get("resume") and isinstance(result, dict):
        result = {**result, "incremental_rerun": True}
    return result


def _run_rerun_task(context) -> dict[str, Any]:
    input_data = context.input_data
    cfg = _task_config(context)
    cfg.analyze.skip_existing = False
    if input_data.get("rerun_confirmation_checked"):
        # A retry approval was checked when submitted; recheck under task
        # ownership in case the artifact changed before execution began.
        _prepare_rerun(context.task, cfg)
    confirm_artifact_overwrite = bool(input_data.get("confirm_artifact_overwrite", False))
    video_basename = str(input_data["video_basename"])
    task_name = str(input_data["task"])
    original_video = Path(input_data["original_video"])
    texts_raw = input_data.get("texts_json")
    texts_json = Path(texts_raw) if texts_raw else None
    legacy = ProgressTracker(cfg.paths.output_dir, rerun=True, rerun_video=video_basename)
    tracker = TaskProgressReporter(context.reporter, legacy)

    def _log(message: str) -> None:
        print(f"  [rerun] {message}")
        tracker.log(message)

    def _run_voiceover_step() -> Any:
        return run_generate_scripts(
            cfg,
            tracker=tracker,
            single_file=texts_json,
            cancel_event=context.cancel_event,
            confirm_artifact_overwrite=confirm_artifact_overwrite,
        )

    def _run_transcribe_step() -> Any:
        # R-15: transcribe the numbered compressed artifacts so the updated
        # transcript is the one analysis consumers actually read.
        targets = find_compressed_videos_for_original(cfg, original_video) or [original_video]
        last_result: Any = None
        for target in targets:
            result = run_transcribe_one(
                cfg,
                target,
                cancel_event=context.cancel_event,
                progress_callback=lambda pct: tracker.update(
                    phase="transcribe",
                    current=pct,
                    total=100,
                    message=t("task.transcribing", {"video": video_basename, "pct": pct}),
                ),
            )
            if "error" in result:
                raise RuntimeError(result["error"])
            last_result = result
        return last_result

    def _run_analyze_step() -> Any:
        return run_analyze_all(
            cfg,
            tracker=tracker,
            single_file=original_video,
            cancel_event=context.cancel_event,
            confirm_artifact_overwrite=confirm_artifact_overwrite,
            use_transcripts=bool(input_data.get("use_transcripts", cfg.plan.use_transcripts)),
            strict=True,
        )

    step_runners = {
        "compress": lambda: run_compress_all(
            cfg,
            tracker=tracker,
            single_file=original_video,
            cancel_event=context.cancel_event,
            overwrite=True,
        ),
        "transcribe": _run_transcribe_step,
        "analyze": _run_analyze_step,
        "voiceover": _run_voiceover_step,
    }
    step_labels = {
        "compress": t("task.step.compress"),
        "transcribe": t("run.step.transcribe.label"),
        "analyze": t("task.step.analyze"),
        "voiceover": t("task.step.voiceover"),
    }

    try:
        _log(f"▶ Starting rerun {task_name} — {video_basename}")
        for step_name in SINGLE_VIDEO_RERUN_STEPS:
            if task_name not in (step_name, "all"):
                continue
            # R-18: reuse the main pipeline's runtime skip decision.
            if step_name == "transcribe" and should_skip_transcribe(cfg):
                _log(f"✓ {step_labels[step_name]} skipped")
                continue
            context.reporter.raise_if_cancelled()
            step_label = step_labels[step_name]
            _log(f"Step: {step_label}...")
            step_result = step_runners[step_name]()
            if task_name == "all" and step_name == "analyze":
                texts_json = next(
                    (
                        Path(record.text_path).with_suffix(".json")
                        for record in (step_result or [])
                        if getattr(record, "text_path", None) is not None
                    ),
                    None,
                )
                if texts_json is None:
                    raise RuntimeError(f"no analysis result found for {video_basename}")
            _log(f"✓ {step_label} complete")
        context.reporter.raise_if_cancelled()
        tracker.done(f"{task_name} → {video_basename} complete")
    except TaskCancelled:
        tracker.cancelled(t("task.cancelled"))
        raise
    except Exception as e:
        cancel_event = getattr(context, "cancel_event", None)
        if cancel_event is not None and cancel_event.is_set():
            tracker.cancelled(t("task.cancelled"))
        else:
            tracker.error(f"rerun failed: {e}")
        raise
    return {"task": task_name, "video": video_basename}


def _resolve_run_project_dir(
    proj_dir: Path,
    project_dir_raw: object,
    *,
    allowed_paths: set[str] | None = None,
) -> tuple[Path, str | None]:
    """Resolve the single final project dir a run targets (P1-P31).

    A body-level ``project_dir`` (legacy ``input_dir``) overrides the
    query-resolved *proj_dir*; the final dir alone must feed config, output,
    state, lock and tasks so they cannot split. When *allowed_paths* is set,
    the override must be in that registry/serve allowlist (R-033a).
    """
    if project_dir_raw is None:
        return proj_dir, None
    if not isinstance(project_dir_raw, str):
        return proj_dir, "project_dir must be a string"
    project_dir_raw = project_dir_raw.strip()
    if not project_dir_raw:
        return proj_dir, None
    project_dir = Path(project_dir_raw).expanduser()
    resolved = project_dir.resolve()
    # Check the allowlist before touching the filesystem: a rejected path must
    # not reveal whether it exists, so both failures share one status/message.
    if allowed_paths is not None and str(resolved) not in allowed_paths:
        return proj_dir, "project_dir not found or not allowed"
    if not project_dir.is_dir():
        return proj_dir, "project_dir not found or not allowed"
    return resolved, None


def _apply_run_project_dir_override(
    cfg,
    project_dir_raw: str | None,
    *,
    allowed_paths: set[str] | None = None,
) -> tuple[Any, str | None]:
    """Backward-compatible config-copy override (legacy callers/tests).

    Prefer ``_resolve_run_project_dir`` + reloading the config for the final
    dir; this helper only swaps ``_project_dir`` on a deep copy of *cfg*.
    """
    base = getattr(cfg, "_project_dir", None) or getattr(cfg, "project_dir", None) or Path()
    resolved, error = _resolve_run_project_dir(base, project_dir_raw, allowed_paths=allowed_paths)
    if error is not None or resolved == base:
        return cfg, error
    run_cfg = copy.deepcopy(cfg)
    run_cfg._project_dir = resolved
    return run_cfg, None


# Backward-compatible alias used by tests
def _apply_run_input_dir_override(
    cfg, input_dir_raw: str | None, *, allowed_paths: set[str] | None = None
) -> tuple[Any, str | None]:
    return _apply_run_project_dir_override(cfg, input_dir_raw, allowed_paths=allowed_paths)


def _resolve_found_original(orig: str | None, proj_dir: Path) -> Path | None:
    """Turn _find_original_for_compressed result (abs path or basename) into a Path."""
    if not orig:
        return None
    p = Path(orig)
    if p.is_file():
        return p.resolve()
    if not p.is_absolute():
        cand = (proj_dir / p).resolve()
        if cand.is_file():
            return cand
    # Match by basename against videos.json
    name = p.name
    for sel in load_selected_videos(proj_dir):
        if sel.name == name and sel.is_file():
            return sel.resolve()
    return None


def _is_safe_video_reference(value: str) -> bool:
    """Allow a plain filename or a safe project-relative path (nested originals)."""
    if not value or value.startswith(("/", "\\")) or Path(value).is_absolute() or Path(value).drive:
        return False
    parts = [part for part in value.replace("\\", "/").split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return False
    return all(_is_safe_basename(part) for part in parts)


@dataclass
class _RunStartOptions:
    proj_dir: Path
    config_path: Path | None
    cfg: Any
    day_label: str
    steps: list[str] | None
    files_list: list[str] | None
    all_days: bool
    overwrite: bool
    confirm_plan_overwrite: bool
    confirm_artifact_overwrite: bool
    confirm_legacy_audio_removal: bool
    confirm_analysis_rerun: bool
    context_override: str | None
    task_prompts: dict[str, str] | None
    episode_id: str | None = None
    scope_kind: str | None = None
    scope_id: str | None = None
    manifest_fingerprint: str | None = None

    @property
    def selected_steps(self) -> list[str]:
        return self.steps if self.steps is not None else list(PIPELINE_STEPS)

    @property
    def retryable(self) -> bool:
        """R-14: file-scoped plan runs need a fresh confirmation on replay.

        Marking them non-retryable keeps the task API and the UI retry button
        consistent instead of accepting a retry that is rejected forever by
        the restored overwrite gate.
        """
        if self.context_override or self.task_prompts:
            return False
        return not (self.files_list is not None and "plan" in self.selected_steps)


def _bool_field(obj: dict[str, Any], key: str, default: bool = False) -> tuple[bool | None, str | None]:
    value = obj.get(key, default)
    if not isinstance(value, bool):
        return None, f"{key} must be a boolean"
    return value, None


def _validate_run_steps(steps: Any) -> tuple[list[str] | None, str | None]:
    if steps is None:
        return None, None
    if not isinstance(steps, list):
        return None, "steps must be a list"
    if not steps:
        return None, t("run.need_steps")
    if not all(isinstance(step, str) for step in steps):
        return None, "steps items must be strings"
    unknown = sorted(set(steps) - set(PIPELINE_STEPS))
    if unknown:
        return None, f"unknown pipeline step(s): {', '.join(unknown)}"
    return steps, None


def _validate_run_files(files_list: Any) -> tuple[list[str] | None, str | None]:
    if files_list is None:
        return None, None
    if not isinstance(files_list, list):
        return None, "files must be a list of video names"
    if not all(isinstance(item, str) for item in files_list):
        return None, "files items must be strings"
    if not files_list:
        return None, "files must not be empty"
    return files_list, None


def _validate_context_override(value: Any) -> tuple[str | None, str | None]:
    if value is not None and not isinstance(value, str):
        return None, "context_override must be a string"
    if isinstance(value, str) and len(value) > 100_000:
        return None, "context_override is too large"
    return value or None, None


def _validate_task_prompts(value: Any) -> tuple[dict[str, str] | None, str | None]:
    if value is not None and (
        not isinstance(value, dict)
        or not all(isinstance(key, str) and isinstance(item, str) for key, item in value.items())
    ):
        return None, "task_prompts must be an object of strings"
    prompts = value or None
    if prompts and (len(prompts) > 20 or any(len(item) > 100_000 for item in prompts.values())):
        return None, "task_prompts is too large"
    return prompts, None


def _resolve_run_start_project(
    handler: HandlerProtocol,
    qs: dict[str, Any],
    obj: dict[str, Any],
) -> tuple[Path | None, Path | None, Any | None, str | None]:
    proj_dir = handler._resolve_project_dir(qs)
    config_path = getattr(handler, "config_path", None)
    if not isinstance(config_path, Path):
        config_path = None
    allowed = collect_allowed_project_paths(proj_dir, config_path)
    proj_dir, cfg_error = _resolve_run_project_dir(
        proj_dir,
        obj.get("project_dir") if obj.get("project_dir") is not None else obj.get("input_dir"),
        allowed_paths=allowed,
    )
    if cfg_error:
        return None, config_path, None, cfg_error
    cfg = copy.deepcopy(handler._get_config(proj_dir))
    return proj_dir, config_path, cfg, None


def _parse_run_start_options(
    handler: HandlerProtocol,
    qs: dict[str, Any],
    obj: dict[str, Any],
) -> _RunStartOptions | None:
    day_label = obj.get("day_label", "day1")
    if not isinstance(day_label, str) or not _is_safe_basename(day_label):
        handler._send_json({"ok": False, "error": "invalid day_label"}, 400)
        return None
    episode_id = obj.get("episode_id")
    if episode_id is not None and (not isinstance(episode_id, str) or not _is_safe_basename(episode_id)):
        handler._send_json({"ok": False, "error": "invalid episode_id"}, 400)
        return None
    proj_dir, config_path, cfg, cfg_error = _resolve_run_start_project(handler, qs, obj)
    if cfg_error or proj_dir is None or cfg is None:
        handler._send_json({"ok": False, "error": cfg_error}, 400)
        return None
    if "use_transcripts" in obj:
        if not isinstance(obj["use_transcripts"], bool):
            handler._send_json({"ok": False, "error": "use_transcripts must be a boolean"}, 400)
            return None
        cfg.plan.use_transcripts = obj["use_transcripts"]
    steps, error = _validate_run_steps(obj.get("steps"))
    if error:
        handler._send_json({"ok": False, "error": error}, 400)
        return None
    files_list, error = _validate_run_files(obj.get("files"))
    if error:
        handler._send_json({"ok": False, "error": error}, 400)
        return None
    all_days, error = _bool_field(obj, "all_days")
    if error:
        handler._send_json({"ok": False, "error": error}, 400)
        return None
    scope_kind = obj.get("scope_kind")
    scope_id = obj.get("scope_id")
    if scope_kind is not None and scope_kind not in {"capture_day", "episode", "selection", "all_days"}:
        handler._send_json({"ok": False, "error": "invalid scope_kind"}, 400)
        return None
    if scope_id is not None and (not isinstance(scope_id, str) or not _is_safe_basename(scope_id)):
        handler._send_json({"ok": False, "error": "invalid scope_id"}, 400)
        return None
    if episode_id:
        scope_kind = "episode"
        scope_id = episode_id
    try:
        scope = resolve_scope(
            cfg,
            kind=scope_kind,
            scope_id=scope_id,
            day_label=day_label,
            files=files_list,
            all_days=bool(all_days),
        )
    except ValueError as exc:
        handler._send_json({"ok": False, "error": str(exc)}, 400)
        return None
    day_label = scope.day_label
    files_list = list(scope.files) if scope.files is not None else None
    all_days = scope.all_days
    if scope.kind == "episode":
        episode_id = scope.scope_id
    overwrite, error = _bool_field(obj, "overwrite")
    if error:
        handler._send_json({"ok": False, "error": error}, 400)
        return None
    confirm_plan_overwrite, error = _bool_field(obj, "confirm_plan_overwrite")
    if error:
        handler._send_json({"ok": False, "error": error}, 400)
        return None
    confirm_artifact_overwrite, error = _bool_field(obj, "confirm_artifact_overwrite")
    if error:
        handler._send_json({"ok": False, "error": error}, 400)
        return None
    confirm_legacy_audio_removal, error = _bool_field(obj, "confirm_legacy_audio_removal")
    if error:
        handler._send_json({"ok": False, "error": error}, 400)
        return None
    confirm_analysis_rerun, error = _bool_field(obj, "confirm_analysis_rerun")
    if error:
        handler._send_json({"ok": False, "error": error}, 400)
        return None
    context_override, error = _validate_context_override(obj.get("context_override"))
    if error:
        handler._send_json({"ok": False, "error": error}, 400)
        return None
    task_prompts, error = _validate_task_prompts(obj.get("task_prompts"))
    if error:
        handler._send_json({"ok": False, "error": error}, 400)
        return None
    manifest_fingerprint = obj.get("manifest_fingerprint")
    if manifest_fingerprint is not None and (
        not isinstance(manifest_fingerprint, str) or len(manifest_fingerprint) != 64
    ):
        handler._send_json({"ok": False, "error": "manifest_fingerprint must be a sha256 digest"}, 400)
        return None
    return _RunStartOptions(
        proj_dir=proj_dir,
        config_path=config_path,
        cfg=cfg,
        day_label=day_label,
        episode_id=episode_id,
        steps=steps,
        files_list=files_list,
        all_days=bool(all_days),
        overwrite=bool(overwrite),
        confirm_plan_overwrite=bool(confirm_plan_overwrite),
        confirm_artifact_overwrite=bool(confirm_artifact_overwrite),
        confirm_legacy_audio_removal=bool(confirm_legacy_audio_removal),
        confirm_analysis_rerun=bool(confirm_analysis_rerun),
        context_override=context_override,
        task_prompts=task_prompts,
        scope_kind=scope.kind,
        scope_id=scope.scope_id,
        manifest_fingerprint=manifest_fingerprint,
    )


def _run_start_confirmation_error(options: _RunStartOptions) -> tuple[dict[str, Any], int] | None:
    cfg = options.cfg
    selected_steps = options.selected_steps
    if (
        "plan" in selected_steps
        and not options.confirm_plan_overwrite
        and plan_overwrite_confirmation_required(cfg, options.day_label, options.files_list)
    ):
        return (
            {
                "ok": False,
                "code": "plan_overwrite_confirmation_required",
                "error": t("task.plan.overwrite_confirmation_required", {"day": options.day_label}),
                "day_label": options.day_label,
            },
            409,
        )
    artifact_paths = artifact_overwrite_paths(
        cfg,
        selected_steps,
        force=options.overwrite,
        use_transcripts=cfg.plan.use_transcripts,
        files=options.files_list,
        day_label=options.day_label,
        all_days=options.all_days,
        context_override=options.context_override,
        task_prompts=options.task_prompts,
    )
    if artifact_paths and not options.confirm_artifact_overwrite:
        items = [path.name for path in artifact_paths]
        return (
            {
                "ok": False,
                "code": "artifact_overwrite_confirmation_required",
                "error": t("task.artifact.overwrite_confirmation_required", {"items": ", ".join(items)}),
                "items": items,
            },
            409,
        )
    legacy_audio_risk = legacy_audio_removal_risk(
        cfg,
        selected_steps,
        force=options.overwrite,
        use_transcripts=cfg.plan.use_transcripts,
        files=options.files_list,
        context_override=options.context_override,
        task_prompts=options.task_prompts,
    )
    if legacy_audio_risk is not None and not options.confirm_legacy_audio_removal:
        return (
            {
                "ok": False,
                "code": "legacy_audio_removal_confirmation_required",
                "error": t(
                    "task.legacy_audio_removal.confirmation_required",
                    {
                        "analyze_count": legacy_audio_risk["analyze_count"],
                        "voiceover_count": legacy_audio_risk["voiceover_count"],
                        "compress_count": legacy_audio_risk["compress_count"],
                    },
                ),
                "legacy_audio_removal": legacy_audio_risk,
            },
            409,
        )
    analysis_risk = analysis_rerun_risk(
        cfg,
        selected_steps,
        force=options.overwrite,
        use_transcripts=cfg.plan.use_transcripts,
        files=options.files_list,
        context_override=options.context_override,
        task_prompts=options.task_prompts,
    )
    if analysis_risk is not None and not options.confirm_analysis_rerun:
        return (
            {
                "ok": False,
                "code": "analysis_rerun_confirmation_required",
                "error": t("task.analysis_rerun.confirmation_required", {"count": analysis_risk["count"]}),
                "analysis_rerun": analysis_risk,
            },
            409,
        )
    return None


def _submit_run_start(handler: HandlerProtocol, options: _RunStartOptions) -> None:
    current_manifest = run_manifest_fingerprint(
        options.cfg,
        steps=options.selected_steps,
        day_label=options.day_label,
        all_days=options.all_days,
        files=options.files_list,
        episode_id=options.episode_id,
        scope_kind=options.scope_kind,
        scope_id=options.scope_id,
        use_transcripts=options.cfg.plan.use_transcripts,
    )
    if options.manifest_fingerprint is not None and options.manifest_fingerprint != current_manifest:
        handler._send_json(
            {
                "ok": False,
                "code": "run_manifest_changed",
                "error": t("task.run_manifest_changed"),
                "manifest_fingerprint": current_manifest,
            },
            409,
        )
        return
    preflight = preflight_config_media_deps(
        options.cfg,
        required=media_dependencies_for_steps(options.steps),
    )
    if not preflight["ok"]:
        handler._send_json(media_dependency_error(preflight), 424)
        return
    manager = _managed_task_manager(handler)
    if manager is None:
        handler._send_json({"ok": False, "error": "task center unavailable"}, 500)
        return
    _ensure_run_handlers(manager)
    project_id = str(options.proj_dir.resolve())
    if _active_managed_run(manager, project_id) is not None:
        handler._send_json({"ok": False, "error": t("task.project_busy")}, 409)
        return
    input_data = {
        "config_path": str(options.config_path) if options.config_path is not None else None,
        "project_dir": project_id,
        "day_label": options.day_label,
        "episode_id": options.episode_id,
        "scope_kind": options.scope_kind,
        "scope_id": options.scope_id,
        "steps": options.steps,
        "files": options.files_list,
        "all_days": options.all_days,
        "overwrite": options.overwrite,
        "confirm_plan_overwrite": options.confirm_plan_overwrite,
        "confirm_artifact_overwrite": options.confirm_artifact_overwrite,
        "confirm_legacy_audio_removal": options.confirm_legacy_audio_removal,
        "confirm_analysis_rerun": options.confirm_analysis_rerun,
        "use_transcripts": options.cfg.plan.use_transcripts,
        "run_config_fingerprint": pipeline_config_fingerprint(options.cfg),
        "manifest_fingerprint": current_manifest,
    }
    retryable = options.retryable
    input_summary = {
        "steps": options.selected_steps,
        "file_count": len(options.files_list) if options.files_list is not None else None,
        "day_label": options.day_label,
        "episode_id": options.episode_id,
        "scope_kind": options.scope_kind,
        "scope_id": options.scope_id,
        "all_days": options.all_days,
        "retryable": retryable,
    }
    if not retryable:
        input_summary["retry_blocked_reason"] = t("task.retry_blocked")
    try:
        task = manager.submit(
            TaskKind.PIPELINE,
            t("task.pipeline_title"),
            project_id=project_id,
            project_name=options.proj_dir.name,
            project_path=project_id,
            input_data=input_data,
            private_input_data={
                "_config": options.cfg,
                "context_override": options.context_override,
                "task_prompts": options.task_prompts,
            },
            input_summary=input_summary,
            reject_if_active=True,
        )
    except TaskAlreadyRunningError:
        handler._send_json({"ok": False, "error": t("task.project_busy")}, 409)
        return
    label = "+".join(options.steps) if options.steps else "all"
    handler._send_json(
        {
            "ok": True,
            "message": f"pipeline started ({label})",
            "task_id": task.id,
            "task": task.to_dict(),
        }
    )


def handle_post_run_start(handler: HandlerProtocol, qs: dict[str, Any], obj: dict) -> None:
    """Handle POST /api/run/start."""
    options = _parse_run_start_options(handler, qs, obj)
    if options is None:
        return
    # R-23: reject a busy project before the artifact probes below (indexing,
    # batch ffprobe) do any work in the request thread.
    if _run_project_busy(handler, options.proj_dir):
        handler._send_json({"ok": False, "error": t("task.project_busy")}, 409)
        return
    confirmation_error = _run_start_confirmation_error(options)
    if confirmation_error is not None:
        payload, status = confirmation_error
        handler._send_json(payload, status)
        return
    _submit_run_start(handler, options)


def handle_post_run_preview(handler: HandlerProtocol, qs: dict[str, Any], obj: dict) -> None:
    """Handle POST /api/run/preview."""
    # R-25: share validation/defaults with /api/run/start so the preview can
    # never describe a run the start endpoint would reject (or vice versa).
    options = _parse_run_start_options(handler, qs, obj)
    if options is None:
        return
    preview = build_run_preview(
        options.cfg,
        options.steps or [],
        force=options.overwrite,
        use_transcripts=options.cfg.plan.use_transcripts,
        files=options.files_list,
        day_label=options.day_label,
        all_days=options.all_days,
        **({"episode_id": options.episode_id} if options.episode_id else {}),
        context_override=options.context_override,
        task_prompts=options.task_prompts,
    )
    if isinstance(preview, dict):
        preview["manifest_fingerprint"] = run_manifest_fingerprint(
            options.cfg,
            steps=options.selected_steps,
            day_label=options.day_label,
            all_days=options.all_days,
            files=options.files_list,
            episode_id=options.episode_id,
            scope_kind=options.scope_kind,
            scope_id=options.scope_id,
            use_transcripts=options.cfg.plan.use_transcripts,
        )
        preview["preflight"] = preflight_config_media_deps(
            options.cfg,
            required=media_dependencies_for_steps(options.steps),
        )
    handler._send_json({"ok": True, "preview": preview})


@dataclass
class _RerunOptions:
    proj_dir: Path
    cfg: Any
    config_path: Path | None
    proj_out: Path
    video_basename: str
    task: str
    source_view: str
    index_value: str | None
    abspath_raw: str
    confirm_artifact_overwrite: bool
    use_transcripts: bool = True

    @property
    def stem(self) -> str:
        return Path(self.video_basename).stem


def _parse_rerun_options(handler: HandlerProtocol, qs: dict[str, Any], obj: dict) -> _RerunOptions | None:
    proj_dir = handler._resolve_project_dir(qs)
    cfg = handler._get_config(proj_dir)
    config_path = getattr(handler, "config_path", None)
    if not isinstance(config_path, Path):
        config_path = None
    proj_out = _project_output_dir(proj_dir)

    video_value = obj.get("video")
    task_value = obj.get("task")
    if not isinstance(video_value, str) or not isinstance(task_value, str):
        handler._send_json({"ok": False, "error": "invalid video filename"}, 400)
        return None
    video_basename = video_value.strip()
    task = task_value.strip()
    if not video_basename or not _is_safe_video_reference(video_basename):
        handler._send_json({"ok": False, "error": "invalid video filename"}, 400)
        return None
    if task not in ("compress", "analyze", "texts", "voiceover", "transcribe", "all"):
        handler._send_json(
            {
                "ok": False,
                "error": "requires video (filename) and task (compress|analyze|texts|voiceover|transcribe|all)",
            },
            400,
        )
        return None
    if task == "texts":
        task = "analyze"

    source_view = obj.get("source", "compressed")
    if source_view not in ("compressed", "original"):
        handler._send_json({"ok": False, "error": "source must be compressed or original"}, 400)
        return None
    index_value = obj.get("index")
    if index_value is not None and not isinstance(index_value, str):
        handler._send_json({"ok": False, "error": "index must be a string"}, 400)
        return None
    abspath_value = obj.get("abspath")
    if abspath_value is not None and not isinstance(abspath_value, str):
        handler._send_json({"ok": False, "error": "abspath must be a string"}, 400)
        return None
    confirm_artifact_overwrite = obj.get("confirm_artifact_overwrite", False)
    if not isinstance(confirm_artifact_overwrite, bool):
        handler._send_json({"ok": False, "error": "confirm_artifact_overwrite must be a boolean"}, 400)
        return None
    use_transcripts = obj.get("use_transcripts", True)
    if not isinstance(use_transcripts, bool):
        handler._send_json({"ok": False, "error": "use_transcripts must be a boolean"}, 400)
        return None
    abspath_raw = (abspath_value or "").strip()
    if abspath_raw and _resolve_rerun_abspath(proj_dir, abspath_raw, cfg) is None:
        handler._send_json({"ok": False, "error": "abspath must reference a selected original video"}, 400)
        return None
    return _RerunOptions(
        proj_dir=proj_dir,
        cfg=cfg,
        config_path=config_path,
        proj_out=proj_out,
        video_basename=video_basename,
        task=task,
        source_view=source_view,
        index_value=index_value,
        abspath_raw=abspath_raw,
        confirm_artifact_overwrite=confirm_artifact_overwrite,
        use_transcripts=use_transcripts,
    )


def _rerun_abspath_output_roots(proj_dir: Path, cfg: Any) -> list[Path]:
    roots = [_project_output_dir(proj_dir)]
    compressed_dir = getattr(cfg, "compressed_dir", None)
    if compressed_dir:
        roots.append(Path(compressed_dir))
    return [root.resolve() for root in roots]


def _resolve_rerun_abspath(proj_dir: Path, abspath_raw: str, cfg: Any = None) -> Path | None:
    """Accept only a selected original video, never a generated output file.

    The old fallback allowed any video under the project directory, which made
    a compressed artifact a valid rerun source and re-compressed it.
    """
    if not abspath_raw:
        return None
    candidate = Path(abspath_raw).resolve()
    if not candidate.is_file() or candidate.suffix.lower() not in VIDEO_EXTS:
        return None
    selected = {p.resolve() for p in load_selected_videos(proj_dir)}
    if candidate not in selected:
        return None
    for root in _rerun_abspath_output_roots(proj_dir, cfg):
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        return None
    return candidate


def _resolve_rerun_original_video(options: _RerunOptions) -> tuple[Path | None, str | None]:
    original_video = _resolve_rerun_abspath(options.proj_dir, options.abspath_raw, options.cfg)
    if original_video is not None:
        return original_video, None

    if options.source_view == "original":
        candidate = (options.proj_dir / options.video_basename).resolve()
        if candidate.is_file():
            return candidate, None
        for path in load_selected_videos(options.proj_dir):
            if (path.name == options.video_basename or path.stem.lower() == options.stem.lower()) and path.is_file():
                return path.resolve(), None
        original_video = _resolve_found_original(
            _find_original_for_compressed(
                options.stem,
                options.proj_dir,
                options.cfg.compressed_dir,
                project_dir=options.proj_dir,
            ),
            options.proj_dir,
        )
        if original_video is None:
            return None, f"original video not found: {options.video_basename}"
        return original_video, None

    comp_dir = options.cfg.compressed_dir
    if comp_dir:
        for ext in VIDEO_EXTS:
            candidate = comp_dir / f"{options.stem}{ext}"
            if not candidate.is_file():
                continue
            meta = VideoMeta.read(candidate)
            if meta is not None:
                source_path = Path(meta.source_path)
                if source_path.is_file():
                    return source_path.resolve(), None
    original_video = _resolve_found_original(
        _find_original_for_compressed(options.stem, options.proj_dir, comp_dir, project_dir=options.proj_dir),
        options.proj_dir,
    )
    if original_video is None:
        return None, f"no matching original video for {options.stem}"
    return original_video, None


def _resolve_rerun_texts_json(options: _RerunOptions) -> Path | None:
    if options.task != "voiceover":
        return None
    raw_index = (options.index_value or "").strip()
    index_prefix = (
        re.sub(r"[^a-zA-Z0-9_-]", "", raw_index)
        if raw_index
        else (options.stem.split("_", 1)[0] if "_" in options.stem else options.stem)
    )
    for texts_dir in _find_texts_dirs(
        options.proj_out,
        preferred_subdir=getattr(getattr(options.cfg, "analyze", None), "texts_subdir", None) or "texts",
    ):
        candidates = sorted(texts_dir.glob(f"{index_prefix}_*.json"))
        if candidates:
            return candidates[0]
    return None


def _rerun_artifact_confirmation(
    options: _RerunOptions,
    original_video: Path,
) -> tuple[dict[str, Any], int] | None:
    artifact_steps: list[str] = []
    if options.task in ("analyze", "all"):
        artifact_steps.append("analyze")
    if options.task in ("voiceover", "all"):
        artifact_steps.append("voiceover")
    if not artifact_steps:
        return None
    artifact_cfg = copy.deepcopy(options.cfg)
    artifact_cfg.analyze.skip_existing = False
    artifact_paths = artifact_overwrite_paths(
        artifact_cfg,
        artifact_steps,
        force=False,
        use_transcripts=options.use_transcripts,
        files=[str(original_video)],
    )
    if not artifact_paths or options.confirm_artifact_overwrite:
        return None
    items = [path.name for path in artifact_paths]
    return (
        {
            "ok": False,
            "code": "artifact_overwrite_confirmation_required",
            "error": t("task.artifact.overwrite_confirmation_required", {"items": ", ".join(items)}),
            "items": items,
        },
        409,
    )


def _submit_rerun(
    handler: HandlerProtocol,
    options: _RerunOptions,
    original_video: Path,
    texts_json: Path | None,
) -> None:
    # R-26: apply the same media dependency probe as the main pipeline before
    # a rerun task is submitted.
    required = media_dependencies_for_steps(None if options.task == "all" else [options.task])
    preflight = preflight_config_media_deps(options.cfg, required=required)
    if not preflight["ok"]:
        handler._send_json(media_dependency_error(preflight), 424)
        return
    manager = _managed_task_manager(handler)
    if manager is None:
        handler._send_json({"ok": False, "error": "task center unavailable"}, 500)
        return
    _ensure_run_handlers(manager)
    project_id = str(options.proj_dir.resolve())
    if _active_managed_run(manager, project_id) is not None:
        handler._send_json({"ok": False, "error": t("task.project_busy")}, 409)
        return
    try:
        managed_task = manager.submit(
            TaskKind.RERUN,
            t("task.rerun_title", {"task": options.task, "video": options.video_basename}),
            project_id=project_id,
            project_name=options.proj_dir.name,
            project_path=project_id,
            input_data={
                "config_path": str(options.config_path) if options.config_path is not None else None,
                "project_dir": project_id,
                "task": options.task,
                "video_basename": options.video_basename,
                "original_video": str(original_video),
                "texts_json": str(texts_json) if texts_json is not None else None,
                "confirm_artifact_overwrite": options.confirm_artifact_overwrite,
                "use_transcripts": options.use_transcripts,
            },
            private_input_data={"_config": options.cfg},
            input_summary={"task": options.task, "video": options.video_basename},
            reject_if_active=True,
        )
    except TaskAlreadyRunningError:
        handler._send_json({"ok": False, "error": t("task.project_busy")}, 409)
        return
    handler._send_json(
        {
            "ok": True,
            "message": f"started rerun {options.task} ({options.video_basename})",
            "task_id": managed_task.id,
            "task": managed_task.to_dict(),
        }
    )


def handle_post_rerun(handler: HandlerProtocol, qs: dict[str, Any], obj: dict) -> None:
    """Handle POST /api/rerun."""
    options = _parse_rerun_options(handler, qs, obj)
    if options is None:
        return
    original_video, error = _resolve_rerun_original_video(options)
    if error is not None:
        handler._send_json({"ok": False, "error": error}, 404)
        return
    assert original_video is not None
    texts_json = _resolve_rerun_texts_json(options)
    if options.task == "voiceover" and texts_json is None:
        handler._send_json({"ok": False, "error": f"no analysis result found for {options.stem}"}, 404)
        return
    confirmation = _rerun_artifact_confirmation(options, original_video)
    if confirmation is not None:
        payload, status = confirmation
        handler._send_json(payload, status)
        return
    _submit_rerun(handler, options, original_video, texts_json)
