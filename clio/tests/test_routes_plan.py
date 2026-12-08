"""Tests for clio/ui/routes/plan.py — plan/cut route handlers."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from clio.ui.handler_protocol import HandlerProtocol
from clio.ui.routes.plan import (
    handle_delete_plan,
    handle_get_cut_orphaned_backups,
    handle_get_plan,
    handle_get_plan_preview_media,
    handle_get_plans,
    handle_post_cut,
    handle_post_cut_restore_backups,
    handle_post_plan_readiness,
    handle_put_plan,
)
from clio.ui.services.file_service import ArtifactConflictError, content_version, version_headers


def _mock_plans_cfg(handler: MagicMock, plans_dir: Path, proj_dir: Path | None = None) -> None:
    handler._resolve_project_dir.return_value = proj_dir or plans_dir.parent
    cfg = MagicMock()
    cfg.plans_dir = plans_dir
    handler._get_config.return_value = cfg


class TestHandleGetPlans:
    def test_no_plans_dir(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()

        with patch("clio.ui.routes.plan.discover_day_labels", return_value=[]):
            handle_get_plans(handler, {})

        handler._send_json.assert_called_once_with({"plans": [], "available_days": []})

    def test_lists_plans(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        plans_dir.mkdir(parents=True)
        (plans_dir / "day1_plan.json").write_bytes(b"{}")
        (plans_dir / "day2_plan.json").write_bytes(b"{}")
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()

        with patch("clio.ui.routes.plan.discover_day_labels", return_value=["day1", "day2"]):
            handle_get_plans(handler, {})

        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        payload = args[0][0]
        assert len(payload["plans"]) == 2
        assert payload["plans"][0]["day_label"] == "day1"
        assert payload["available_days"] == ["day1", "day2"]

    def test_custom_plans_subdir(self, tmp_path: Path):
        handler = MagicMock()
        custom = tmp_path / "output" / "my_plans"
        custom.mkdir(parents=True)
        (custom / "day1_plan.json").write_bytes(b"{}")
        _mock_plans_cfg(handler, custom, tmp_path)
        handler._send_json = MagicMock()

        with patch("clio.ui.routes.plan.discover_day_labels", return_value=["day3"]):
            handle_get_plans(handler, {})

        payload = handler._send_json.call_args[0][0]
        assert len(payload["plans"]) == 1
        assert payload["plans"][0]["day_label"] == "day1"
        assert "my_plans" in payload["plans"][0]["path"]
        assert payload["available_days"] == ["day3"]

    def test_returns_analyzed_days_before_any_plan_exists(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()

        with patch("clio.ui.routes.plan.discover_day_labels", return_value=["day1", "day4"]):
            handle_get_plans(handler, {})

        payload = handler._send_json.call_args[0][0]
        assert payload == {"plans": [], "available_days": ["day1", "day4"]}


class TestHandleGetPlan:
    def test_forbidden_day(self):
        handler = MagicMock()
        handler._send_json = MagicMock()

        handle_get_plan(handler, {"day": ["../secret"]})

        handler._send_json.assert_called_once_with({"error": "forbidden"}, 403)

    def test_not_found(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()

        handle_get_plan(handler, {"day": ["day1"]})

        args = handler._send_json.call_args
        assert "规划文件不存在" in args[0][0]["error"]
        assert args[0][1] == 404

    @patch("clio.ui.routes.plan.read_with_version")
    def test_found_with_version_header(self, mock_read, tmp_path: Path):
        version = "0123456789abcdef"
        data = json.dumps({"plan": "test"}).encode("utf-8")
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        plans_dir.mkdir(parents=True)
        (plans_dir / "day1_plan.json").write_bytes(data)
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_bytes = MagicMock()
        mock_read.return_value = (data, version)

        handle_get_plan(handler, {"day": ["day1"]})

        handler._send_bytes.assert_called_once_with(
            data,
            "application/json; charset=utf-8",
            extra_headers=version_headers(version),
        )

    def test_found_with_sanitized_filename(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        plans_dir.mkdir(parents=True)
        (plans_dir / "Ep2_-_agnes-3-flash_plan.json").write_text(json.dumps({"plan": "test"}), encoding="utf-8")
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_bytes = MagicMock()

        handle_get_plan(handler, {"day": ["Ep2 - agnes-3-flash"]})

        handler._send_bytes.assert_called_once()
        assert b"test" in handler._send_bytes.call_args[0][0]


class TestHandleDeletePlan:
    def test_forbidden_day(self):
        handler = MagicMock()
        handler._send_json = MagicMock()

        handle_delete_plan(handler, {"day": ["../secret"]})

        handler._send_json.assert_called_once_with({"ok": False, "error": "forbidden"}, 403)

    def test_not_found(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()

        handle_delete_plan(handler, {"day": ["day1"]})

        args = handler._send_json.call_args
        assert "规划文件不存在" in args[0][0]["error"]
        assert args[0][1] == 404

    def test_deletes_only_requested_plan(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        plans_dir.mkdir(parents=True)
        (plans_dir / "day1_plan.json").write_bytes(b"{}")
        (plans_dir / "day1_plan.md").write_text("day one", encoding="utf-8")
        (plans_dir / "day2_plan.json").write_bytes(b"{}")
        (plans_dir / "day2_plan.md").write_text("day two", encoding="utf-8")
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()

        handle_delete_plan(handler, {"day": ["day1"]})

        assert not (plans_dir / "day1_plan.json").exists()
        assert not (plans_dir / "day1_plan.md").exists()
        assert (plans_dir / "day2_plan.json").is_file()
        assert (plans_dir / "day2_plan.md").is_file()
        payload = handler._send_json.call_args[0][0]
        assert payload["ok"] is True
        assert payload["day_label"] == "day1"
        assert payload["path"].endswith("day1_plan.json")

    def test_delete_backs_up_json_and_markdown(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        plans_dir.mkdir(parents=True)
        (plans_dir / "day1_plan.json").write_text('{"title": "edited"}', encoding="utf-8")
        (plans_dir / "day1_plan.md").write_text("# edited", encoding="utf-8")
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()

        handle_delete_plan(handler, {"day": ["day1"]})

        json_backups = list(plans_dir.glob("day1_plan.json.bak.*"))
        md_backups = list(plans_dir.glob("day1_plan.md.bak.*"))
        assert len(json_backups) == 1
        assert len(md_backups) == 1
        assert json_backups[0].read_text(encoding="utf-8") == '{"title": "edited"}'
        assert md_backups[0].read_text(encoding="utf-8") == "# edited"
        payload = handler._send_json.call_args[0][0]
        assert sorted(payload["backups"]) == sorted([str(json_backups[0]), str(md_backups[0])])

    def test_delete_keeps_artifacts_when_backup_fails(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        plans_dir.mkdir(parents=True)
        plan = plans_dir / "day1_plan.json"
        markdown = plans_dir / "day1_plan.md"
        plan.write_bytes(b"{}")
        markdown.write_text("# plan", encoding="utf-8")
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()

        with patch("clio.ui.routes.plan.backup_artifacts", side_effect=OSError("disk full")):
            handle_delete_plan(handler, {"day": ["day1"]})

        assert plan.is_file()
        assert markdown.is_file()
        assert handler._send_json.call_args[0][1] == 500
        assert "disk full" in handler._send_json.call_args[0][0]["error"]

    def test_custom_plans_subdir(self, tmp_path: Path):
        handler = MagicMock()
        custom = tmp_path / "output" / "storyboard"
        custom.mkdir(parents=True)
        (custom / "day1_plan.json").write_bytes(b"{}")
        _mock_plans_cfg(handler, custom, tmp_path)
        handler._send_json = MagicMock()

        handle_delete_plan(handler, {"day": ["day1"]})

        assert not (custom / "day1_plan.json").exists()
        assert handler._send_json.call_args[0][0]["ok"] is True

    def test_deletes_sanitized_filename(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        plans_dir.mkdir(parents=True)
        (plans_dir / "Ep2_-_agnes-3-flash_plan.json").write_bytes(b"{}")
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()

        handle_delete_plan(handler, {"day": ["Ep2 - agnes-3-flash"]})

        assert not (plans_dir / "Ep2_-_agnes-3-flash_plan.json").exists()
        assert handler._send_json.call_args[0][0]["ok"] is True


class TestHandlePutPlan:
    def test_forbidden_day(self):
        handler = MagicMock()
        handler._send_json = MagicMock()
        handle_put_plan(handler, {"day": ["../evil"]}, {"test": True})
        handler._send_json.assert_called_once_with({"ok": False, "error": "forbidden"}, 403)

    def test_saves_plan(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()

        handle_put_plan(handler, {"day": ["day1"]}, {"title": "test plan"})

        handler._send_json.assert_called_once()
        saved = plans_dir / "day1_plan.json"
        assert saved.is_file()
        data = json.loads(saved.read_text(encoding="utf-8"))
        assert data["title"] == "test plan"
        assert "_schema_version" in data
        payload = handler._send_json.call_args.args[0]
        version = content_version(saved.read_bytes())
        assert payload["version"] == version
        assert handler._send_json.call_args.kwargs["extra_headers"] == version_headers(version)

    def test_marks_saved_plan_as_user_edited_and_keeps_extras(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()

        handle_put_plan(
            handler,
            {"day": ["day1"]},
            {"title": "edited plan", "_lineage": "abc", "custom": 1},
        )

        data = json.loads((plans_dir / "day1_plan.json").read_text(encoding="utf-8"))
        assert data["title"] == "edited plan"
        assert data["_user_edited"] is True
        assert data["_user_edited_at"]
        assert data["_lineage"] == "abc"
        assert data["custom"] == 1

    def test_saves_plan_with_if_match(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()
        old_version = "aaaaaaaaaaaaaaaa"
        new_version = "bbbbbbbbbbbbbbbb"

        with (
            patch("clio.ui.routes.plan.request_version", return_value=old_version) as mock_request,
            patch("clio.ui.routes.plan.save_with_version", return_value=new_version) as mock_save,
        ):
            handle_put_plan(handler, {"day": ["day1"]}, {"title": "test plan"})

        mock_request.assert_called_once_with(handler)
        saved_path, saved_data, expected_version = mock_save.call_args.args
        assert saved_path == plans_dir / "day1_plan.json"
        assert json.loads(saved_data)["title"] == "test plan"
        assert expected_version == old_version
        handler._send_json.assert_called_once_with(
            {"ok": True, "path": str(saved_path), "version": new_version},
            extra_headers=version_headers(new_version),
        )

    def test_stale_version_returns_conflict(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()
        current = "cccccccccccccccc"

        with (
            patch("clio.ui.routes.plan.request_version", return_value="dddddddddddddddd"),
            patch(
                "clio.ui.routes.plan.save_with_version",
                side_effect=ArtifactConflictError(current),
            ),
        ):
            handle_put_plan(handler, {"day": ["day1"]}, {"title": "test plan"})

        payload, status = handler._send_json.call_args.args
        assert status == 409
        assert payload["ok"] is False
        assert payload["code"] == "artifact_conflict"
        assert payload["current_version"] == current
        assert handler._send_json.call_args.kwargs["extra_headers"] == version_headers(current)

    def test_saves_to_custom_plans_subdir(self, tmp_path: Path):
        handler = MagicMock()
        custom = tmp_path / "output" / "storyboard"
        _mock_plans_cfg(handler, custom, tmp_path)
        handler._send_json = MagicMock()

        handle_put_plan(handler, {"day": ["day1"]}, {"title": "custom"})

        saved = custom / "day1_plan.json"
        assert saved.is_file()
        assert (tmp_path / "output" / "plans" / "day1_plan.json").exists() is False

    def test_saves_plan_with_sanitized_filename(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()

        handle_put_plan(handler, {"day": ["Ep2 - agnes-3-flash"]}, {"title": "test plan"})

        handler._send_json.assert_called_once()
        assert handler._send_json.call_args[0][0]["ok"] is True
        assert (plans_dir / "Ep2_-_agnes-3-flash_plan.json").is_file()
        assert not (plans_dir / "Ep2 - agnes-3-flash_plan.json").exists()


class TestHandlePutPlanValidation:
    def test_rejects_invalid_timeline(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()
        body = {
            "day_title": "d",
            "sequence": [{"index": "001", "use_timeline": "99:99-00:00"}],
        }
        handle_put_plan(handler, {"day": ["day1"]}, body)
        args = handler._send_json.call_args
        assert args[0][1] == 400
        assert args[0][0]["ok"] is False
        assert args[0][0]["issues"]

    def test_saves_normalized_plan_with_schema(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()
        body = {
            "day_title": "d",
            "sequence": [{"index": "001", "use_timeline": "00:00-00:10", "title": "t"}],
        }
        handle_put_plan(handler, {"day": ["day1"]}, body)
        handler._send_json.assert_called_once()
        assert handler._send_json.call_args[0][0]["ok"] is True
        saved = json.loads((plans_dir / "day1_plan.json").read_text(encoding="utf-8"))
        assert saved["sequence"][0]["index"] == "001"
        assert "_schema_version" in saved
        assert saved["total_estimated_sec"] == 10

    def test_recalculates_total_estimated_sec_on_save(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()
        body = {
            "day_title": "d",
            "total_estimated_sec": 999,
            "sequence": [
                {"index": "001", "use_timeline": "00:00-00:10"},
                {"index": "002", "use_timeline": "00:10-00:15.5"},
            ],
        }
        handle_put_plan(handler, {"day": ["day1"]}, body)
        saved = json.loads((plans_dir / "day1_plan.json").read_text(encoding="utf-8"))
        assert saved["total_estimated_sec"] == 15.5

    def test_saves_zero_total_when_no_timeline_is_present(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()
        body = {
            "day_title": "d",
            "total_estimated_sec": 180,
            "sequence": [{"index": "001", "use_timeline": ""}],
        }
        handle_put_plan(handler, {"day": ["day1"]}, body)
        saved = json.loads((plans_dir / "day1_plan.json").read_text(encoding="utf-8"))
        assert saved["total_estimated_sec"] == 0


class TestHandlePostPlanReadiness:
    def test_readiness_with_inline_plan_empty_sequence(self, tmp_path: Path):
        handler = MagicMock()
        handler._resolve_project_dir.return_value = tmp_path
        cfg = MagicMock()
        cfg.plans_dir = tmp_path / "plans"
        cfg.compressed_dir = tmp_path / "compressed"
        cfg.texts_dir = tmp_path / "texts"
        cfg.compressed_dir.mkdir()
        cfg.texts_dir.mkdir()
        cfg.project_dir = None
        handler._get_config.return_value = cfg
        handler._send_json = MagicMock()
        handle_post_plan_readiness(
            handler,
            {},
            {"day": "day1", "plan": {"day_title": "d", "sequence": []}},
        )
        payload = handler._send_json.call_args[0][0]
        assert payload["ok"] is False
        assert payload["errors"]

    def test_readiness_flags_short_cut_against_target_duration(self, tmp_path: Path, monkeypatch):
        handler = MagicMock()
        handler._resolve_project_dir.return_value = tmp_path
        cfg = MagicMock()
        cfg.plans_dir = tmp_path / "plans"
        cfg.plan.target_duration_sec = 180
        handler._get_config.return_value = cfg
        handler._send_json = MagicMock()
        plan = {
            "day_title": "d",
            "total_estimated_sec": 60,
            "sequence": [
                {
                    "index": "001",
                    "title": "t",
                    "reason": "r",
                    "use_timeline": "00:00-01:00",
                    "voiceover_hint": "v",
                }
            ],
        }
        monkeypatch.setattr("clio.ui.routes.plan.collect_project_indices", lambda _cfg: ({"001"}, set()))
        monkeypatch.setattr("clio.ui.routes.plan.collect_project_media_durations", lambda _cfg: {"001": 120.0})

        handle_post_plan_readiness(handler, {}, {"day": "day1", "plan": plan})

        payload = handler._send_json.call_args[0][0]
        codes = {issue["code"] for issue in payload["warnings"]}
        assert "duration_short" in codes

    def test_readiness_includes_project_analysis_timeline_warnings(self, tmp_path: Path, monkeypatch):
        handler = MagicMock()
        handler._resolve_project_dir.return_value = tmp_path
        cfg = MagicMock()
        cfg.plans_dir = tmp_path / "plans"
        handler._get_config.return_value = cfg
        handler._send_json = MagicMock()
        plan = {
            "day_title": "d",
            "total_estimated_sec": 10,
            "sequence": [
                {
                    "index": "001",
                    "title": "t",
                    "reason": "r",
                    "use_timeline": "00:00-00:10",
                    "voiceover_hint": "v",
                }
            ],
        }
        monkeypatch.setattr("clio.ui.routes.plan.collect_project_indices", lambda _cfg: ({"001"}, set()))
        monkeypatch.setattr("clio.ui.routes.plan.collect_project_media_durations", lambda _cfg: {"001": 20.0})
        monkeypatch.setattr(
            "clio.ui.routes.plan.collect_project_analysis_timelines",
            lambda _cfg: {"1": []},
        )

        handle_post_plan_readiness(handler, {}, {"day": "day1", "plan": plan})

        payload = handler._send_json.call_args[0][0]
        assert payload["ok"] is True
        assert any(issue["code"] == "analysis_timeline_empty" for issue in payload["warnings"])


class TestHandlePostCut:
    def test_invalid_source(self):
        handler = MagicMock()
        handler._send_json = MagicMock()
        handle_post_cut(handler, {}, {"source": "invalid"})
        handler._send_json.assert_called_once_with({"ok": False, "error": "source must be compressed|original"}, 400)

    def test_missing_media_dependency_blocks_before_task_submit(self, tmp_path: Path, monkeypatch):
        plans = tmp_path / "plans"
        plans.mkdir()
        (plans / "day1_plan.json").write_text(json.dumps({"sequence": []}), encoding="utf-8")
        cfg = MagicMock()
        cfg.plans_dir = plans
        handler = MagicMock()
        handler._resolve_project_dir.return_value = tmp_path
        handler._get_config.return_value = cfg
        handler._get_task_manager = MagicMock()
        failed = {
            "ok": False,
            "required": ["ffmpeg", "ffprobe"],
            "ffmpeg": None,
            "ffprobe": None,
            "missing": ["ffmpeg"],
            "detail": "未找到 ffmpeg",
        }
        monkeypatch.setattr("clio.ui.routes.plan.preflight_config_media_deps", lambda *a, **k: failed)

        # Plan validation is bypassed so this test isolates the dependency gate.
        monkeypatch.setattr("clio.ui.routes.plan.readiness_block_payload", lambda *a, **k: None)
        monkeypatch.setattr("clio.ui.routes.plan.collect_project_indices", lambda cfg: (set(), set()))
        monkeypatch.setattr("clio.ui.routes.plan.resolve_cut_output_dir", lambda *a: tmp_path / "cuts")
        monkeypatch.setattr("clio.ui.routes.plan.list_existing_cut_videos", lambda *a: [])

        handle_post_cut(handler, {}, {"day_label": "day1", "source": "compressed", "force": True})

        payload, status = handler._send_json.call_args.args
        assert status == 424
        assert payload["code"] == "media_dependency_missing"
        assert handler._get_task_manager.call_count == 0

    def test_non_string_day_label_returns_400(self):
        """day_label must be str (same as run routes); list/dict must not TypeError → 500."""
        handler = MagicMock()
        handler._send_json = MagicMock()
        handle_post_cut(handler, {}, {"day_label": ["day1"], "source": "compressed"})
        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        payload = args[0][0]
        status = args[0][1] if len(args[0]) > 1 else None
        assert status == 400
        assert payload.get("ok") is False
        assert "day_label" in payload.get("error", "")

    @pytest.mark.parametrize("output_dir", [123, {"path": "cuts"}, ["cuts"], True])
    def test_non_string_output_dir_returns_400(self, output_dir):
        handler = MagicMock()
        handler._send_json = MagicMock()

        handle_post_cut(
            handler,
            {},
            {"day_label": "day1", "source": "compressed", "output_dir": output_dir},
        )

        payload, status = handler._send_json.call_args.args
        assert status == 400
        assert payload == {"ok": False, "error": "output_dir must be a string"}
        handler._get_config.assert_not_called()

    def test_existing_output_returns_409_without_overwrite(self, tmp_path: Path):
        from clio.config import AppConfig
        from clio.config.models import (
            AnalyzeConfig,
            GlobalConfig,
            GlobalPathsConfig,
            NamingConfig,
            PlanConfig,
            ProjectConfig,
            ProjectPathsConfig,
            ScriptConfig,
        )

        plans = tmp_path / "plans"
        plans.mkdir()
        plan = {
            "day_title": "d",
            "sequence": [{"index": "001", "title": "A", "use_timeline": "00:00-00:05", "reason": "r"}],
        }
        (plans / "day1_plan.json").write_text(json.dumps(plan), encoding="utf-8")
        # Provide a compressed video so index 001 is discoverable (empty scan now
        # means "media missing" and would 400 before reaching the overwrite check).
        comp_dir = tmp_path / "compressed"
        comp_dir.mkdir()
        (comp_dir / "001_A.mp4").write_bytes(b"x")
        cuts = tmp_path / "cuts" / "day1"
        cuts.mkdir(parents=True)
        (cuts / "old.mp4").write_bytes(b"\x00")

        cfg = AppConfig(
            global_cfg=GlobalConfig(
                paths=GlobalPathsConfig(),
                naming=NamingConfig(index_width=3),
            ),
            project_cfg=ProjectConfig(
                paths=ProjectPathsConfig(output_dir=tmp_path),
                analyze=AnalyzeConfig(
                    skip_existing=True,
                    texts_subdir="texts",
                    compressed_subdir="compressed",
                ),
                script=ScriptConfig(scripts_subdir="scripts"),
                plan=PlanConfig(plans_subdir="plans"),
            ),
            project_dir=tmp_path,
        )
        handler = MagicMock()
        handler._resolve_project_dir.return_value = tmp_path
        handler._get_config.return_value = cfg
        handler._send_json = MagicMock()

        ffmpeg = tmp_path / "ffmpeg"
        ffprobe = tmp_path / "ffprobe"
        ffmpeg.write_bytes(b"fake ffmpeg")
        ffprobe.write_bytes(b"fake ffprobe")
        cfg.global_cfg.paths.ffmpeg = str(ffmpeg)
        cfg.global_cfg.paths.ffprobe = str(ffprobe)

        handle_post_cut(handler, {}, {"day_label": "day1", "source": "compressed", "overwrite": False, "force": True})
        args = handler._send_json.call_args
        payload = args[0][0]
        status = args[0][1] if len(args[0]) > 1 else args[1].get("status") if args[1] else None
        # status may be positional second arg
        if status is None and len(handler._send_json.call_args.args) > 1:
            status = handler._send_json.call_args.args[1]
        assert status == 409
        assert payload["code"] == "cut_output_exists"
        assert payload["count"] == 1
        assert "old.mp4" in payload["files"]

    def test_managed_cut_returns_task_id(self, tmp_path: Path, monkeypatch):
        from clio.task_center.manager import TaskManager
        from clio.task_center.models import TaskKind, TaskStatus
        from clio.task_center.store import TaskStore

        monkeypatch.setattr("clio.ui.routes.plan.preflight_config_media_deps", lambda *a, **k: {"ok": True})
        project_dir = tmp_path / "project"
        plans_dir = tmp_path / "plans"
        output_dir = tmp_path / "cuts" / "day1"
        project_dir.mkdir()
        plans_dir.mkdir()
        output_dir.mkdir(parents=True)
        plan = {
            "day_title": "d",
            "sequence": [{"index": "001", "title": "A", "use_timeline": "00:00-00:05", "reason": "r"}],
        }
        (plans_dir / "day1_plan.json").write_text(json.dumps(plan), encoding="utf-8")
        cfg = MagicMock()
        cfg.plans_dir = plans_dir
        manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
        handler = MagicMock()
        handler.config_path = None
        handler._resolve_project_dir.return_value = project_dir
        handler._get_config.return_value = cfg
        handler._get_task_manager = lambda: manager
        captured = {}

        def worker(context):
            captured.update(context.input_data)
            return {"clip_count": 1}

        monkeypatch.setattr("clio.ui.routes.plan._run_cut_task", worker)
        monkeypatch.setattr("clio.ui.routes.plan.collect_project_indices", lambda cfg: ({"001"}, set()))
        monkeypatch.setattr("clio.ui.routes.plan.readiness_block_payload", lambda result, force: None)
        monkeypatch.setattr("clio.ui.routes.plan.resolve_cut_output_dir", lambda *args: output_dir)
        monkeypatch.setattr("clio.ui.routes.plan.list_existing_cut_videos", lambda path: [])

        handle_post_cut(handler, {}, {"day_label": "day1", "source": "compressed"})

        payload = handler._send_json.call_args.args[0]
        task = manager.wait(payload["task_id"])
        assert payload["started"] is True
        assert task.kind is TaskKind.CUT_EXPORT
        assert task.status is TaskStatus.SUCCEEDED
        assert captured["day_label"] == "day1"


class TestOrphanedCutBackupRoutes:
    def test_get_lists_backups(self, tmp_path: Path):
        day = tmp_path / "cuts" / "day1"
        day.mkdir(parents=True)
        (day / "a.mp4.clio_bak").write_bytes(b"old")
        handler = MagicMock()
        handler._get_project_output.return_value = tmp_path
        handler._send_json = MagicMock()
        handle_get_cut_orphaned_backups(handler, {})
        payload = handler._send_json.call_args[0][0]
        assert payload["count"] == 1
        assert payload["items"][0]["name"] == "a.mp4"

    def test_post_restores(self, tmp_path: Path):
        day = tmp_path / "cuts" / "day1"
        day.mkdir(parents=True)
        bak = day / "a.mp4.clio_bak"
        bak.write_bytes(b"old")
        (day / "a.mp4").write_bytes(b"partial")
        handler = MagicMock()
        handler._get_project_output.return_value = tmp_path
        handler._send_json = MagicMock()
        handle_post_cut_restore_backups(handler, {}, {"keep_target": False})
        payload = handler._send_json.call_args[0][0]
        assert payload["ok"] is True
        assert payload["count"] == 1
        assert (day / "a.mp4").read_bytes() == b"old"
        assert not bak.exists()

    def test_post_coexist_returns_conflict_409(self, tmp_path: Path):
        day = tmp_path / "cuts" / "day1"
        day.mkdir(parents=True)
        bak = day / "a.mp4.clio_bak"
        bak.write_bytes(b"old")
        (day / "a.mp4").write_bytes(b"newcut")
        handler = MagicMock()
        handler._get_project_output.return_value = tmp_path
        handler._send_json = MagicMock()
        handle_post_cut_restore_backups(handler, {}, {})
        status = handler._send_json.call_args[0][1]
        payload = handler._send_json.call_args[0][0]
        assert status == 409
        assert payload["ok"] is False
        assert len(payload["conflicts"]) == 1
        assert (day / "a.mp4").read_bytes() == b"newcut"
        assert bak.exists()

    def test_post_coexist_keep_new(self, tmp_path: Path):
        day = tmp_path / "cuts" / "day1"
        day.mkdir(parents=True)
        bak = day / "a.mp4.clio_bak"
        bak.write_bytes(b"old")
        (day / "a.mp4").write_bytes(b"newcut")
        handler = MagicMock()
        handler._get_project_output.return_value = tmp_path
        handler._send_json = MagicMock()
        handle_post_cut_restore_backups(handler, {}, {"keep_target": True})
        payload = handler._send_json.call_args[0][0]
        assert payload["ok"] is True
        assert payload["count"] == 1
        assert (day / "a.mp4").read_bytes() == b"newcut"
        assert not bak.exists()


def _raise_unsafe_path(*args, **kwargs):
    raise ValueError("path escapes root")


class TestPlanRoutesRejectUnsafePaths:
    def test_get_plan_forbidden_when_root_escapes(self, tmp_path: Path, monkeypatch):
        handler = MagicMock()
        _mock_plans_cfg(handler, tmp_path / "output" / "plans", tmp_path)
        handler._send_json = MagicMock()
        monkeypatch.setattr("clio.ui.routes.plan.validate_within_root", _raise_unsafe_path)

        handle_get_plan(handler, {"day": ["day1"]})

        handler._send_json.assert_called_once_with({"error": "forbidden"}, 403)

    def test_put_plan_forbidden_when_root_escapes(self, tmp_path: Path, monkeypatch):
        handler = MagicMock()
        _mock_plans_cfg(handler, tmp_path / "output" / "plans", tmp_path)
        handler._send_json = MagicMock()
        monkeypatch.setattr("clio.ui.routes.plan.validate_within_root", _raise_unsafe_path)

        handle_put_plan(handler, {"day": ["day1"]}, {"title": "t"})

        handler._send_json.assert_called_once_with({"ok": False, "error": "forbidden"}, 403)

    def test_preview_media_forbidden_when_root_escapes(self, tmp_path: Path, monkeypatch):
        handler = MagicMock()
        _mock_plans_cfg(handler, tmp_path / "output" / "plans", tmp_path)
        handler._send_json = MagicMock()
        monkeypatch.setattr("clio.ui.routes.plan.validate_within_root", _raise_unsafe_path)

        handle_get_plan_preview_media(handler, {"day": ["day1"]})

        handler._send_json.assert_called_once_with({"ok": False, "error": "forbidden"}, 403)


def _raise_value_error(message: str):
    def _raiser(*args, **kwargs):
        raise ValueError(message)

    return _raiser


class TestPlanPreviewMediaValidation:
    def test_resolves_sanitized_plan_for_unsanitized_day(self, tmp_path: Path):
        handler = MagicMock()
        output_dir = tmp_path / "output"
        plans_dir = output_dir / "plans"
        plans_dir.mkdir(parents=True)
        (plans_dir / "Ep2_-_agnes-3-flash_plan.json").write_text(json.dumps({"sequence": []}), encoding="utf-8")
        cfg = MagicMock()
        cfg.plans_dir = plans_dir
        cfg.paths.output_dir = output_dir
        handler._resolve_project_dir.return_value = tmp_path
        handler._get_config.return_value = cfg
        handler._send_json = MagicMock()

        handle_get_plan_preview_media(handler, {"day": ["Ep2 - agnes-3-flash"]})

        payload = handler._send_json.call_args.args[0]
        assert payload["ok"] is True
        assert payload["day"] == "Ep2_-_agnes-3-flash"

    def test_invalid_plan_json_returns_400(self, tmp_path: Path):
        handler = MagicMock()
        plans_dir = tmp_path / "output" / "plans"
        plans_dir.mkdir(parents=True)
        (plans_dir / "day1_plan.json").write_text("{broken", encoding="utf-8")
        _mock_plans_cfg(handler, plans_dir, tmp_path)
        handler._send_json = MagicMock()

        handle_get_plan_preview_media(handler, {"day": ["day1"]})

        payload, status = handler._send_json.call_args.args
        assert status == 400
        assert payload["ok"] is False


class TestRunCutTask:
    def test_reports_clip_count(self, tmp_path: Path, monkeypatch):
        from clio.ui.routes.plan import _run_cut_task

        monkeypatch.setattr("clio.ui.routes.plan.load_config", lambda *a, **k: MagicMock())
        monkeypatch.setattr("clio.ui.routes.plan.run_cut_all", lambda *a, **k: ["a.mp4", "b.mp4"])
        context = SimpleNamespace(
            input_data={"project_dir": str(tmp_path), "day_label": "day2"},
            task=SimpleNamespace(project_path=None),
            reporter=MagicMock(),
            cancel_event=threading.Event(),
        )

        assert _run_cut_task(context) == {"clip_count": 2, "artifact": "cuts"}

    def test_raises_when_cancelled(self, tmp_path: Path, monkeypatch):
        from clio.task_center.reporter import TaskCancelled
        from clio.ui.routes.plan import _run_cut_task

        monkeypatch.setattr("clio.ui.routes.plan.load_config", lambda *a, **k: MagicMock())
        monkeypatch.setattr("clio.ui.routes.plan.run_cut_all", lambda *a, **k: [])
        cancel_event = threading.Event()
        cancel_event.set()
        context = SimpleNamespace(
            input_data={"project_dir": str(tmp_path)},
            task=SimpleNamespace(project_path=None),
            reporter=MagicMock(),
            cancel_event=cancel_event,
        )

        with pytest.raises(TaskCancelled):
            _run_cut_task(context)


def _prepare_cut_project(tmp_path: Path, monkeypatch) -> tuple[MagicMock, Any, Path]:
    from clio.task_center.manager import TaskManager
    from clio.task_center.store import TaskStore

    monkeypatch.setattr("clio.ui.routes.plan.preflight_config_media_deps", lambda *a, **k: {"ok": True})
    project_dir = tmp_path / "project"
    plans_dir = tmp_path / "plans"
    output_dir = tmp_path / "cuts" / "day1"
    project_dir.mkdir()
    plans_dir.mkdir()
    output_dir.mkdir(parents=True)
    plan = {
        "day_title": "d",
        "sequence": [{"index": "001", "title": "A", "use_timeline": "00:00-00:05", "reason": "r"}],
    }
    (plans_dir / "day1_plan.json").write_text(json.dumps(plan), encoding="utf-8")
    cfg = MagicMock()
    cfg.plans_dir = plans_dir
    manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"))
    handler = MagicMock()
    handler.config_path = None
    handler._resolve_project_dir.return_value = project_dir
    handler._get_config.return_value = cfg
    handler._get_task_manager = lambda: manager
    handler._send_json = MagicMock()
    monkeypatch.setattr("clio.ui.routes.plan.collect_project_indices", lambda cfg: ({"001"}, set()))
    monkeypatch.setattr("clio.ui.routes.plan.readiness_block_payload", lambda result, force: None)
    monkeypatch.setattr("clio.ui.routes.plan.resolve_cut_output_dir", lambda *args: output_dir)
    monkeypatch.setattr("clio.ui.routes.plan.list_existing_cut_videos", lambda path: [])
    monkeypatch.setattr("clio.ui.routes.plan._run_cut_task", lambda context: {"clip_count": 0})
    return handler, manager, output_dir


class TestHandlePostCutValidation:
    def test_defaults_reencode_to_true(self, tmp_path: Path, monkeypatch):
        handler, manager, _output = _prepare_cut_project(tmp_path, monkeypatch)
        captured: dict = {}

        def worker(context):
            captured.update(context.input_data)
            return {"clip_count": 1}

        monkeypatch.setattr("clio.ui.routes.plan._run_cut_task", worker)
        handle_post_cut(handler, {}, {"day_label": "day1", "source": "compressed"})

        payload = cast(dict[str, Any], handler._send_json.call_args.args[0])
        manager.wait(payload["task_id"])
        assert captured["reencode"] is True

    def test_rejects_non_bool_reencode(self):
        handler = MagicMock()
        handler._send_json = MagicMock()
        handle_post_cut(handler, {}, {"day_label": "day1", "reencode": "yes"})
        handler._send_json.assert_called_once_with({"ok": False, "error": "reencode must be a boolean"}, 400)

    def test_rejects_non_bool_force(self):
        handler = MagicMock()
        handler._send_json = MagicMock()
        handle_post_cut(handler, {}, {"day_label": "day1", "force": "yes"})
        handler._send_json.assert_called_once_with({"ok": False, "error": "force must be a boolean"}, 400)

    def test_rejects_non_bool_overwrite(self):
        handler = MagicMock()
        handler._send_json = MagicMock()
        handle_post_cut(handler, {}, {"day_label": "day1", "overwrite": "yes"})
        handler._send_json.assert_called_once_with({"ok": False, "error": "overwrite must be a boolean"}, 400)

    def test_rejects_unsafe_output_dir(self, monkeypatch):
        handler = MagicMock()
        handler._resolve_project_dir.return_value = Path("/tmp/project")
        handler._get_config.return_value = MagicMock()
        handler._send_json = MagicMock()
        monkeypatch.setattr(
            "clio.ui.routes.plan.resolve_cut_output_dir", _raise_value_error("output_dir escapes project")
        )

        handle_post_cut(handler, {}, {"day_label": "day1", "source": "compressed"})

        payload, status = handler._send_json.call_args.args
        assert status == 400
        assert "escapes" in payload["error"]

    def test_missing_plan_file_returns_404(self, tmp_path: Path, monkeypatch):
        handler = MagicMock()
        handler._resolve_project_dir.return_value = tmp_path
        cfg = MagicMock()
        cfg.plans_dir = tmp_path / "plans"
        handler._get_config.return_value = cfg
        handler._send_json = MagicMock()
        monkeypatch.setattr("clio.ui.routes.plan.resolve_cut_output_dir", lambda *a: tmp_path / "cuts")

        handle_post_cut(handler, {}, {"day_label": "day1", "source": "compressed"})

        payload, status = handler._send_json.call_args.args
        assert status == 404
        assert "规划文件不存在" in payload["error"]

    def test_invalid_plan_json_returns_400(self, tmp_path: Path, monkeypatch):
        plans = tmp_path / "plans"
        plans.mkdir()
        (plans / "day1_plan.json").write_text("{broken", encoding="utf-8")
        handler = MagicMock()
        handler._resolve_project_dir.return_value = tmp_path
        cfg = MagicMock()
        cfg.plans_dir = plans
        handler._get_config.return_value = cfg
        handler._send_json = MagicMock()
        monkeypatch.setattr("clio.ui.routes.plan.resolve_cut_output_dir", lambda *a: tmp_path / "cuts")

        handle_post_cut(handler, {}, {"day_label": "day1", "source": "compressed"})

        _, status = handler._send_json.call_args.args
        assert status == 400

    def test_blocked_by_readiness_returns_400(self, tmp_path: Path, monkeypatch):
        plans = tmp_path / "plans"
        plans.mkdir()
        (plans / "day1_plan.json").write_text(json.dumps({"sequence": []}), encoding="utf-8")
        handler = MagicMock()
        handler._resolve_project_dir.return_value = tmp_path
        cfg = MagicMock()
        cfg.plans_dir = plans
        handler._get_config.return_value = cfg
        handler._send_json = MagicMock()
        monkeypatch.setattr("clio.ui.routes.plan.resolve_cut_output_dir", lambda *a: tmp_path / "cuts")
        monkeypatch.setattr("clio.ui.routes.plan.collect_project_indices", lambda cfg: (set(), set()))
        monkeypatch.setattr(
            "clio.ui.routes.plan.readiness_block_payload", lambda result, force: {"ok": False, "error": "blocked"}
        )

        handle_post_cut(handler, {}, {"day_label": "day1", "source": "compressed"})

        payload, status = handler._send_json.call_args.args
        assert status == 400
        assert payload["error"] == "blocked"

    def test_conflict_when_active_cut_task(self, tmp_path: Path, monkeypatch):
        handler, _manager, _output = _prepare_cut_project(tmp_path, monkeypatch)
        monkeypatch.setattr("clio.ui.routes.plan._active_cut_task", lambda manager, project_id: object())

        handle_post_cut(handler, {}, {"day_label": "day1", "source": "compressed"})

        payload, status = handler._send_json.call_args.args
        assert status == 409
        assert payload["ok"] is False

    def test_already_running_returns_409(self, tmp_path: Path, monkeypatch):
        from clio.task_center.manager import TaskAlreadyRunningError

        handler, manager, _output = _prepare_cut_project(tmp_path, monkeypatch)

        def _raise(*args, **kwargs):
            raise TaskAlreadyRunningError("busy")

        monkeypatch.setattr(manager, "submit", _raise)

        handle_post_cut(handler, {}, {"day_label": "day1", "source": "compressed"})

        payload, status = handler._send_json.call_args.args
        assert status == 409
        assert payload["ok"] is False


class _LegacyState:
    def __init__(self):
        self.job_lock = threading.Lock()
        self.job_thread = None
        self.job_cancel_event = threading.Event()


class _LegacyCutHandler:
    def __init__(self, cfg, project_dir: Path, state: _LegacyState):
        self.config_path = None
        self._cfg = cfg
        self._project_dir = project_dir
        self._state = state
        self.responses: list[tuple[dict, int]] = []

    def _resolve_project_dir(self, qs):
        return self._project_dir

    def _get_config(self, proj_dir):
        return self._cfg

    def _get_state(self, key):
        return self._state

    def _send_json(self, data, status=200):
        self.responses.append((data, status))


class TestLegacyCutThread:
    def _prepare(self, tmp_path: Path, monkeypatch, run_cut) -> _LegacyCutHandler:
        monkeypatch.setattr("clio.ui.routes.plan.preflight_config_media_deps", lambda *a, **k: {"ok": True})
        monkeypatch.setattr("clio.ui.routes.plan.collect_project_indices", lambda cfg: ({"001"}, set()))
        monkeypatch.setattr("clio.ui.routes.plan.readiness_block_payload", lambda result, force: None)
        monkeypatch.setattr("clio.ui.routes.plan.resolve_cut_output_dir", lambda *a: tmp_path / "cuts" / "day1")
        monkeypatch.setattr("clio.ui.routes.plan.list_existing_cut_videos", lambda path: [])
        monkeypatch.setattr("clio.ui.routes.plan.run_cut_all", run_cut)
        plans_dir = tmp_path / "plans"
        plans_dir.mkdir()
        (plans_dir / "day1_plan.json").write_text(
            json.dumps({"day_title": "d", "sequence": [{"index": "001", "use_timeline": "00:00-00:05"}]}),
            encoding="utf-8",
        )
        cfg = MagicMock()
        cfg.plans_dir = plans_dir
        state = _LegacyState()
        handler = _LegacyCutHandler(cfg, tmp_path, state)
        handler._state = state
        return handler

    def test_runs_in_background_thread(self, tmp_path: Path, monkeypatch):
        calls: list[dict[str, Any]] = []

        def run_cut(*args, **kwargs):
            calls.append(kwargs)
            return []

        handler = self._prepare(tmp_path, monkeypatch, run_cut)

        handle_post_cut(cast(HandlerProtocol, handler), {}, {"day_label": "day1", "source": "compressed"})

        payload, _ = handler.responses[-1]
        assert payload["started"] is True
        assert "task_id" not in payload
        deadline = time.time() + 5
        while handler._state.job_thread is not None and time.time() < deadline:
            time.sleep(0.01)
        assert calls

    def test_swallows_worker_errors(self, tmp_path: Path, monkeypatch):
        def _boom(*args, **kwargs):
            raise RuntimeError("cut failed")

        handler = self._prepare(tmp_path, monkeypatch, _boom)

        handle_post_cut(cast(HandlerProtocol, handler), {}, {"day_label": "day1", "source": "compressed"})

        deadline = time.time() + 5
        while handler._state.job_thread is not None and time.time() < deadline:
            time.sleep(0.01)
        assert handler._state.job_thread is None


class TestHandlePostPlanReadinessValidation:
    def test_forbidden_day(self):
        handler = MagicMock()
        handler._send_json = MagicMock()
        handle_post_plan_readiness(handler, {}, {"day": "../x"})
        handler._send_json.assert_called_once_with({"ok": False, "error": "forbidden"}, 403)

    def test_missing_plan_file_returns_404(self, tmp_path: Path):
        handler = MagicMock()
        handler._resolve_project_dir.return_value = tmp_path
        cfg = MagicMock()
        cfg.plans_dir = tmp_path / "plans"
        handler._get_config.return_value = cfg
        handler._send_json = MagicMock()

        handle_post_plan_readiness(handler, {}, {"day": "day1"})

        payload, status = handler._send_json.call_args.args
        assert status == 404
        assert payload["errors"][0]["code"] == "plan_missing"

    def test_invalid_plan_json_returns_400(self, tmp_path: Path):
        plans = tmp_path / "plans"
        plans.mkdir()
        (plans / "day1_plan.json").write_text("{broken", encoding="utf-8")
        handler = MagicMock()
        handler._resolve_project_dir.return_value = tmp_path
        cfg = MagicMock()
        cfg.plans_dir = plans
        handler._get_config.return_value = cfg
        handler._send_json = MagicMock()

        handle_post_plan_readiness(handler, {}, {"day": "day1"})

        _, status = handler._send_json.call_args.args
        assert status == 400


class TestManagedTaskManagerLookup:
    def test_returns_none_without_task_manager(self):
        from clio.ui.routes.plan import _managed_task_manager

        assert _managed_task_manager(MagicMock(spec=[])) is None

    def test_returns_none_for_foreign_manager(self):
        from clio.ui.routes.plan import _managed_task_manager

        handler = MagicMock()
        handler._get_task_manager.return_value = "not-a-manager"
        assert _managed_task_manager(handler) is None


class TestRestoreBackupsValidation:
    def test_rejects_non_list_paths(self):
        handler = MagicMock()
        handler._send_json = MagicMock()

        handle_post_cut_restore_backups(handler, {}, {"paths": "a.mp4"})

        payload, status = handler._send_json.call_args.args
        assert status == 400
        assert payload == {"ok": False, "error": "paths must be a list"}
