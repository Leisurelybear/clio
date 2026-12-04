"""Tests for clio/ui/routes/run.py — run start/rerun handlers."""

from __future__ import annotations

import copy
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

import pytest

from clio.ui.routes.run import (
    _apply_run_input_dir_override,
    _resolve_found_original,
    _resolve_run_project_dir,
    _run_pipeline_task,
    _run_rerun_task,
    _RunStartOptions,
    handle_post_rerun,
    handle_post_run_preview,
    handle_post_run_start,
)


def _managed_handler(tmp_path, manager):
    from threading import Event, Lock

    class _State:
        def __init__(self):
            self.run_lock = Lock()
            self.run_thread = None
            self.cancel_event = Event()

    project_dir = tmp_path / "project"
    output_dir = tmp_path / "output"
    project_dir.mkdir(exist_ok=True)
    output_dir.mkdir(exist_ok=True)
    from clio.config.models import AppConfig, GlobalConfig, ProjectConfig

    project_cfg = ProjectConfig()
    project_cfg.paths.output_dir = output_dir
    cfg = AppConfig(global_cfg=GlobalConfig(), project_cfg=project_cfg, project_dir=project_dir)
    cfg.plan.use_transcripts = True
    handler = MagicMock()
    handler.config_path = None
    handler._resolve_project_dir.return_value = project_dir
    handler._get_config.return_value = cfg
    handler._get_task_manager = lambda: manager
    handler._get_state.return_value = _State()
    handler._get_project_output.return_value = output_dir
    return handler, project_dir, output_dir


def _allow_media_preflight(monkeypatch):
    monkeypatch.setattr(
        "clio.ui.routes.run.preflight_config_media_deps",
        lambda *args, **kwargs: {"ok": True},
    )


def test_empty_run_steps_are_rejected_before_task_submission(tmp_path):
    handler = MagicMock()
    handler._resolve_project_dir.return_value = tmp_path
    handle_post_run_start(handler, {}, {"steps": []})
    assert handler._send_json.call_args.args[1] == 400


def test_start_rejects_changed_run_manifest(tmp_path, monkeypatch):
    handler, _, _ = _managed_handler(tmp_path, MagicMock())
    monkeypatch.setattr("clio.ui.routes.run.run_manifest_fingerprint", lambda *args, **kwargs: "b" * 64)
    handle_post_run_start(handler, {}, {"steps": ["compress"], "manifest_fingerprint": "a" * 64})
    payload, status = handler._send_json.call_args.args
    assert status == 409
    assert payload["code"] == "run_manifest_changed"


@pytest.fixture
def _handler():
    """Create a mock handler with _get_state returning a per-project ServerState-like object."""
    from threading import Event, Lock

    class _FakeState:
        def __init__(self):
            self.run_lock = Lock()
            self.run_thread = None
            self.cancel_event = Event()

    handler = MagicMock()
    handler._get_state = lambda key: handler.__class__._fake_state
    handler.__class__._fake_state = _FakeState()
    return handler


class TestResolveRunProjectDir:
    def test_none_keeps_query_dir(self, tmp_path: Path):
        proj = tmp_path / "proj"
        proj.mkdir()

        result, error = _resolve_run_project_dir(proj, None)

        assert result == proj
        assert error is None

    def test_valid_override_returns_resolved_dir(self, tmp_path: Path):
        proj = tmp_path / "proj"
        proj.mkdir()
        override = tmp_path / "override"
        override.mkdir()

        result, error = _resolve_run_project_dir(proj, str(override))

        assert result == override.resolve()
        assert error is None

    def test_blank_override_keeps_query_dir(self, tmp_path: Path):
        proj = tmp_path / "proj"
        proj.mkdir()

        result, error = _resolve_run_project_dir(proj, "   ")

        assert result == proj
        assert error is None

    def test_non_string_override_error(self, tmp_path: Path):
        proj = tmp_path / "proj"
        proj.mkdir()

        result, error = _resolve_run_project_dir(proj, 123)

        assert result is proj
        assert error == "project_dir must be a string"

    def test_missing_override_error(self, tmp_path: Path):
        proj = tmp_path / "proj"
        proj.mkdir()

        result, error = _resolve_run_project_dir(proj, str(tmp_path / "missing"))

        assert result is proj
        assert error is not None
        assert "project_dir not found" in error

    def test_override_not_allowed_error(self, tmp_path: Path):
        proj = tmp_path / "proj"
        proj.mkdir()
        allowed_root = tmp_path / "allowed"
        allowed_root.mkdir()
        other = tmp_path / "other"
        other.mkdir()

        result, error = _resolve_run_project_dir(proj, str(other), allowed_paths={str(allowed_root.resolve())})

        assert result is proj
        assert error is not None
        assert "not allowed" in error

    def test_out_of_allowlist_existing_and_missing_paths_are_identical(self, tmp_path: Path):
        proj = tmp_path / "proj"
        proj.mkdir()
        allowed = {str(proj.resolve())}
        existing = tmp_path / "outside"
        existing.mkdir()
        missing = tmp_path / "missing"

        _, existing_error = _resolve_run_project_dir(proj, str(existing), allowed_paths=allowed)
        _, missing_error = _resolve_run_project_dir(proj, str(missing), allowed_paths=allowed)

        assert existing_error is not None
        assert existing_error == missing_error


class TestApplyRunInputDirOverride:
    def test_none_keeps_config(self, tmp_path: Path):
        cfg = SimpleNamespace(paths=SimpleNamespace(input_dir=tmp_path))

        result, error = _apply_run_input_dir_override(cfg, None)

        assert result is cfg
        assert error is None

    def test_valid_input_dir_returns_config_copy(self, tmp_path: Path):
        cfg = SimpleNamespace(paths=SimpleNamespace(input_dir=tmp_path / "old"))
        new_input = tmp_path / "new"
        new_input.mkdir()

        result, error = _apply_run_input_dir_override(cfg, str(new_input))
        assert getattr(result, "_project_dir", None) == new_input.resolve() or getattr(result, "project_dir", None) in (
            new_input,
            new_input.resolve(),
        )

        assert error is None
        assert result is not cfg
        assert result._project_dir == new_input
        assert not hasattr(cfg, "_project_dir") or cfg._project_dir != new_input

    def test_missing_input_dir_returns_error(self, tmp_path: Path):
        cfg = SimpleNamespace(paths=SimpleNamespace(input_dir=tmp_path))

        result, error = _apply_run_input_dir_override(cfg, str(tmp_path / "missing"))

        assert result is cfg
        assert error is not None
        assert "project_dir not found" in error or "input_dir not found" in error

    def test_outside_allowlist_returns_error(self, tmp_path: Path):
        cfg = SimpleNamespace(paths=SimpleNamespace(input_dir=tmp_path))
        allowed_root = tmp_path / "proj"
        allowed_root.mkdir()
        other = tmp_path / "other"
        other.mkdir()
        result, error = _apply_run_input_dir_override(cfg, str(other), allowed_paths={str(allowed_root.resolve())})
        assert result is cfg
        assert error is not None
        assert "not allowed" in error

    def test_allowlist_accepts_registered_path(self, tmp_path: Path):
        cfg = SimpleNamespace(paths=SimpleNamespace(input_dir=tmp_path))
        allowed_root = tmp_path / "proj"
        allowed_root.mkdir()
        result, error = _apply_run_input_dir_override(
            cfg, str(allowed_root), allowed_paths={str(allowed_root.resolve())}
        )
        assert error is None
        assert result is not cfg
        assert result._project_dir == allowed_root.resolve()


