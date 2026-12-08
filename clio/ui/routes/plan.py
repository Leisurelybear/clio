"""Route handlers: /api/plan, /api/plans, /api/cut, /api/plan/readiness"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from clio.artifact_guard import backup_artifacts, mark_user_edited
from clio.config import load_config
from clio.episodes import EpisodeValidationError, load_episode_catalog, save_episode_catalog
from clio.i18n import t
from clio.pipeline import run_cut_all
from clio.plan_model import Plan
from clio.plan_preview import build_preview_media
from clio.plan_readiness import (
    check_plan_export_readiness,
    collect_project_analysis_timelines,
    collect_project_indices,
    collect_project_media_durations,
    collect_project_speech_intervals,
    readiness_block_payload,
)
from clio.schema import add_schema_version
from clio.task_center.executor import project_artifact_key
from clio.task_center.manager import TaskAlreadyRunningError, TaskManager
from clio.task_center.models import TaskKind, TaskStatus
from clio.task_center.reporter import TaskCancelled, TaskProgressReporter
from clio.task_center.store import TaskQuery
from clio.tasks.cut import (
    list_existing_cut_videos,
    list_orphaned_cut_backups,
    resolve_cut_output_dir,
    restore_orphaned_cut_backups,
)
from clio.tasks.plan import discover_day_labels
from clio.ui.services.file_service import (
    ArtifactConflictError,
    _is_safe_basename,
    read_with_version,
    request_version,
    save_with_version,
    version_headers,
)
from clio.utils import (
    media_dependency_error,
    plan_day_stem,
    preflight_config_media_deps,
    safe_basename,
    validate_within_root,
)

if TYPE_CHECKING:
    from clio.ui.handler_protocol import HandlerProtocol

logger = logging.getLogger(__name__)


def _managed_task_manager(handler: Any) -> TaskManager | None:
    try:
        manager = handler._get_task_manager()
    except (AttributeError, TypeError):
        return None
    return manager if isinstance(manager, TaskManager) else None


def _run_cut_task(context) -> dict[str, Any]:
    input_data = context.input_data
    config_path = input_data.get("config_path") or "config.yaml"
    project_dir = Path(context.task.project_path or input_data["project_dir"])
    cfg = load_config(config_path, project_dir=project_dir)
    output_raw = input_data.get("output_dir")
    tracker = TaskProgressReporter(context.reporter)
    clips = run_cut_all(
        cfg,
        day_label=input_data.get("day_label", "day1"),
        output_dir=Path(output_raw) if output_raw else None,
        reencode=bool(input_data.get("reencode", True)),
        source=input_data.get("source", "original"),
        overwrite=True,
        cancel_event=context.cancel_event,
        tracker=tracker,
    )
    if context.cancel_event.is_set():
        raise TaskCancelled(t("api.cut_export_cancelled"))
    return {"clip_count": len(clips), "artifact": "cuts"}


def _ensure_cut_handler(manager: TaskManager) -> None:
    manager.ensure_registered(
        TaskKind.CUT_EXPORT,
        _run_cut_task,
        concurrency_key=project_artifact_key,
        max_concurrency=1,
        cancellable=True,
    )


def _active_cut_task(manager: TaskManager, project_id: str):
    tasks = manager.store.list(
        TaskQuery(
            project_id=project_id,
            statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.CANCELLING),
            kinds=(TaskKind.CUT_EXPORT,),
            visibility=None,
            limit=1,
        )
    )
    return tasks[0] if tasks else None


def _send_artifact_conflict(handler: HandlerProtocol, exc: ArtifactConflictError) -> None:
    headers = version_headers(exc.current_version) if exc.current_version else None
    handler._send_json(
        {
            "ok": False,
            "code": "artifact_conflict",
            "error": t("api.artifact_conflict"),
            "current_version": exc.current_version,
        },
        409,
        extra_headers=headers,
    )


def _plans_dir(handler: HandlerProtocol, qs: dict[str, Any]) -> Path:
    """Resolve plans directory from AppConfig (honors custom plans_subdir)."""
    proj_dir = handler._resolve_project_dir(qs)
    return handler._get_config(proj_dir).plans_dir


def handle_get_plans(handler: HandlerProtocol, qs: dict[str, Any]) -> None:
    """Handle GET /api/plans."""
    config = handler._get_config(handler._resolve_project_dir(qs))
    plans_dir = config.plans_dir
    plans = []
    if plans_dir.is_dir():
        for p in sorted(plans_dir.glob("*_plan.json")):
            day_label = p.stem.replace("_plan", "")
            if day_label:
                plans.append({"day_label": day_label, "path": str(p)})
    try:
        available_days = discover_day_labels(config)
    except Exception as exc:  # noqa: BLE001 - day discovery must not hide the plan list
        logger.warning("day label discovery failed: %s: %s", type(exc).__name__, exc)
        available_days = []
    handler._send_json({"plans": plans, "available_days": available_days})


def handle_get_episodes(handler: HandlerProtocol, qs: dict[str, Any]) -> None:
    """Return project-defined multi-membership episode collections."""
    proj_dir = handler._resolve_project_dir(qs)
    try:
        catalog = load_episode_catalog(proj_dir)
    except EpisodeValidationError as exc:
        return handler._send_json({"ok": False, "error": str(exc)}, 400)
    handler._send_json({"ok": True, **catalog.to_dict()})


def handle_put_episodes(handler: HandlerProtocol, qs: dict[str, Any], obj: dict) -> None:
    """Replace the project episode manifest atomically."""
    proj_dir = handler._resolve_project_dir(qs)
    try:
        catalog = save_episode_catalog(proj_dir, obj)
    except EpisodeValidationError as exc:
        return handler._send_json({"ok": False, "error": str(exc)}, 400)
    handler._send_json({"ok": True, **catalog.to_dict()})


def handle_get_plan(handler: HandlerProtocol, qs: dict[str, Any]) -> None:
    """Handle GET /api/plan."""
    day = qs.get("day", [""])[0]
    if not _is_safe_basename(day) or not day:
        return handler._send_json({"error": "forbidden"}, 403)
    day = plan_day_stem(day)
    plans_dir = _plans_dir(handler, qs)
    try:
        p = validate_within_root(plans_dir / f"{day}_plan.json", plans_dir)
    except (OSError, ValueError):
        return handler._send_json({"error": "forbidden"}, 403)
    if not p.is_file():
        return handler._send_json({"error": t("api.plan_missing", {"path": p})}, 404)
    data, version = read_with_version(p)
    handler._send_bytes(
        data,
        "application/json; charset=utf-8",
        extra_headers=version_headers(version),
    )


def handle_get_plan_preview_media(handler: HandlerProtocol, qs: dict[str, Any]) -> None:
    """GET /api/plan/preview-media — map saved plan entries to standard cut clips."""
    day = qs.get("day", [""])[0]
    if not _is_safe_basename(day) or not day:
        return handler._send_json({"ok": False, "error": "forbidden"}, 403)
    plan_day = plan_day_stem(day)
    cut_day = safe_basename(day)
    proj_dir = handler._resolve_project_dir(qs)
    cfg = handler._get_config(proj_dir)
    try:
        plan_path = validate_within_root(cfg.plans_dir / f"{plan_day}_plan.json", cfg.plans_dir)
    except (OSError, ValueError):
        return handler._send_json({"ok": False, "error": "forbidden"}, 403)
    if not plan_path.is_file():
        return handler._send_json({"ok": False, "error": t("api.plan_missing", {"path": plan_path})}, 404)
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        plan_mtime = plan_path.stat().st_mtime
    except (OSError, json.JSONDecodeError) as exc:
        return handler._send_json({"ok": False, "error": str(exc)}, 400)
    output_root = Path(cfg.paths.output_dir).expanduser()
    try:
        cuts_dir = validate_within_root(output_root / "cuts" / cut_day, output_root)
    except (OSError, ValueError):
        return handler._send_json({"ok": False, "error": "forbidden"}, 403)
    handler._send_json(
        build_preview_media(
            plan if isinstance(plan, dict) else {},
            cuts_dir,
            day=cut_day,
            plan_mtime=plan_mtime,
        )
    )


def handle_put_plan(handler: HandlerProtocol, qs: dict[str, Any], obj: dict) -> None:
    """Handle PUT /api/plan."""
    day = qs.get("day", [""])[0]
    if not _is_safe_basename(day) or not day:
        return handler._send_json({"ok": False, "error": "forbidden"}, 403)
    day = plan_day_stem(day)
    plans_dir = _plans_dir(handler, qs)
    try:
        p = validate_within_root(plans_dir / f"{day}_plan.json", plans_dir)
    except (OSError, ValueError):
        return handler._send_json({"ok": False, "error": "forbidden"}, 403)
    plan = Plan.from_dict(obj if isinstance(obj, dict) else {})
    issues = plan.validate_for_save()
    if issues:
        return handler._send_json(
            {
                "ok": False,
                "error": issues[0].message,
                "issues": [i.to_dict() for i in issues],
            },
            400,
        )
    plan.recalculate_total_estimated_sec()
    data = plan.to_dict()
    mark_user_edited(data)
    data = add_schema_version(data)
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        version = save_with_version(p, payload, request_version(handler))
    except ArtifactConflictError as exc:
        return _send_artifact_conflict(handler, exc)
    handler._send_json(
        {"ok": True, "path": str(p), "version": version},
        extra_headers=version_headers(version),
    )


def handle_delete_plan(handler: HandlerProtocol, qs: dict[str, Any]) -> None:
    """Handle DELETE /api/plan — remove a generated plan file."""
    day = qs.get("day", [""])[0]
    if not _is_safe_basename(day) or not day:
        return handler._send_json({"ok": False, "error": "forbidden"}, 403)
    day = plan_day_stem(day)
    plans_dir = _plans_dir(handler, qs)
    try:
        p = validate_within_root(plans_dir / f"{day}_plan.json", plans_dir)
        md = validate_within_root(plans_dir / f"{day}_plan.md", plans_dir)
    except (OSError, ValueError):
        return handler._send_json({"ok": False, "error": "forbidden"}, 403)
    if not p.is_file():
        return handler._send_json({"ok": False, "error": t("api.plan_missing", {"path": p})}, 404)
    targets = [p, md]
    try:
        backups = backup_artifacts(targets)
        for target in targets:
            target.unlink(missing_ok=True)
    except OSError as exc:
        return handler._send_json({"ok": False, "error": str(exc)}, 500)
    handler._send_json(
        {
            "ok": True,
            "day_label": day,
            "path": str(p),
            "backups": [str(backup) for backup in backups],
        }
    )


def handle_post_plan_readiness(handler: HandlerProtocol, qs: dict[str, Any], obj: dict) -> None:
    """POST /api/plan/readiness — optional inline plan body for dirty buffer checks."""
    body = obj if isinstance(obj, dict) else {}
    day = body.get("day") or (qs.get("day", ["day1"])[0] if qs else "day1")
    day = str(day)
    if not _is_safe_basename(day) or not day:
        return handler._send_json({"ok": False, "error": "forbidden"}, 403)
    day = plan_day_stem(day)
    source = str(body.get("source") or "compressed")
    proj_dir = handler._resolve_project_dir(qs)
    cfg = handler._get_config(proj_dir)

    inline = body.get("plan")
    if isinstance(inline, dict):
        plan = Plan.from_dict(inline)
    else:
        path = cfg.plans_dir / f"{day}_plan.json"
        if not path.is_file():
            return handler._send_json(
                {
                    "ok": False,
                    "errors": [
                        {
                            "level": "error",
                            "code": "plan_missing",
                            "message": t("api.plan_missing", {"path": path}),
                        }
                    ],
                    "warnings": [],
                },
                404,
            )
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            return handler._send_json({"ok": False, "error": str(e)}, 400)
        plan = Plan.from_dict(raw if isinstance(raw, dict) else {})

    known, offline = collect_project_indices(cfg)
    result = check_plan_export_readiness(
        plan,
        known_indices=known,
        offline_indices=offline,
        media_durations=collect_project_media_durations(cfg),
        analysis_timelines=collect_project_analysis_timelines(cfg),
        speech_intervals=collect_project_speech_intervals(cfg),
        source=source,
        target_duration_sec=float(getattr(cfg.plan, "target_duration_sec", 0) or 0),
    )
    handler._send_json(result.to_dict())


def handle_post_cut(handler: HandlerProtocol, qs: dict[str, list[str]], obj: dict) -> None:
    """Handle POST /api/cut."""
    day_label = obj.get("day_label", "day1")
    if not isinstance(day_label, str) or not _is_safe_basename(day_label):
        return handler._send_json({"ok": False, "error": "invalid day_label"}, 400)
    source = obj.get("source", "original")
    reencode = obj.get("reencode", True)
    if not isinstance(reencode, bool):
        return handler._send_json({"ok": False, "error": "reencode must be a boolean"}, 400)
    out_dir_raw = obj.get("output_dir")
    if out_dir_raw is not None and not isinstance(out_dir_raw, str):
        return handler._send_json({"ok": False, "error": "output_dir must be a string"}, 400)
    force = obj.get("force", False)
    if not isinstance(force, bool):
        return handler._send_json({"ok": False, "error": "force must be a boolean"}, 400)
    overwrite = obj.get("overwrite", False)
    if not isinstance(overwrite, bool):
        return handler._send_json({"ok": False, "error": "overwrite must be a boolean"}, 400)

    if source not in ("compressed", "original"):
        return handler._send_json({"ok": False, "error": "source must be compressed|original"}, 400)

    out_path = Path(out_dir_raw) if out_dir_raw else None
    proj_dir = handler._resolve_project_dir(qs)
    cfg = handler._get_config(proj_dir)
    try:
        actual_out_path = resolve_cut_output_dir(cfg, day_label, out_path)
    except ValueError as e:
        return handler._send_json({"ok": False, "error": str(e)}, 400)

    plan_path = cfg.plans_dir / f"{plan_day_stem(day_label)}_plan.json"
    if not plan_path.is_file():
        return handler._send_json({"ok": False, "error": t("api.plan_missing", {"path": plan_path})}, 404)
    try:
        plan = Plan.from_dict(json.loads(plan_path.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, OSError) as e:
        return handler._send_json({"ok": False, "error": str(e)}, 400)
    known, offline = collect_project_indices(cfg)
    result = check_plan_export_readiness(
        plan,
        known_indices=known,
        offline_indices=offline,
        media_durations=collect_project_media_durations(cfg),
        analysis_timelines=collect_project_analysis_timelines(cfg),
        speech_intervals=collect_project_speech_intervals(cfg),
        source=str(source),
        target_duration_sec=float(getattr(cfg.plan, "target_duration_sec", 0) or 0),
    )
    blocked = readiness_block_payload(result, force=force)
    if blocked is not None:
        return handler._send_json(blocked, 400)

    preflight = preflight_config_media_deps(cfg, required=("ffmpeg", "ffprobe"))
    if not preflight["ok"]:
        return handler._send_json(media_dependency_error(preflight), 424)

    existing = list_existing_cut_videos(actual_out_path)
    if existing and not overwrite:
        preview = existing[:12]
        more = len(existing) - len(preview)
        hint = t("common.list_separator").join(preview) + (t("api.cut_more_items", {"count": more}) if more > 0 else "")
        return handler._send_json(
            {
                "ok": False,
                "error": t("api.cut_output_exists", {"count": len(existing)}),
                "code": "cut_output_exists",
                "count": len(existing),
                "files": existing,
                "preview": hint,
                "output_dir": str(actual_out_path),
            },
            409,
        )

    manager = _managed_task_manager(handler)
    if manager is not None:
        _ensure_cut_handler(manager)
        project_id = str(proj_dir.resolve())
        if _active_cut_task(manager, project_id) is not None:
            return handler._send_json({"ok": False, "error": t("api.cut_task_running")}, 409)
        config_path = getattr(handler, "config_path", None)
        try:
            task = manager.submit(
                TaskKind.CUT_EXPORT,
                t("api.cut_task_title", {"day": day_label}),
                project_id=project_id,
                project_name=proj_dir.name,
                project_path=project_id,
                input_data={
                    "config_path": str(config_path) if isinstance(config_path, Path) else None,
                    "project_dir": project_id,
                    "day_label": day_label,
                    "output_dir": str(out_path) if out_path is not None else None,
                    "actual_output_dir": str(actual_out_path),
                    "reencode": reencode,
                    "source": source,
                },
                input_summary={
                    "day_label": day_label,
                    "segment_count": len(plan.sequence),
                    "source": source,
                },
                reject_if_active=True,
            )
        except TaskAlreadyRunningError:
            return handler._send_json({"ok": False, "error": t("api.project_task_running")}, 409)
        return handler._send_json(
            {
                "ok": True,
                "output_dir": str(actual_out_path),
                "day_label": day_label,
                "started": True,
                "task_id": task.id,
                "task": task.to_dict(),
            }
        )

    state = handler._get_state(str(proj_dir.resolve()))
    with state.job_lock:
        if state.job_thread is not None and state.job_thread.is_alive():
            return handler._send_json({"ok": False, "error": t("api.task_already_running")}, 409)
        state.job_cancel_event.clear()

        def _cut_job():
            try:
                run_cut_all(
                    cfg,
                    day_label=day_label,
                    output_dir=out_path,
                    reencode=bool(reencode),
                    source=source,
                    overwrite=True,
                    cancel_event=state.job_cancel_event,
                )
            except Exception as e:  # noqa: BLE001 - background cut job must record every failure
                print(t("api.cut_failed_log", {"detail": e}))
            finally:
                with state.job_lock:
                    state.job_thread = None

        state.job_thread = threading.Thread(target=_cut_job, daemon=True)
        state.job_thread.start()

    handler._send_json(
        {
            "ok": True,
            "output_dir": str(actual_out_path),
            "day_label": day_label,
            "started": True,
        }
    )


def handle_get_cut_orphaned_backups(handler: HandlerProtocol, qs: dict[str, Any]) -> None:
    """GET /api/cut/orphaned-backups — leftover *.clio_bak from interrupted re-cuts."""
    proj_out = handler._get_project_output(qs)
    items = list_orphaned_cut_backups(proj_out)
    handler._send_json({"ok": True, "count": len(items), "items": items})


def handle_post_cut_restore_backups(handler: HandlerProtocol, qs: dict[str, list[str]], obj: dict) -> None:
    """POST /api/cut/restore-backups — restore orphaned cut backups (old files).

    When a target and its backup coexist, restoring would discard a completed
    new cut, so the client must pass keep_target=true to keep new files or
    false to restore old files (default). Conflicting items without an
    explicit decision are reported with HTTP 409 (GAP-P1-06).
    """
    body = obj if isinstance(obj, dict) else {}
    only = body.get("paths")
    if only is not None and not isinstance(only, list):
        return handler._send_json({"ok": False, "error": "paths must be a list"}, 400)
    keep_target = body.get("keep_target") if "keep_target" in body else None
    proj_out = handler._get_project_output(qs)
    result = restore_orphaned_cut_backups(proj_out, only=only, keep_target=keep_target)
    if result["conflicts"]:
        return handler._send_json(
            {
                "ok": False,
                "error": t("api.cut_backup_conflict"),
                "conflicts": result["conflicts"],
            },
            409,
        )
    handler._send_json({"ok": True, **result})
