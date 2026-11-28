"""Route handler: POST /api/refine"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from clio.ai.token_usage import FileTokenUsageStore
from clio.analyze import refine_script, refine_text
from clio.i18n import t
from clio.task_center.executor import project_artifact_key
from clio.task_center.manager import TaskManager
from clio.task_center.models import TaskStatus
from clio.task_center.store import TaskQuery
from clio.tasks.refine import _load_analysis_for_script
from clio.ui.services.file_service import (
    ArtifactConflictError,
    request_version,
    save_with_version,
    version_headers,
)

if TYPE_CHECKING:
    from clio.ui.handler_protocol import HandlerProtocol

_refining: set[str] = set()
_refining_lock = threading.Lock()


def _is_file_busy(path: str) -> bool:
    with _refining_lock:
        return path in _refining


def _mark_busy(path: str, busy: bool) -> None:
    with _refining_lock:
        if busy:
            _refining.add(path)
        else:
            _refining.discard(path)


def _project_is_busy(handler: HandlerProtocol, project_id: str) -> bool:
    """True when another task owns this project's artifacts."""
    try:
        manager = handler._get_task_manager()
    except (AttributeError, TypeError):
        return False
    if not isinstance(manager, TaskManager):
        return False
    key = f"project-artifacts:{project_id}"
    tasks = manager.store.list(
        TaskQuery(
            statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.CANCELLING),
            visibility=None,
            limit=200,
        )
    )
    return any(project_artifact_key(task) == key for task in tasks)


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


def handle_post_refine(handler: HandlerProtocol, qs: dict[str, Any], obj: dict) -> None:
    """Handle POST /api/refine.

    Body: {file: str, type: "texts"|"scripts", context?: str}
    Refines the given texts/scripts file via AI and saves it back.
    """
    fname = obj.get("file", "")
    ftype = obj.get("type", "")
    raw_context = obj.get("context")

    if not isinstance(fname, str) or not fname or ftype not in ("texts", "scripts"):
        return handler._send_json({"ok": False, "error": "missing or invalid file/type"}, 400)
    if raw_context is not None and not isinstance(raw_context, str):
        return handler._send_json({"ok": False, "error": "context must be a string"}, 400)
    context_override = raw_context or None

    proj_dir = handler._resolve_project_dir(qs)
    if _project_is_busy(handler, str(Path(proj_dir).resolve())):
        return handler._send_json(
            {"ok": False, "error": t("task.project_busy"), "code": "project_busy"},
            409,
        )
    proj_out = handler._get_project_output(proj_dir)
    p = handler._resolve_texts(fname, proj_out) if ftype == "texts" else handler._resolve_in("scripts", fname, proj_out)

    if p is None:
        return handler._send_json({"ok": False, "error": "forbidden or not found"}, 404)

    abs_path = str(p.resolve())
    if _is_file_busy(abs_path):
        return handler._send_json(
            {"ok": False, "error": t("api.refine_busy"), "code": "refine_busy"},
            409,
        )

    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        return handler._send_json({"ok": False, "error": f"failed to read file: {e}"}, 500)

    config = handler._get_config(proj_dir)

    token_store = FileTokenUsageStore(str(proj_out))

    _mark_busy(abs_path, True)
    try:
        if ftype == "texts":
            refined = refine_text(data, config, context_override=context_override, token_store=token_store)
        else:
            analysis = _load_analysis_for_script(p, config.texts_dir)
            refined = refine_script(data, analysis, config, context_override=context_override, token_store=token_store)
    except Exception as e:  # noqa: BLE001 - AI provider failures are heterogeneous
        return handler._send_json({"ok": False, "error": f"refine failed: {e}"}, 500)
    finally:
        _mark_busy(abs_path, False)

    raw = json.dumps(refined, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        version = save_with_version(p, raw, expected_version=request_version(handler))
    except ArtifactConflictError as exc:
        return _send_artifact_conflict(handler, exc)

    handler._send_json(
        {"ok": True, "data": refined, "version": version},
        extra_headers=version_headers(version),
    )
