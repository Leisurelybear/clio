"""Focused regressions for review rows R-40, C-03 and PQ-13."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

from clio.analyze import extend_plan_key_moment_coverage, plan_validation_issues
from clio.compress import format_analysis_compress_advice
from clio.config import load_project_config
from clio.config.models import (
    AnalyzeConfig,
    AppConfig,
    GlobalConfig,
    GlobalPathsConfig,
    NamingConfig,
    ProjectConfig,
    ProjectPathsConfig,
    ProjectWhisperConfig,
    ScriptConfig,
)
from clio.cut import parse_time_range
from clio.prompt_overrides import format_prompt_template
from clio.prompts import PLAN_PROMPT
from clio.tasks._video_loader import save_selected_videos
from clio.ui.routes.config_routes import handle_get_config_project, handle_put_config_project
from clio.ui.services.run_preview import build_run_preview


def _config(project_dir: Path, output_dir: Path, *, media_resolution: str = "medium") -> AppConfig:
    return AppConfig(
        global_cfg=GlobalConfig(paths=GlobalPathsConfig(), naming=NamingConfig(index_width=3)),
        project_cfg=ProjectConfig(
            paths=ProjectPathsConfig(output_dir=output_dir),
            analyze=AnalyzeConfig(
                compressed_subdir="compressed",
                texts_subdir="texts",
                skip_existing=True,
                media_resolution=media_resolution,
            ),
            script=ScriptConfig(scripts_subdir="scripts"),
            whisper=ProjectWhisperConfig(transcripts_subdir="transcripts"),
        ),
        project_dir=project_dir,
    )


def _handler(tmp_path: Path, proj_dir: Path) -> MagicMock:
    from clio.ui.services.config_cache import ConfigCache

    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump({"paths": {"output_dir": "./out"}, "compress": {"fps": 15}}),
        encoding="utf-8",
    )

    class _HandlerClass(MagicMock):
        _config_cache = ConfigCache(config_path)

    handler = _HandlerClass()
    handler.config_path = config_path
    handler.project_dir = tmp_path
    handler._resolve_project_dir.return_value = proj_dir
    handler._send_json = MagicMock()
    return handler


# ---------------------------------------------------------------------------
# R-40 — offline baselines are not pending compression
# ---------------------------------------------------------------------------


def test_preview_ignores_missing_source_baseline(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    output_dir = tmp_path / "output"
    project_dir.mkdir()
    available = project_dir / "present.mp4"
    available.write_bytes(b"video")
    offline = project_dir / "unplugged_drive.mp4"  # intentionally never created
    save_selected_videos(project_dir, [offline, available])
    config = _config(project_dir, output_dir)

    preview = build_run_preview(config, steps=["compress"], force=False, use_transcripts=True)

    row = preview["steps"][0]
    assert row["total"] == 1
    assert row["will_run"] == 1
    assert row["by_build_preview"] is True
    assert row["source_path"] == [str(available)]
    assert row["missing_source_path"] == [str(offline)]
    assert row["warnings"] and "1" in row["warnings"][0]
    assert preview["input"]["count"] == 2  # the allowlist still records both entries
    assert preview["totals"]["will_run"] == 1


def test_preview_pauses_when_every_selected_source_is_offline(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    offline = project_dir / "unplugged.mp4"
    save_selected_videos(project_dir, [offline])
    config = _config(project_dir, tmp_path / "output")

    preview = build_run_preview(config, steps=["compress"], force=False, use_transcripts=True)

    row = preview["steps"][0]
    assert row["total"] == 0
    assert row["will_run"] == 0
    assert row["paused"] is True
    assert row["source_path"] == []
    assert row["missing_source_path"] == [str(offline)]
    assert row["warnings"]

    stage = next(stage for stage in preview["stages"] if stage["key"] == "source_prep")
    assert stage["status"] == "blocked"


# ---------------------------------------------------------------------------
# C-03 — compression advice is visible at save time and in preview
# ---------------------------------------------------------------------------


def test_bad_compress_combination_warns_on_save_get_and_preview(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    handler = _handler(tmp_path, project_dir)
    payload = {"analyze": {"media_resolution": "high"}, "compress": {"max_width": 640}}

    handle_put_config_project(handler, {}, payload)

    saved = handler._send_json.call_args[0][0]
    assert saved["ok"] is True
    assert saved["warnings"]
    assert "1280" in saved["warnings"][0]
    on_disk = yaml.safe_load((project_dir / "project.yaml").read_text(encoding="utf-8"))
    assert "advice" not in on_disk.get("plan", {})

    handle_get_config_project(handler, {})
    advice = handler._send_json.call_args[0][0]["plan"]["advice"]
    assert advice == saved["warnings"]
    assert format_analysis_compress_advice(media_resolution="high", max_width=640, fps=15) == advice

    config = _config(project_dir, tmp_path / "output", media_resolution="high")
    assert config.project_cfg is not None
    config.project_cfg.compress.max_width = 640
    preview = build_run_preview(config, steps=["compress"], force=False, use_transcripts=True)
    assert preview["plan_advice"] == advice
    assert preview["warnings"] == advice


# ---------------------------------------------------------------------------
# PQ-13 — configurable minimum segment duration and key-moment coverage
# ---------------------------------------------------------------------------


def test_min_segment_sec_saves_and_loads_as_float(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    handler = _handler(tmp_path, project_dir)

    handle_put_config_project(handler, {}, {"plan": {"min_segment_sec": "2.5"}})

    assert handler._send_json.call_args[0][0]["ok"] is True
    saved = yaml.safe_load((project_dir / "project.yaml").read_text(encoding="utf-8"))
    assert saved["plan"]["min_segment_sec"] == 2.5
    loaded = load_project_config(project_dir, config_path=handler.config_path)
    assert loaded is not None
    assert loaded.plan.min_segment_sec == 2.5


def test_min_segment_sec_rejects_zero(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    handler = _handler(tmp_path, project_dir)

    handle_put_config_project(handler, {}, {"plan": {"min_segment_sec": 0}})

    response = handler._send_json.call_args[0][0]
    assert response["ok"] is False
    assert "plan.min_segment_sec" in response["error"]
    assert not (project_dir / "project.yaml").exists()


def test_plan_prompt_formats_configured_minimum_with_default() -> None:
    values: dict[str, Any] = {
        "clips_json": "[]",
        "max_clips": 1,
        "max_segments": 1,
        "target_duration_sec": 60,
        "example_index": "001",
    }
    explicit = format_prompt_template("vlog_plan", PLAN_PROMPT, **values, min_segment_sec=2.5)
    default = format_prompt_template("vlog_plan", PLAN_PROMPT, **values)

    assert "2.5 秒" in explicit
    assert "{min_segment_sec}" not in explicit
    assert "3.0 秒" in default


def test_short_draft_segment_is_flagged_and_partial_moment_is_extended() -> None:
    clip = {
        "index": "001",
        "timeline": [{"start": "00:00", "end": "00:30"}],
        "key_moments": [{"start": "00:08", "end": "00:15", "title": "moment", "score": 5}],
    }
    plan = {
        "day_title": "day1",
        "sequence": [
            {"index": "001", "use_timeline": "00:00-00:01"},
            {"index": "001", "use_timeline": "00:10-00:12"},
        ],
    }

    issues = plan_validation_issues(plan, [clip], 0.0, min_segment_sec=3.0)
    assert any("第 1 段" in issue and "3" in issue for issue in issues)

    extended = extend_plan_key_moment_coverage(plan, [clip])
    assert parse_time_range(extended["sequence"][0]["use_timeline"]) == pytest.approx((0.0, 1.0))
    assert parse_time_range(extended["sequence"][1]["use_timeline"]) == pytest.approx((8.0, 15.0))