class TestHandlePostRunStart:
    def test_managed_start_returns_task_id(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        _allow_media_preflight(monkeypatch)
        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", lambda context: {"ok": True})
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        handler, _, _ = _managed_handler(tmp_path, manager)

        handle_post_run_start(handler, {}, {"steps": ["compress"]})

        payload = handler._send_json.call_args.args[0]
        assert payload["ok"] is True
        assert manager.wait(payload["task_id"]).status.value == "succeeded"

    def test_rejects_non_boolean_all_days(self, tmp_path):
        manager = MagicMock()
        handler, _, _ = _managed_handler(tmp_path, manager)

        handle_post_run_start(handler, {}, {"all_days": "true"})

        handler._send_json.assert_called_once_with({"ok": False, "error": "all_days must be a boolean"}, 400)
        manager.submit.assert_not_called()

    def test_rejects_all_days_with_files(self, tmp_path):
        manager = MagicMock()
        handler, _, _ = _managed_handler(tmp_path, manager)

        handle_post_run_start(handler, {}, {"steps": ["plan"], "files": ["A.mp4"], "all_days": True})

        payload, status = handler._send_json.call_args.args
        assert status == 400
        assert "all_days cannot be combined" in payload["error"]
        manager.submit.assert_not_called()

    def test_all_days_is_stored_on_task_input_and_summary(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        _allow_media_preflight(monkeypatch)
        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", lambda context: {"ok": True})
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        handler, _, _ = _managed_handler(tmp_path, manager)

        handle_post_run_start(handler, {}, {"steps": ["consistency"], "all_days": True})

        payload = handler._send_json.call_args.args[0]
        task = manager.wait(payload["task_id"])
        assert task.input_data["all_days"] is True
        assert task.input_summary["all_days"] is True

    def test_unknown_step_is_rejected_before_submit(self, tmp_path):
        manager = MagicMock()
        handler, _, _ = _managed_handler(tmp_path, manager)

        handle_post_run_start(handler, {}, {"steps": ["compress", "explode"]})

        payload, status = handler._send_json.call_args.args
        assert status == 400
        assert "explode" in payload["error"]
        manager.submit.assert_not_called()

    def test_partial_plan_overwrite_requires_confirmation(self, tmp_path, monkeypatch):
        manager = MagicMock()
        handler, _, output_dir = _managed_handler(tmp_path, manager)
        plans_dir = output_dir / "plans"
        plans_dir.mkdir()
        (plans_dir / "day2_plan.json").write_text("{}", encoding="utf-8")
        _allow_media_preflight(monkeypatch)

        handle_post_run_start(
            handler,
            {},
            {"day_label": "day2", "steps": ["plan"], "files": ["A.mp4"]},
        )

        payload, status = handler._send_json.call_args.args
        assert status == 409
        assert payload["code"] == "plan_overwrite_confirmation_required"
        assert payload["day_label"] == "day2"
        manager.submit.assert_not_called()

    def test_confirmed_partial_plan_overwrite_is_stored_on_task(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        _allow_media_preflight(monkeypatch)
        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", lambda context: {"ok": True})
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        handler, _, output_dir = _managed_handler(tmp_path, manager)
        plans_dir = output_dir / "plans"
        plans_dir.mkdir()
        (plans_dir / "day2_plan.md").write_text("# plan", encoding="utf-8")

        handle_post_run_start(
            handler,
            {},
            {
                "day_label": "day2",
                "steps": ["plan"],
                "files": ["A.mp4"],
                "confirm_plan_overwrite": True,
            },
        )

        payload = handler._send_json.call_args.args[0]
        task = manager.wait(payload["task_id"])
        assert task.input_data["confirm_plan_overwrite"] is True

    def test_full_plan_or_non_plan_step_ignores_existing_plan(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        _allow_media_preflight(monkeypatch)
        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", lambda context: {"ok": True})
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        handler, _, output_dir = _managed_handler(tmp_path, manager)
        plans_dir = output_dir / "plans"
        plans_dir.mkdir()
        (plans_dir / "day1_plan.json").write_text("{}", encoding="utf-8")

        handle_post_run_start(handler, {}, {"steps": ["plan"]})
        full_payload = handler._send_json.call_args.args[0]
        assert manager.wait(full_payload["task_id"]).status.value == "succeeded"

        handler._send_json.reset_mock()
        handle_post_run_start(handler, {}, {"steps": ["analyze"], "files": ["A.mp4"]})
        non_plan_payload = handler._send_json.call_args.args[0]
        assert manager.wait(non_plan_payload["task_id"]).status.value == "succeeded"

    def test_rejects_non_boolean_plan_overwrite_confirmation(self, tmp_path):
        manager = MagicMock()
        handler, _, _ = _managed_handler(tmp_path, manager)

        handle_post_run_start(handler, {}, {"confirm_plan_overwrite": "true"})

        handler._send_json.assert_called_once_with(
            {"ok": False, "error": "confirm_plan_overwrite must be a boolean"}, 400
        )
        manager.submit.assert_not_called()

    def test_rejects_non_boolean_artifact_overwrite_confirmation(self, tmp_path):
        manager = MagicMock()
        handler, _, _ = _managed_handler(tmp_path, manager)

        handle_post_run_start(handler, {}, {"confirm_artifact_overwrite": "true"})

        handler._send_json.assert_called_once_with(
            {"ok": False, "error": "confirm_artifact_overwrite must be a boolean"}, 400
        )
        manager.submit.assert_not_called()

    def test_edited_artifact_requires_confirmation(self, tmp_path, monkeypatch):
        manager = MagicMock()
        handler, _, output_dir = _managed_handler(tmp_path, manager)
        artifact = output_dir / "plans" / "day1_plan.json"
        artifact.parent.mkdir()
        artifact.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(
            "clio.ui.routes.run.artifact_overwrite_paths",
            lambda *args, **kwargs: [artifact],
        )

        handle_post_run_start(handler, {}, {"steps": ["plan"]})

        payload, status = handler._send_json.call_args.args
        assert status == 409
        assert payload["code"] == "artifact_overwrite_confirmation_required"
        assert payload["items"] == ["day1_plan.json"]
        manager.submit.assert_not_called()

    def test_edited_analysis_requires_confirmation(self, tmp_path):
        from clio.tasks._video_loader import save_selected_videos
        from clio.vmeta import VideoMeta

        manager = MagicMock()
        handler, project_dir, output_dir = _managed_handler(tmp_path, manager)
        cfg = handler._get_config.return_value
        cfg.compressed_dir.mkdir(parents=True)
        cfg.texts_dir.mkdir(parents=True)
        original = project_dir / "A.mp4"
        compressed = cfg.compressed_dir / "001_A.mp4"
        original.write_bytes(b"source")
        compressed.write_bytes(b"compressed")
        VideoMeta.build(original, compressed, 10.0, 10.0).write(compressed)
        save_selected_videos(project_dir, [original])
        analysis = cfg.texts_dir / "001_A.json"
        analysis.write_text(
            json.dumps(
                {
                    "title": "A",
                    "source_file": "A.mp4",
                    "compressed_file": compressed.name,
                    "_lineage": "stale",
                    "_user_edited": True,
                }
            ),
            encoding="utf-8",
        )
        analysis.with_suffix(".txt").write_text("user edit", encoding="utf-8")

        handle_post_run_start(handler, {}, {"steps": ["analyze"]})

        payload, status = handler._send_json.call_args.args
        assert status == 409
        assert payload["code"] == "artifact_overwrite_confirmation_required"
        assert payload["items"] == ["001_A.json", "001_A.txt"]
        manager.submit.assert_not_called()

    def test_confirmed_artifact_overwrite_is_stored_on_task(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        _allow_media_preflight(monkeypatch)
        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", lambda context: {"ok": True})
        artifact = tmp_path / "output" / "plans" / "day1_plan.json"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(
            "clio.ui.routes.run.artifact_overwrite_paths",
            lambda *args, **kwargs: [artifact],
        )
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        handler, _, _ = _managed_handler(tmp_path, manager)

        handle_post_run_start(
            handler,
            {},
            {"steps": ["plan"], "confirm_artifact_overwrite": True},
        )

        payload = handler._send_json.call_args.args[0]
        task = manager.wait(payload["task_id"])
        assert task.input_data["confirm_artifact_overwrite"] is True

    def test_rejects_non_boolean_legacy_audio_removal_confirmation(self, tmp_path):
        manager = MagicMock()
        handler, _, _ = _managed_handler(tmp_path, manager)

        handle_post_run_start(handler, {}, {"confirm_legacy_audio_removal": "true"})

        handler._send_json.assert_called_once_with(
            {"ok": False, "error": "confirm_legacy_audio_removal must be a boolean"}, 400
        )
        manager.submit.assert_not_called()

    def test_legacy_audio_removal_requires_confirmation(self, tmp_path, monkeypatch):
        manager = MagicMock()
        handler, _, _ = _managed_handler(tmp_path, manager)
        risk = {
            "required": True,
            "analyze_count": 2,
            "voiceover_count": 1,
            "compress_count": 0,
        }
        detector = MagicMock(return_value=risk)
        monkeypatch.setattr("clio.ui.routes.run.legacy_audio_removal_risk", detector)

        handle_post_run_start(handler, {}, {"steps": ["analyze"]})

        payload, status = handler._send_json.call_args.args
        assert status == 409
        assert payload["code"] == "legacy_audio_removal_confirmation_required"
        assert payload["legacy_audio_removal"] == risk
        assert detector.call_args.kwargs == {
            "force": False,
            "use_transcripts": True,
            "files": None,
            "context_override": None,
            "task_prompts": None,
        }
        manager.submit.assert_not_called()

    def test_confirmed_legacy_audio_removal_is_stored_on_task(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        _allow_media_preflight(monkeypatch)
        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", lambda context: {"ok": True})
        monkeypatch.setattr(
            "clio.ui.routes.run.legacy_audio_removal_risk",
            lambda *args, **kwargs: {
                "required": True,
                "analyze_count": 1,
                "voiceover_count": 0,
                "compress_count": 0,
            },
        )
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        handler, _, _ = _managed_handler(tmp_path, manager)

        handle_post_run_start(
            handler,
            {},
            {"steps": ["analyze"], "confirm_legacy_audio_removal": True},
        )

        payload = handler._send_json.call_args.args[0]
        task = manager.wait(payload["task_id"])
        assert task.input_data["confirm_legacy_audio_removal"] is True

    def test_rejects_non_boolean_analysis_rerun_confirmation(self, tmp_path):
        manager = MagicMock()
        handler, _, _ = _managed_handler(tmp_path, manager)

        handle_post_run_start(handler, {}, {"confirm_analysis_rerun": "true"})

        handler._send_json.assert_called_once_with(
            {"ok": False, "error": "confirm_analysis_rerun must be a boolean"}, 400
        )
        manager.submit.assert_not_called()

    def test_analysis_rerun_requires_confirmation(self, tmp_path, monkeypatch):
        manager = MagicMock()
        handler, _, _ = _managed_handler(tmp_path, manager)
        risk = {
            "required": True,
            "count": 2,
            "reasons": [{"key": "prompt", "count": 2}],
        }
        detector = MagicMock(return_value=risk)
        monkeypatch.setattr("clio.ui.routes.run.analysis_rerun_risk", detector)

        handle_post_run_start(handler, {}, {"steps": ["analyze"]})

        payload, status = handler._send_json.call_args.args
        assert status == 409
        assert payload["code"] == "analysis_rerun_confirmation_required"
        assert payload["analysis_rerun"] == risk
        assert detector.call_args.kwargs == {
            "force": False,
            "use_transcripts": True,
            "files": None,
            "context_override": None,
            "task_prompts": None,
        }
        manager.submit.assert_not_called()

    def test_confirmed_analysis_rerun_is_stored_on_task(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        _allow_media_preflight(monkeypatch)
        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", lambda context: {"ok": True})
        monkeypatch.setattr(
            "clio.ui.routes.run.analysis_rerun_risk",
            lambda *args, **kwargs: {
                "required": True,
                "count": 1,
                "reasons": [{"key": "context", "count": 1}],
            },
        )
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        handler, _, _ = _managed_handler(tmp_path, manager)

        handle_post_run_start(
            handler,
            {},
            {"steps": ["analyze"], "confirm_analysis_rerun": True},
        )

        payload = handler._send_json.call_args.args[0]
        task = manager.wait(payload["task_id"])
        assert task.input_data["confirm_analysis_rerun"] is True

    def test_analysis_rerun_without_risk_does_not_require_confirmation(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        _allow_media_preflight(monkeypatch)
        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", lambda context: {"ok": True})
        monkeypatch.setattr("clio.ui.routes.run.analysis_rerun_risk", lambda *args, **kwargs: None)
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        handler, _, _ = _managed_handler(tmp_path, manager)

        handle_post_run_start(handler, {}, {"steps": ["analyze"]})

        payload = handler._send_json.call_args.args[0]
        task = manager.wait(payload["task_id"])
        assert task.status.value == "succeeded"
        assert task.input_data["confirm_analysis_rerun"] is False

    def test_pipeline_with_ephemeral_context_is_not_retryable(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore
        from clio.ui.routes.tasks import handle_post_task_retry

        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", lambda context: {"ok": True})
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        handler, _, _ = _managed_handler(tmp_path, manager)

        handle_post_run_start(
            handler,
            {},
            {
                "steps": ["analyze"],
                "context_override": "这次请重点讲天气",
                "task_prompts": {"analyze": "关注海边镜头"},
            },
        )

        payload = handler._send_json.call_args.args[0]
        task = manager.wait(payload["task_id"])
        assert task.input_summary["retryable"] is False
        assert "无法安全重试" in task.input_summary["retry_blocked_reason"]
        handler._send_json.reset_mock()

        handle_post_task_retry(handler, {}, {}, task.id)

        body, status = handler._send_json.call_args.args
        assert status == 409
        assert "无法安全重试" in body["error"]

    def test_missing_media_dependency_blocks_before_task_submit(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        handler, _, _ = _managed_handler(tmp_path, manager)
        handler._get_task_manager = MagicMock(return_value=manager)
        failed = {
            "ok": False,
            "required": ["ffmpeg", "ffprobe"],
            "ffmpeg": None,
            "ffprobe": None,
            "missing": ["ffmpeg", "ffprobe"],
            "detail": "未找到 ffmpeg、ffprobe",
        }
        monkeypatch.setattr("clio.ui.routes.run.preflight_config_media_deps", lambda *a, **k: failed)

        handle_post_run_start(handler, {}, {"steps": ["compress"]})

        payload, status = handler._send_json.call_args.args
        assert status == 424
        assert payload["code"] == "media_dependency_missing"
        assert payload["preflight"] is failed
        assert manager.store.list() == []


class TestHandlePostRunPreview:
    def test_builds_preview_from_request(self, tmp_path: Path, _handler, monkeypatch):
        handler = _handler
        proj_dir = tmp_path / "input"
        cfg = MagicMock()
        cfg.plan.use_transcripts = True
        handler._resolve_project_dir.return_value = proj_dir
        handler._get_config.return_value = cfg
        expected: dict[str, object] = {"input": {}, "steps": [], "totals": {}}
        build = MagicMock(return_value=expected)
        monkeypatch.setattr("clio.ui.routes.run.build_run_preview", build)

        handle_post_run_preview(
            handler,
            {},
            {
                "day_label": "day3",
                "steps": ["compress", "analyze"],
                "use_transcripts": False,
                "overwrite": True,
                "files": ["A.mp4"],
            },
        )

        build.assert_called_once()
        args, kwargs = build.call_args
        assert args[0] is not cfg  # parse works on its own config copy
        assert args[0].plan.use_transcripts is False
        assert args[1] == ["compress", "analyze"]
        assert kwargs == {
            "force": True,
            "use_transcripts": False,
            "files": ["A.mp4"],
            "day_label": "day3",
            "all_days": False,
            "context_override": None,
            "task_prompts": None,
        }
        handler._send_json.assert_called_once_with({"ok": True, "preview": expected})

    def test_builds_all_days_preview_from_request(self, tmp_path: Path, _handler, monkeypatch):
        handler = _handler
        proj_dir = tmp_path / "input"
        cfg = MagicMock()
        cfg.plan.use_transcripts = True
        handler._resolve_project_dir.return_value = proj_dir
        handler._get_config.return_value = cfg
        expected: dict[str, object] = {"input": {}, "steps": [], "totals": {}}
        build = MagicMock(return_value=expected)
        monkeypatch.setattr("clio.ui.routes.run.build_run_preview", build)

        handle_post_run_preview(handler, {}, {"steps": ["plan"], "day_label": "day1", "all_days": True})

        build.assert_called_once()
        assert build.call_args.kwargs["use_transcripts"] is True
        assert build.call_args.kwargs["files"] is None
        assert build.call_args.kwargs["all_days"] is True
        handler._send_json.assert_called_once_with({"ok": True, "preview": expected})

    def test_rejects_all_days_with_files_in_preview(self, _handler):
        handle_post_run_preview(_handler, {}, {"steps": ["plan"], "files": ["A.mp4"], "all_days": True})

        payload, status = _handler._send_json.call_args.args
        assert status == 400
        assert "all_days cannot be combined" in payload["error"]

    def test_preview_includes_media_preflight(self, tmp_path: Path, _handler, monkeypatch):
        handler = _handler
        handler._resolve_project_dir.return_value = tmp_path / "input"
        cfg = MagicMock()
        cfg.plan.use_transcripts = True
        handler._get_config.return_value = cfg
        expected: dict[str, object] = {"input": {}, "steps": [], "totals": {}}
        preflight = {
            "ok": False,
            "required": ["ffmpeg"],
            "ffmpeg": None,
            "ffprobe": None,
            "missing": ["ffmpeg"],
            "detail": "未找到 ffmpeg",
        }
        monkeypatch.setattr("clio.ui.routes.run.build_run_preview", MagicMock(return_value=expected))
        monkeypatch.setattr("clio.ui.routes.run.preflight_config_media_deps", MagicMock(return_value=preflight))

        handle_post_run_preview(handler, {}, {"steps": ["label"]})

        payload = handler._send_json.call_args.args[0]
        assert payload["preview"]["preflight"] is preflight

    def test_rejects_non_list_files(self, tmp_path: Path, _handler):
        handler = _handler
        handler._resolve_project_dir.return_value = tmp_path / "input"
        handler._get_config.return_value = MagicMock()

        handle_post_run_preview(handler, {}, {"files": "A.mp4"})

        handler._send_json.assert_called_once_with({"ok": False, "error": "files must be a list of video names"}, 400)

    @pytest.mark.parametrize(
        ("payload", "error"),
        [
            ({"overwrite": "false"}, "overwrite must be a boolean"),
            ({"all_days": 1}, "all_days must be a boolean"),
            ({"use_transcripts": 1}, "use_transcripts must be a boolean"),
            ({"steps": ["compress", 2]}, "steps items must be strings"),
            ({"files": ["A.mp4", 2]}, "files items must be strings"),
            ({"files": []}, "files must not be empty"),
        ],
    )
    def test_rejects_invalid_typed_options(self, _handler, payload, error):
        handle_post_run_preview(_handler, {}, payload)

        _handler._send_json.assert_called_once_with({"ok": False, "error": error}, 400)

    def test_override_applies_to_preview(self, tmp_path: Path, _handler, monkeypatch):
        """Preview must honor the same body project_dir override as run start (P1-P31)."""
        handler = _handler
        query_dir = tmp_path / "query"
        query_dir.mkdir()
        override_dir = tmp_path / "override"
        override_dir.mkdir()
        handler._resolve_project_dir.return_value = query_dir
        cfg = MagicMock()
        cfg.plan.use_transcripts = True
        handler._get_config.return_value = cfg
        expected: dict[str, object] = {"input": {}, "steps": [], "totals": {}}
        build = MagicMock(return_value=expected)
        monkeypatch.setattr("clio.ui.routes.run.build_run_preview", build)
        monkeypatch.setattr(
            "clio.ui.routes.run.collect_allowed_project_paths",
            lambda *a, **k: {str(query_dir.resolve()), str(override_dir.resolve())},
        )

        handle_post_run_preview(handler, {}, {"steps": ["compress"], "project_dir": str(override_dir)})

        assert handler._get_config.call_args[0][0] == override_dir.resolve()
        build.assert_called_once()
        assert build.call_args.kwargs["use_transcripts"] is True
        assert build.call_args.kwargs["files"] is None

    def test_preview_and_start_parse_the_same_options(self, tmp_path, monkeypatch):
        handler, _, _ = _managed_handler(tmp_path, MagicMock())
        captured: dict[str, object] = {}
        monkeypatch.setattr(
            "clio.ui.routes.run.build_run_preview",
            lambda cfg, steps, **kwargs: captured.update(steps=steps, **kwargs) or {"steps": []},
        )
        monkeypatch.setattr(
            "clio.ui.routes.run._submit_run_start", lambda handler, options: captured.update(options=options)
        )
        payload = {
            "day_label": "day2",
            "steps": ["analyze"],
            "files": ["A.mp4"],
            "overwrite": True,
            "use_transcripts": False,
            "context_override": "focus food",
        }

        handle_post_run_preview(handler, {}, payload)
        preview = dict(captured)
        captured.clear()
        handle_post_run_start(handler, {}, payload)
        options = cast(_RunStartOptions, captured["options"])

        assert preview == {
            "steps": ["analyze"],
            "force": options.overwrite,
            "use_transcripts": options.cfg.plan.use_transcripts,
            "files": options.files_list,
            "day_label": options.day_label,
            "all_days": options.all_days,
            "context_override": options.context_override,
            "task_prompts": options.task_prompts,
        }

    def test_empty_files_are_rejected_by_preview_and_start(self, tmp_path):
        handler, _, _ = _managed_handler(tmp_path, MagicMock())

        handle_post_run_start(handler, {}, {"steps": ["plan"], "files": []})
        start_payload, start_status = handler._send_json.call_args.args
        handler._send_json.reset_mock()

        handle_post_run_preview(handler, {}, {"steps": ["plan"], "files": []})
        preview_payload, preview_status = handler._send_json.call_args.args

        assert start_status == preview_status == 400
        assert start_payload == preview_payload == {"ok": False, "error": "files must not be empty"}


def _rerun_manager(tmp_path, monkeypatch):
    from clio.task_center.manager import TaskManager
    from clio.task_center.store import TaskStore

    manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
    monkeypatch.setattr("clio.ui.routes.run._run_rerun_task", lambda context: {"ok": True})
    return manager


class TestHandlePostRerun:
    def test_missing_params(self, tmp_path: Path, _handler):
        handler = _handler
        handler._resolve_project_dir.return_value = tmp_path

        handle_post_rerun(handler, {}, {})

        handler._send_json.assert_called_once()
        assert handler._send_json.call_args[0][1] == 400

    def test_invalid_task(self, tmp_path: Path, _handler):
        handler = _handler
        handler._resolve_project_dir.return_value = tmp_path

        handle_post_rerun(handler, {}, {"video": "test.mp4", "task": "invalid"})

        handler._send_json.assert_called_once()
        assert handler._send_json.call_args[0][1] == 400

    @pytest.mark.parametrize(
        "payload",
        [
            {"video": 123, "task": "transcribe"},
            {"video": "clip.mp4", "task": 1},
            {"video": "clip.mp4", "task": "transcribe", "source": "sideways"},
            {"video": "clip.mp4", "task": "transcribe", "abspath": 123},
            {"video": "clip.mp4", "task": "transcribe", "index": 1},
            {"video": "clip.mp4", "task": "transcribe", "confirm_artifact_overwrite": "true"},
        ],
    )
    def test_non_string_or_invalid_fields_return_400(self, payload, tmp_path: Path, _handler):
        handler = _handler
        handler._resolve_project_dir.return_value = tmp_path

        handle_post_rerun(handler, {}, payload)

        handler._send_json.assert_called_once()
        assert handler._send_json.call_args[0][1] == 400

    def test_transcribe_valid_task(self, tmp_path: Path, _handler, monkeypatch):
        """transcribe 应作为有效 task 被接受"""
        _allow_media_preflight(monkeypatch)
        handler = _handler
        handler._get_task_manager = lambda: _rerun_manager(tmp_path, monkeypatch)
        proj_dir = tmp_path / "input"
        proj_dir.mkdir()
        (proj_dir / "GL010695.MP4").write_bytes(b"")
        handler._resolve_project_dir.return_value = proj_dir

        handle_post_rerun(handler, {}, {"video": "GL010695.MP4", "task": "transcribe", "source": "original"})

        handler._send_json.assert_called_once()
        assert handler._send_json.call_args[0][0]["ok"] is True

    def test_nested_original_relative_path_is_accepted(self, tmp_path: Path, _handler, monkeypatch):
        """Original videos under a project subdirectory must be rerunnable."""
        _allow_media_preflight(monkeypatch)
        handler = _handler
        handler._get_task_manager = lambda: _rerun_manager(tmp_path, monkeypatch)
        proj_dir = tmp_path / "input"
        nested = proj_dir / "footage"
        nested.mkdir(parents=True)
        (nested / "GL010695.MP4").write_bytes(b"")
        handler._resolve_project_dir.return_value = proj_dir
        handler._get_config.return_value = SimpleNamespace(
            compressed_dir=proj_dir / "output" / "compressed",
        )

        handle_post_rerun(
            handler,
            {},
            {"video": "footage/GL010695.MP4", "task": "transcribe", "source": "original"},
        )

        handler._send_json.assert_called_once()
        assert handler._send_json.call_args[0][0]["ok"] is True

    @pytest.mark.parametrize("video", ["../escape.mp4", "/abs/escape.mp4", "footage/../../escape.mp4"])
    def test_rejects_path_traversal(self, video: str, tmp_path: Path, _handler):
        handler = _handler
        handler._resolve_project_dir.return_value = tmp_path

        handle_post_rerun(handler, {}, {"video": video, "task": "transcribe"})

        handler._send_json.assert_called_once()
        assert handler._send_json.call_args[0][1] == 400

    def test_starts_rerun(self, tmp_path: Path, _handler, monkeypatch):
        _allow_media_preflight(monkeypatch)
        handler = _handler
        handler._get_task_manager = lambda: _rerun_manager(tmp_path, monkeypatch)
        proj_dir = tmp_path / "input"
        proj_dir.mkdir()
        (proj_dir / "GL010695.MP4").write_bytes(b"")
        handler._resolve_project_dir.return_value = proj_dir

        handle_post_rerun(handler, {}, {"video": "001_GL010695.mp4", "task": "compress"})

        handler._send_json.assert_called_once()
        assert handler._send_json.call_args[0][0]["ok"] is True

    def test_rerun_with_external_original_returns_ok(self, tmp_path: Path, _handler, monkeypatch):
        """Rerun with compressed source: verify original_video captured by the rerun
        thread closure is the correct external path (from .vmeta.source_path)."""
        import json as _json

        _allow_media_preflight(monkeypatch)
        handler = _handler
        handler._get_task_manager = lambda: _rerun_manager(tmp_path, monkeypatch)
        proj_dir = tmp_path / "input"
        proj_dir.mkdir()
        proj_out = tmp_path / "output"
        comp_dir = proj_out / "compressed"
        comp_dir.mkdir(parents=True)

        # External original (outside proj_dir)
        ext_root = tmp_path / "external"
        ext_root.mkdir()
        original = ext_root / "GL010695.MP4"
        original.write_bytes(b"original data")

        # Compressed file with .vmeta pointing to external original
        compressed = comp_dir / "001_GL010695.mp4"
        compressed.write_bytes(b"compressed")
        from clio.vmeta import VideoMeta

        meta = VideoMeta.build(
            source=original,
            target=compressed,
            source_duration=10.0,
            target_duration=5.0,
        )
        meta.write(compressed)

        # videos.json with external path
        (proj_dir / "videos.json").write_text(_json.dumps([str(original.resolve())]))

        handler._resolve_project_dir.return_value = proj_dir
        cfg = MagicMock()
        cfg.compressed_dir = comp_dir
        cfg.paths = SimpleNamespace(ffprobe="", output_dir=proj_out, input_dir=proj_dir)
        cfg.analyze = SimpleNamespace(skip_existing=True)
        cfg.compress = SimpleNamespace()
        handler._get_config.return_value = cfg

        handle_post_rerun(handler, {}, {"video": "001_GL010695.mp4", "task": "compress"})

        payload = handler._send_json.call_args[0][0]
        assert payload["ok"] is True, f"Expected ok=True, got {payload}"

    def test_abspath_of_compressed_output_is_rejected(self, tmp_path: Path, _handler, monkeypatch):
        handler = _handler
        handler._get_task_manager = lambda: _rerun_manager(tmp_path, monkeypatch)
        proj_dir = tmp_path / "input"
        proj_dir.mkdir()
        proj_out = tmp_path / "output"
        comp_dir = proj_out / "compressed"
        comp_dir.mkdir(parents=True)
        original = proj_dir / "A.mp4"
        original.write_bytes(b"source")
        compressed = comp_dir / "001_A.mp4"
        compressed.write_bytes(b"compressed")
        from clio.tasks._video_loader import save_selected_videos

        # Even a mis-indexed compressed file must not be used as a rerun source.
        save_selected_videos(proj_dir, [original, compressed])
        handler._resolve_project_dir.return_value = proj_dir
        handler._get_config.return_value = SimpleNamespace(
            compressed_dir=comp_dir,
            paths=SimpleNamespace(ffmpeg="", ffprobe="", output_dir=proj_out, input_dir=proj_dir),
        )

        handle_post_rerun(
            handler,
            {},
            {"video": "001_A.mp4", "task": "compress", "abspath": str(compressed)},
        )

        payload, status = handler._send_json.call_args.args
        assert status == 400
        assert "selected original" in payload["error"]

    def test_abspath_of_selected_original_is_accepted(self, tmp_path: Path, _handler, monkeypatch):
        _allow_media_preflight(monkeypatch)
        handler = _handler
        handler._get_task_manager = lambda: _rerun_manager(tmp_path, monkeypatch)
        proj_dir = tmp_path / "input"
        proj_dir.mkdir()
        original = proj_dir / "A.mp4"
        original.write_bytes(b"source")
        from clio.tasks._video_loader import save_selected_videos

        save_selected_videos(proj_dir, [original])
        handler._resolve_project_dir.return_value = proj_dir

        handle_post_rerun(
            handler,
            {},
            {"video": "A.mp4", "task": "compress", "abspath": str(original)},
        )

        assert handler._send_json.call_args.args[0]["ok"] is True

    def test_rerun_blocks_when_media_dependency_missing(self, tmp_path: Path, _handler, monkeypatch):
        handler = _handler
        proj_dir = tmp_path / "input"
        proj_dir.mkdir()
        (proj_dir / "A.MP4").write_bytes(b"")
        handler._resolve_project_dir.return_value = proj_dir
        failed = {
            "ok": False,
            "required": ["ffmpeg", "ffprobe"],
            "ffmpeg": None,
            "ffprobe": None,
            "missing": ["ffmpeg", "ffprobe"],
            "detail": "未找到 ffmpeg、ffprobe",
        }
        monkeypatch.setattr("clio.ui.routes.run.preflight_config_media_deps", lambda *a, **k: failed)

        handle_post_rerun(handler, {}, {"video": "A.MP4", "task": "compress", "source": "original"})

        payload, status = handler._send_json.call_args.args
        assert status == 424
        assert payload["code"] == "media_dependency_missing"

    def test_all_rerun_does_not_require_existing_analysis(self, tmp_path: Path, _handler, monkeypatch):
        """新视频可以先分析，再由 all rerun 使用本次生成的分析结果。"""
        _allow_media_preflight(monkeypatch)
        handler = _handler
        handler._get_task_manager = lambda: _rerun_manager(tmp_path, monkeypatch)
        proj_dir = tmp_path / "input"
        proj_dir.mkdir()
        (proj_dir / "GL010695.MP4").write_bytes(b"")
        handler._resolve_project_dir.return_value = proj_dir

        handle_post_rerun(handler, {}, {"video": "GL010695.MP4", "task": "all", "source": "original"})

        payload = handler._send_json.call_args[0][0]
        assert payload["ok"] is True

    def test_edited_analysis_requires_confirmation_on_rerun(self, tmp_path: Path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore
        from clio.tasks._video_loader import save_selected_videos
        from clio.vmeta import VideoMeta

        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        monkeypatch.setattr("clio.ui.routes.run._run_rerun_task", lambda context: {"ok": True})
        handler, project_dir, _ = _managed_handler(tmp_path, manager)
        cfg = handler._get_config.return_value
        cfg.compressed_dir.mkdir(parents=True)
        cfg.texts_dir.mkdir(parents=True)
        original = project_dir / "A.mp4"
        compressed = cfg.compressed_dir / "001_A.mp4"
        original.write_bytes(b"source")
        compressed.write_bytes(b"compressed")
        VideoMeta.build(original, compressed, 10.0, 10.0).write(compressed)
        save_selected_videos(project_dir, [original])
        analysis = cfg.texts_dir / "001_A.json"
        analysis.write_text(
            json.dumps(
                {
                    "title": "A",
                    "source_file": "A.mp4",
                    "compressed_file": compressed.name,
                    "_lineage": "stale",
                    "_user_edited": True,
                }
            ),
            encoding="utf-8",
        )

        handle_post_rerun(
            handler,
            {},
            {"video": original.name, "task": "analyze", "source": "original", "index": "001"},
        )

        payload, status = handler._send_json.call_args.args
        assert status == 409
        assert payload["code"] == "artifact_overwrite_confirmation_required"
        assert payload["items"] == ["001_A.json"]
        assert manager.store.list() == []

    def test_edited_voiceover_requires_confirmation_on_rerun(self, tmp_path: Path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        monkeypatch.setattr("clio.ui.routes.run._run_rerun_task", lambda context: {"ok": True})
        handler, project_dir, _ = _managed_handler(tmp_path, manager)
        cfg = handler._get_config.return_value
        cfg.paths._project.output_dir = project_dir / "output"
        cfg.texts_dir.mkdir(parents=True)
        cfg.scripts_dir.mkdir(parents=True)
        original = project_dir / "A.mp4"
        original.write_bytes(b"source")
        (cfg.texts_dir / "001_A.json").write_text(
            json.dumps({"title": "A", "source_file": original.name}),
            encoding="utf-8",
        )
        voiceover = cfg.scripts_dir / "001_A_voiceover.json"
        voiceover.write_text(
            json.dumps({"voiceover": "edited", "_user_edited": True}),
            encoding="utf-8",
        )

        handle_post_rerun(
            handler,
            {},
            {"video": original.name, "task": "voiceover", "source": "original", "index": "001"},
        )

        payload, status = handler._send_json.call_args.args
        assert status == 409
        assert payload["code"] == "artifact_overwrite_confirmation_required"
        assert payload["items"] == [voiceover.name]
        assert manager.store.list() == []

    def test_confirmed_voiceover_overwrite_is_stored_on_rerun_task(self, tmp_path: Path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        monkeypatch.setattr("clio.ui.routes.run._run_rerun_task", lambda context: {"ok": True})
        handler, project_dir, _ = _managed_handler(tmp_path, manager)
        cfg = handler._get_config.return_value
        cfg.paths._project.output_dir = project_dir / "output"
        cfg.texts_dir.mkdir(parents=True)
        cfg.scripts_dir.mkdir(parents=True)
        original = project_dir / "A.mp4"
        original.write_bytes(b"source")
        (cfg.texts_dir / "001_A.json").write_text(
            json.dumps({"title": "A", "source_file": original.name}),
            encoding="utf-8",
        )
        (cfg.scripts_dir / "001_A_voiceover.json").write_text(
            json.dumps({"voiceover": "edited", "_user_edited": True}),
            encoding="utf-8",
        )

        handle_post_rerun(
            handler,
            {},
            {
                "video": original.name,
                "task": "voiceover",
                "source": "original",
                "index": "001",
                "confirm_artifact_overwrite": True,
            },
        )

        payload = handler._send_json.call_args.args[0]
        assert payload["ok"] is True
        task = manager.wait(payload["task_id"])
        assert task.input_data["confirm_artifact_overwrite"] is True


class TestManagedRunIntegration:
    def test_start_submits_managed_pipeline_and_returns_task_id(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.models import TaskKind, TaskStatus
        from clio.task_center.store import TaskStore

        _allow_media_preflight(monkeypatch)
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        captured = {}

        def worker(context):
            captured.update(context.input_data)
            return {"ok": True}

        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", worker)
        handler, project_dir, _ = _managed_handler(tmp_path, manager)

        handle_post_run_start(handler, {}, {"steps": ["compress", "analyze"], "files": ["A.mp4"]})

        payload = handler._send_json.call_args.args[0]
        task = manager.wait(payload["task_id"])
        assert payload["ok"] is True
        assert task.kind is TaskKind.PIPELINE
        assert task.status is TaskStatus.SUCCEEDED
        assert task.project_id == str(project_dir.resolve())
        assert captured["steps"] == ["compress", "analyze"]
        assert captured["files"] == ["A.mp4"]

    def test_duplicate_managed_run_returns_409(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        _allow_media_preflight(monkeypatch)
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        entered = threading.Event()
        release = threading.Event()

        def worker(context):
            entered.set()
            release.wait(timeout=2)

        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", worker)
        handler, _, _ = _managed_handler(tmp_path, manager)
        handle_post_run_start(handler, {}, {"steps": ["compress"]})
        assert entered.wait(timeout=2)
        handler._send_json.reset_mock()

        handle_post_run_start(handler, {}, {"steps": ["analyze"]})

        assert handler._send_json.call_args.args[1] == 409
        release.set()

    def test_busy_project_returns_409_before_artifact_probe(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        _allow_media_preflight(monkeypatch)
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        entered = threading.Event()
        release = threading.Event()

        def worker(context):
            entered.set()
            release.wait(timeout=2)

        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", worker)
        handler, _, _ = _managed_handler(tmp_path, manager)
        handle_post_run_start(handler, {}, {"steps": ["compress"]})
        assert entered.wait(timeout=2)
        handler._send_json.reset_mock()

        detector = MagicMock(return_value=None)
        monkeypatch.setattr("clio.ui.routes.run.artifact_overwrite_paths", detector)
        monkeypatch.setattr("clio.ui.routes.run.plan_overwrite_confirmation_required", lambda *a, **k: False)

        handle_post_run_start(handler, {}, {"steps": ["analyze"]})

        payload, status = handler._send_json.call_args.args
        assert status == 409
        assert payload["ok"] is False
        detector.assert_not_called()
        release.set()

    def test_duplicate_managed_run_race_returns_409(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        _allow_media_preflight(monkeypatch)
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        entered = threading.Event()
        release = threading.Event()

        def worker(context):
            entered.set()
            release.wait(timeout=2)

        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", worker)
        handler, _, _ = _managed_handler(tmp_path, manager)
        handle_post_run_start(handler, {}, {"steps": ["compress"]})
        assert entered.wait(timeout=2)

        monkeypatch.setattr("clio.ui.routes.run._active_managed_run", lambda manager, project_id: None)
        handler._send_json.reset_mock()
        handle_post_run_start(handler, {}, {"steps": ["analyze"]})

        assert handler._send_json.call_args.args[1] == 409
        release.set()

    def test_managed_cancel_targets_current_project_task(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.models import TaskStatus
        from clio.task_center.store import TaskStore

        _allow_media_preflight(monkeypatch)
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        entered = threading.Event()

        def worker(context):
            entered.set()
            while True:
                context.reporter.raise_if_cancelled()
                time.sleep(0.005)

        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", worker)
        handler, _, _ = _managed_handler(tmp_path, manager)
        handle_post_run_start(handler, {}, {"steps": ["compress"]})
        task_id = handler._send_json.call_args.args[0]["task_id"]
        assert entered.wait(timeout=2)
        handler._send_json.reset_mock()

        from clio.ui.routes.tasks import handle_post_task_cancel

        handle_post_task_cancel(handler, {}, {}, task_id)

        cancelled = manager.wait(task_id)
        assert cancelled.status is TaskStatus.CANCELLED
        assert handler._send_json.call_args.args[0]["task"]["id"] == task_id

    def test_pipeline_reporter_keeps_task_progress_without_file_projection(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.models import TaskKind, TaskStatus
        from clio.task_center.store import TaskStore
        from clio.ui.routes.run import _run_pipeline_task

        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"), recover_on_start=False)
        _, project_dir, output_dir = _managed_handler(tmp_path, manager)
        cfg = SimpleNamespace(paths=SimpleNamespace(output_dir=output_dir), plan=SimpleNamespace(use_transcripts=True))
        monkeypatch.setattr("clio.ui.routes.run.load_config", lambda *args, **kwargs: cfg)

        def pipeline(config, day_label, steps, tracker, **kwargs):
            tracker.update(phase="analyze", current=1, total=2, message="分析中")
            tracker.next(message="分析完成")
            tracker.done("完成")

        monkeypatch.setattr("clio.ui.routes.run.run_pipeline_steps", pipeline)
        manager.register(TaskKind.PIPELINE, _run_pipeline_task, cancellable=True)
        task = manager.submit(
            TaskKind.PIPELINE,
            "处理素材",
            project_id=str(project_dir.resolve()),
            project_path=str(project_dir.resolve()),
            input_data={"project_dir": str(project_dir.resolve()), "steps": ["analyze"]},
        )

        finished = manager.wait(task.id)
        assert finished.status is TaskStatus.SUCCEEDED
        assert finished.current == 2
        assert finished.total == 2
        assert not (output_dir / ".progress.json").exists()


class TestRunPipelineTask:
    """Cover _run_pipeline_task success/cancel/error paths via a real manager."""

    def _submit(self, tmp_path, monkeypatch, worker):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", worker)
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        _, project_dir, output_dir = _managed_handler(tmp_path, manager)
        cfg = SimpleNamespace(paths=SimpleNamespace(output_dir=output_dir), plan=SimpleNamespace(use_transcripts=True))
        monkeypatch.setattr("clio.ui.routes.run.load_config", lambda *args, **kwargs: cfg)
        return manager, project_dir

    def test_success_returns_result_and_writes_progress(self, tmp_path, monkeypatch):
        captured = {}

        def fake_pipeline(cfg, day_label, steps, tracker, **kwargs):
            captured["day_label"] = day_label
            captured["steps"] = steps
            captured["files"] = kwargs.get("files")
            captured["overwrite"] = kwargs.get("overwrite")
            captured["confirm_plan_overwrite"] = kwargs.get("confirm_plan_overwrite")
            captured["all_days"] = kwargs.get("all_days")
            return {"steps_run": 3}

        monkeypatch.setattr("clio.ui.routes.run.run_pipeline_steps", fake_pipeline)

        def fake_load_config(*args, **kwargs):
            return SimpleNamespace(
                paths=SimpleNamespace(output_dir=tmp_path / "out"),
                plan=SimpleNamespace(use_transcripts=True),
            )

        monkeypatch.setattr("clio.ui.routes.run.load_config", fake_load_config)
        context = SimpleNamespace(
            input_data={
                "project_dir": str(tmp_path),
                "day_label": "day1",
                "steps": ["compress"],
                "files": ["a.mp4"],
                "overwrite": True,
                "confirm_plan_overwrite": True,
                "all_days": True,
            },
            task=SimpleNamespace(project_path=str(tmp_path)),
            reporter=MagicMock(),
            cancel_event=None,
        )

        result = _run_pipeline_task(context)

        assert result == {"steps_run": 3}
        assert captured["day_label"] == "day1"
        assert captured["steps"] == ["compress"]
        assert captured["files"] == ["a.mp4"]
        assert captured["overwrite"] is True
        assert captured["confirm_plan_overwrite"] is True
        assert captured["all_days"] is True

    def test_cancelled_marks_tracker_and_reraises(self, tmp_path, monkeypatch):
        from clio.task_center.reporter import TaskCancelled

        events = []

        class FakeLegacy:
            def cancelled(self, msg=""):
                events.append(("cancelled", msg))

        def fake_pipeline(cfg, day_label, steps, tracker, **kw):
            raise TaskCancelled("任务已取消")

        monkeypatch.setattr("clio.ui.routes.run.run_pipeline_steps", fake_pipeline)
        monkeypatch.setattr(
            "clio.ui.routes.run.load_config",
            lambda *a, **k: SimpleNamespace(
                paths=SimpleNamespace(output_dir=tmp_path), plan=SimpleNamespace(use_transcripts=True)
            ),
        )

        context = SimpleNamespace(
            input_data={"project_dir": str(tmp_path)},
            task=SimpleNamespace(project_path=str(tmp_path)),
            reporter=MagicMock(),
            cancel_event=None,
        )

        with pytest.raises(TaskCancelled):
            _run_pipeline_task(context)

    def test_generic_error_logs_and_reraises(self, tmp_path, monkeypatch):

        def fake_pipeline(cfg, day_label, steps, tracker, **kw):
            raise ValueError("disk full")

        monkeypatch.setattr("clio.ui.routes.run.run_pipeline_steps", fake_pipeline)
        monkeypatch.setattr(
            "clio.ui.routes.run.load_config",
            lambda *a, **k: SimpleNamespace(
                paths=SimpleNamespace(output_dir=tmp_path), plan=SimpleNamespace(use_transcripts=True)
            ),
        )

        context = SimpleNamespace(
            input_data={"project_dir": str(tmp_path)},
            task=SimpleNamespace(project_path=str(tmp_path)),
            reporter=MagicMock(),
            cancel_event=None,
        )

        with pytest.raises(ValueError, match="disk full"):
            _run_pipeline_task(context)


class TestRunRerunTask:
    """Cover _run_rerun_task success and error branches."""

    def _make_context(self, tmp_path, task="compress", video="clip.mp4"):
        original = tmp_path / "original"
        original.mkdir(exist_ok=True)
        video_file = original / video
        video_file.write_bytes(b"fake")
        cfg = SimpleNamespace(
            paths=SimpleNamespace(output_dir=tmp_path / "out"),
            analyze=SimpleNamespace(skip_existing=True),
            plan=SimpleNamespace(use_transcripts=True),
        )
        (tmp_path / "out").mkdir(exist_ok=True)
        return SimpleNamespace(
            input_data={
                "project_dir": str(tmp_path),
                "task": task,
                "video_basename": video,
                "original_video": str(video_file),
            },
            task=SimpleNamespace(project_path=str(tmp_path)),
            reporter=MagicMock(),
            cancel_event=None,
        ), cfg

    def test_compress_success(self, tmp_path, monkeypatch):
        context, cfg = self._make_context(tmp_path, task="compress")
        calls = []
        monkeypatch.setattr("clio.ui.routes.run.load_config", lambda *a, **k: copy.deepcopy(cfg))
        monkeypatch.setattr("clio.ui.routes.run.run_compress_all", lambda *a, **kw: calls.append("compress"))

        result = _run_rerun_task(context)

        assert result == {"task": "compress", "video": "clip.mp4"}
        assert calls == ["compress"]

    def test_analyze_skips_existing_disabled_and_passes_overwrite_confirmation(self, tmp_path, monkeypatch):
        context, cfg = self._make_context(tmp_path, task="analyze")
        context.input_data["confirm_artifact_overwrite"] = True
        captured_cfgs = []
        monkeypatch.setattr("clio.ui.routes.run.load_config", lambda *a, **k: copy.deepcopy(cfg))

        def fake_analyze(config, *args, **kwargs):
            captured_cfgs.append((config, kwargs))

        monkeypatch.setattr("clio.ui.routes.run.run_analyze_all", fake_analyze)

        _run_rerun_task(context)

        assert captured_cfgs[0][0].analyze.skip_existing is False
        assert captured_cfgs[0][1]["confirm_artifact_overwrite"] is True

    def test_voiceover_uses_texts_json_and_passes_overwrite_confirmation(self, tmp_path, monkeypatch):
        context, cfg = self._make_context(tmp_path, task="voiceover")
        texts_json = tmp_path / "texts.json"
        texts_json.write_text("[]", encoding="utf-8")
        context.input_data["texts_json"] = str(texts_json)
        context.input_data["confirm_artifact_overwrite"] = True
        captured = {}
        monkeypatch.setattr("clio.ui.routes.run.load_config", lambda *a, **k: copy.deepcopy(cfg))

        def fake_scripts(config, *args, single_file=None, **kw):
            captured["single_file"] = single_file
            captured["confirm_artifact_overwrite"] = kw.get("confirm_artifact_overwrite")

        monkeypatch.setattr("clio.ui.routes.run.run_generate_scripts", fake_scripts)

        _run_rerun_task(context)

        assert captured["single_file"] == texts_json
        assert captured["confirm_artifact_overwrite"] is True

    def test_all_uses_analysis_path_created_by_current_rerun(self, tmp_path, monkeypatch):
        from clio.tasks._helpers import ClipRecord

        context, cfg = self._make_context(tmp_path, task="all")
        new_texts_txt = tmp_path / "new_title.txt"
        new_texts_json = new_texts_txt.with_suffix(".json")
        new_texts_json.write_text("{}", encoding="utf-8")
        captured = {}
        monkeypatch.setattr("clio.ui.routes.run.load_config", lambda *a, **k: copy.deepcopy(cfg))
        monkeypatch.setattr("clio.ui.routes.run.run_compress_all", lambda *a, **kw: None)
        monkeypatch.setattr(
            "clio.ui.routes.run.run_analyze_all",
            lambda *a, **kw: [
                ClipRecord(
                    index=1,
                    stem="001_new_title",
                    source_path=Path("source"),
                    text_path=new_texts_txt,
                )
            ],
        )

        def fake_scripts(config, *args, single_file=None, **kw):
            captured["single_file"] = single_file

        monkeypatch.setattr("clio.ui.routes.run.run_generate_scripts", fake_scripts)
        monkeypatch.setattr("clio.ui.routes.run.run_transcribe_one", lambda *a, **kw: {})

        _run_rerun_task(context)

        assert captured["single_file"] == new_texts_json

    def test_all_runs_in_pipeline_order(self, tmp_path, monkeypatch):
        from clio.tasks._helpers import ClipRecord

        context, cfg = self._make_context(tmp_path, task="all")
        texts_txt = tmp_path / "new_title.txt"
        texts_txt.with_suffix(".json").write_text("{}", encoding="utf-8")
        calls = []
        monkeypatch.setattr("clio.ui.routes.run.load_config", lambda *a, **k: copy.deepcopy(cfg))
        monkeypatch.setattr(
            "clio.ui.routes.run.run_compress_all",
            lambda *a, **kw: calls.append("compress"),
        )

        def fake_transcribe(*args, **kwargs):
            calls.append("transcribe")
            return {}

        def fake_analyze(*args, **kwargs):
            calls.append("analyze")
            return [
                ClipRecord(
                    index=1,
                    stem="001_new_title",
                    source_path=Path("source"),
                    text_path=texts_txt,
                )
            ]

        monkeypatch.setattr("clio.ui.routes.run.run_transcribe_one", fake_transcribe)
        monkeypatch.setattr("clio.ui.routes.run.run_analyze_all", fake_analyze)
        monkeypatch.setattr(
            "clio.ui.routes.run.run_generate_scripts",
            lambda *a, **kw: calls.append("voiceover"),
        )

        _run_rerun_task(context)

        assert calls == ["compress", "transcribe", "analyze", "voiceover"]

    def test_transcribe_whisper_missing_raises(self, tmp_path, monkeypatch):
        context, cfg = self._make_context(tmp_path, task="transcribe")
        monkeypatch.setattr("clio.ui.routes.run.load_config", lambda *a, **k: copy.deepcopy(cfg))
        monkeypatch.setattr("clio.transcribe.check_whisper", lambda: False)

        with pytest.raises(RuntimeError, match="faster-whisper"):
            _run_rerun_task(context)

    def test_transcribe_error_result_raises(self, tmp_path, monkeypatch):
        context, cfg = self._make_context(tmp_path, task="transcribe")
        monkeypatch.setattr("clio.ui.routes.run.load_config", lambda *a, **k: copy.deepcopy(cfg))
        monkeypatch.setattr("clio.transcribe.check_whisper", lambda: True)
        monkeypatch.setattr(
            "clio.ui.routes.run.run_transcribe_one",
            lambda *a, **kw: {"error": "audio decode failed"},
        )

        with pytest.raises(RuntimeError, match="audio decode failed"):
            _run_rerun_task(context)

    def test_generic_exception_logged_and_reraised(self, tmp_path, monkeypatch):
        context, cfg = self._make_context(tmp_path, task="compress")
        monkeypatch.setattr("clio.ui.routes.run.load_config", lambda *a, **k: copy.deepcopy(cfg))

        def fail(*a, **kw):
            raise OSError("ffmpeg crashed")

        monkeypatch.setattr("clio.ui.routes.run.run_compress_all", fail)

        with pytest.raises(OSError, match="ffmpeg crashed"):
            _run_rerun_task(context)

    def test_cancelled_marks_tracker_and_reraises(self, tmp_path, monkeypatch):
        from clio.task_center.reporter import TaskCancelled

        context, cfg = self._make_context(tmp_path, task="compress")
        monkeypatch.setattr("clio.ui.routes.run.load_config", lambda *a, **k: copy.deepcopy(cfg))

        def cancel(*a, **kw):
            raise TaskCancelled("任务已取消")

        monkeypatch.setattr("clio.ui.routes.run.run_compress_all", cancel)

        with pytest.raises(TaskCancelled):
            _run_rerun_task(context)


class TestManagedRerunSubmit:
    """Cover the managed rerun submission path (L707-738)."""

    def test_managed_rerun_submits_and_returns_task_id(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.models import TaskKind, TaskStatus
        from clio.task_center.store import TaskStore

        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))

        def worker(context):
            return {"task": context.input_data["task"]}

        monkeypatch.setattr("clio.ui.routes.run._run_rerun_task", worker)
        handler, project_dir, _ = _managed_handler(tmp_path, manager)

        # Set up minimal files so handle_post_rerun can resolve paths.
        original = project_dir / "clip.mp4"
        original.write_bytes(b"fake")
        comp_dir = tmp_path / "compressed"
        comp_dir.mkdir()
        comp_file = comp_dir / "clip.mp4"
        comp_file.write_bytes(b"fake compressed")

        cfg = SimpleNamespace(
            paths=SimpleNamespace(output_dir=tmp_path / "out"),
            analyze=SimpleNamespace(skip_existing=True),
            plan=SimpleNamespace(use_transcripts=True),
            compressed_dir=comp_dir,
            texts_dir=tmp_path / "texts",
        )
        (tmp_path / "out").mkdir(exist_ok=True)
        handler._get_config.return_value = cfg

        from unittest.mock import patch as mock_patch

        with (
            mock_patch(
                "clio.ui.services.file_service._find_original_for_compressed", return_value=str(original.resolve())
            ),
            mock_patch("clio.ui.routes.run._resolve_found_original", return_value=original.resolve()),
            mock_patch("clio.vmeta.VideoMeta.read", return_value=None),
        ):
            handle_post_rerun(handler, {}, {"video": "clip.mp4", "task": "analyze"})

        payload = handler._send_json.call_args.args[0]
        assert payload["ok"] is True, f"Expected ok=True, got {payload}"
        task_id = payload["task_id"]
        task = manager.wait(task_id)
        assert task.kind is TaskKind.RERUN
        assert task.status is TaskStatus.SUCCEEDED
        assert task.project_id == str(project_dir.resolve())

    def test_managed_rerun_duplicate_returns_409(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        entered = threading.Event()
        release = threading.Event()

        def blocking_worker(context):
            entered.set()
            release.wait(timeout=2)

        monkeypatch.setattr("clio.ui.routes.run._run_rerun_task", blocking_worker)
        handler, project_dir, _ = _managed_handler(tmp_path, manager)
        original = project_dir / "clip.mp4"
        original.write_bytes(b"fake")

        cfg = SimpleNamespace(
            paths=SimpleNamespace(output_dir=tmp_path / "out"),
            analyze=SimpleNamespace(skip_existing=True),
            plan=SimpleNamespace(use_transcripts=True),
            compressed_dir=tmp_path / "compressed",
            texts_dir=tmp_path / "texts",
        )
        (tmp_path / "out").mkdir(exist_ok=True)
        (tmp_path / "compressed").mkdir(exist_ok=True)
        (tmp_path / "texts").mkdir(exist_ok=True)
        handler._get_config.return_value = cfg

        from unittest.mock import patch as mock_patch

        with (
            mock_patch(
                "clio.ui.services.file_service._find_original_for_compressed", return_value=str(original.resolve())
            ),
            mock_patch("clio.ui.routes.run._resolve_found_original", return_value=original.resolve()),
            mock_patch("clio.vmeta.VideoMeta.read", return_value=None),
        ):
            handle_post_rerun(handler, {}, {"video": "clip.mp4", "task": "analyze"})

        payload = handler._send_json.call_args.args[0]
        assert payload["ok"] is True, f"First submit should succeed: {payload}"
        first_task_id = payload["task_id"]
        assert entered.wait(timeout=2)
        handler._send_json.reset_mock()

        with (
            mock_patch(
                "clio.ui.services.file_service._find_original_for_compressed", return_value=str(original.resolve())
            ),
            mock_patch("clio.ui.routes.run._resolve_found_original", return_value=original.resolve()),
            mock_patch("clio.vmeta.VideoMeta.read", return_value=None),
        ):
            handle_post_rerun(handler, {}, {"video": "clip.mp4", "task": "analyze"})

        assert handler._send_json.call_args.args[1] == 409
        release.set()
        manager.wait(first_task_id)

    def test_managed_rerun_race_returns_409(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore

        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        entered = threading.Event()
        release = threading.Event()

        def blocking_worker(context):
            entered.set()
            release.wait(timeout=2)

        monkeypatch.setattr("clio.ui.routes.run._run_rerun_task", blocking_worker)
        handler, project_dir, _ = _managed_handler(tmp_path, manager)
        original = project_dir / "clip.mp4"
        original.write_bytes(b"fake")

        cfg = SimpleNamespace(
            paths=SimpleNamespace(output_dir=tmp_path / "out"),
            analyze=SimpleNamespace(skip_existing=True),
            plan=SimpleNamespace(use_transcripts=True),
            compressed_dir=tmp_path / "compressed",
            texts_dir=tmp_path / "texts",
        )
        (tmp_path / "out").mkdir(exist_ok=True)
        (tmp_path / "compressed").mkdir(exist_ok=True)
        (tmp_path / "texts").mkdir(exist_ok=True)
        handler._get_config.return_value = cfg

        from unittest.mock import patch as mock_patch

        with (
            mock_patch(
                "clio.ui.services.file_service._find_original_for_compressed", return_value=str(original.resolve())
            ),
            mock_patch("clio.ui.routes.run._resolve_found_original", return_value=original.resolve()),
            mock_patch("clio.vmeta.VideoMeta.read", return_value=None),
        ):
            handle_post_rerun(handler, {}, {"video": "clip.mp4", "task": "analyze"})
            first_task_id = handler._send_json.call_args.args[0]["task_id"]
            assert entered.wait(timeout=2)
            handler._send_json.reset_mock()

            monkeypatch.setattr("clio.ui.routes.run._active_managed_run", lambda manager, project_id: None)
            handle_post_rerun(handler, {}, {"video": "clip.mp4", "task": "analyze"})

        assert handler._send_json.call_args.args[1] == 409
        release.set()
        manager.wait(first_task_id)


class TestManagedCancelErrors:
    """Cover managed task cancel behavior through the task API."""

    def test_cancel_completed_task_is_noop(self, tmp_path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.store import TaskStore
        from clio.ui.routes.tasks import handle_post_task_cancel

        _allow_media_preflight(monkeypatch)
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))

        def worker(context):
            return {}

        monkeypatch.setattr("clio.ui.routes.run._run_pipeline_task", worker)
        handler, _, _ = _managed_handler(tmp_path, manager)
        handle_post_run_start(handler, {}, {"steps": ["compress"]})
        task_id = handler._send_json.call_args.args[0]["task_id"]
        manager.wait(task_id)
        handler._send_json.reset_mock()

        handle_post_task_cancel(handler, {}, {}, task_id)

        payload = handler._send_json.call_args.args[0]
        assert payload["ok"] is True


class TestResolveFoundOriginal:
    """Cover _resolve_found_original path resolution branches."""

    def test_none_returns_none(self, tmp_path):
        assert _resolve_found_original(None, tmp_path) is None

    def test_empty_string_returns_none(self, tmp_path):
        assert _resolve_found_original("", tmp_path) is None

    def test_existing_absolute_path_resolved(self, tmp_path):
        video = tmp_path / "clip.mp4"
        video.write_bytes(b"fake")
        result = _resolve_found_original(str(video), tmp_path)
        assert result == video.resolve()

    def test_relative_path_resolved_against_proj_dir(self, tmp_path):
        video = tmp_path / "sub" / "clip.mp4"
        video.parent.mkdir(parents=True)
        video.write_bytes(b"fake")
        result = _resolve_found_original("sub/clip.mp4", tmp_path)
        assert result == video.resolve()

    def test_nonexistent_absolute_returns_none(self, tmp_path):
        assert _resolve_found_original(str(tmp_path / "ghost.mp4"), tmp_path) is None

    def test_videos_json_basename_match(self, tmp_path):
        original_dir = tmp_path / "original"
        original_dir.mkdir()
        video = original_dir / "trip_clip.mp4"
        video.write_bytes(b"fake")

        (tmp_path / "videos.json").write_text(json.dumps([str(video.resolve())]), encoding="utf-8")

        # Pass just the basename; not a real file relative to proj_dir.
        result = _resolve_found_original("trip_clip.mp4", tmp_path)
        assert result == video.resolve()

    def test_videos_json_no_match_returns_none(self, tmp_path):
        (tmp_path / "videos.json").write_text(json.dumps(["/elsewhere/gone.mp4"]), encoding="utf-8")
        result = _resolve_found_original("gone.mp4", tmp_path)
        assert result is None
