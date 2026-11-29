"""Focused regression tests for review rows R-11 through R-18."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from clio.config import AppConfig
from clio.config.models import (
    AnalyzeConfig,
    GlobalConfig,
    GlobalPathsConfig,
    NamingConfig,
    PlanConfig,
    ProjectConfig,
    ProjectPathsConfig,
    ProjectWhisperConfig,
    ScriptConfig,
)


def _config(tmp_path: Path) -> AppConfig:
    output = tmp_path / "output"
    output.mkdir(parents=True, exist_ok=True)
    (output / "texts").mkdir(exist_ok=True)
    (output / "compressed").mkdir(exist_ok=True)
    return AppConfig(
        global_cfg=GlobalConfig(
            paths=GlobalPathsConfig(ffmpeg="ffmpeg", ffprobe="ffprobe"),
            naming=NamingConfig(index_width=3),
        ),
        project_cfg=ProjectConfig(
            paths=ProjectPathsConfig(output_dir=tmp_path / "output"),
            analyze=AnalyzeConfig(
                skip_existing=True,
                texts_subdir="texts",
                compressed_subdir="compressed",
            ),
            script=ScriptConfig(scripts_subdir="scripts"),
            plan=PlanConfig(plans_subdir="plans"),
            whisper=ProjectWhisperConfig(transcripts_subdir="transcripts"),
        ),
        project_dir=tmp_path / "videos",
    )


# ------------------------------- R-11 --------------------------------------


def test_r11_label_failure_leaves_no_partial_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from clio.tasks.label import run_label_videos

    cfg = _config(tmp_path)
    cfg.paths.output_dir.mkdir(parents=True, exist_ok=True)
    font = tmp_path / "arial.ttf"
    font.write_bytes(b"font")
    (cfg.texts_dir / "001_clip.json").write_text(json.dumps({"index": 1}), encoding="utf-8")
    (cfg.compressed_dir / "001_clip.mp4").write_bytes(b"video")

    def fake_ffmpeg(args: list[str], *a: object, **kw: object) -> None:
        Path(args[-1]).write_bytes(b"partial")  # mid-write failure
        raise RuntimeError("encode interrupted")

    monkeypatch.setattr("clio.tasks.label.resolve_binary", lambda *a: "ffmpeg")
    monkeypatch.setattr("clio.tasks.label.resolve_drawtext_font", lambda: font)
    monkeypatch.setattr("clio.tasks.label.run_ffmpeg", fake_ffmpeg)

    with pytest.raises(RuntimeError, match="encode interrupted"):
        run_label_videos(cfg)

    out = cfg.paths.output_dir / "labeled" / "001_clip_labeled.mp4"
    assert not out.exists()
    assert not out.with_name(f"{out.name}.part").exists()


# ------------------------------- R-12 --------------------------------------


def _write_trip_plan(cfg: AppConfig, days: list[str]) -> Path:
    cfg.plans_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.plans_dir / "trip_plan.json"
    path.write_text(
        json.dumps({"schema_version": 1, "days": [{"day_label": day} for day in days]}),
        encoding="utf-8",
    )
    return path


def test_r12_cancel_keeps_existing_three_day_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from clio.tasks.plan import run_plan_all_days

    cfg = _config(tmp_path)
    path = _write_trip_plan(cfg, ["day1", "day2", "day3"])
    cancel = threading.Event()

    def fake_plan(config: AppConfig, day_label: str = "day1", **kwargs: object) -> dict:
        if day_label == "day2":
            cancel.set()
        return {"day_title": day_label, "sequence": [], "theme": "", "total_estimated_sec": 0}

    monkeypatch.setattr(
        "clio.tasks.plan._discover_day_labels_with_errors", lambda config: (["day1", "day2", "day3"], [])
    )
    monkeypatch.setattr("clio.tasks.plan.run_plan_vlog", fake_plan)

    run_plan_all_days(cfg, cancel_event=cancel)

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert [day["day_label"] for day in saved["days"]] == ["day1", "day2", "day3"]


def test_r12_partial_regeneration_merges_existing_days(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from clio.tasks.plan import run_plan_all_days

    cfg = _config(tmp_path)
    path = _write_trip_plan(cfg, ["day1", "day2", "day3"])
    monkeypatch.setattr("clio.tasks.plan._discover_day_labels_with_errors", lambda config: (["day1"], []))
    monkeypatch.setattr(
        "clio.tasks.plan.run_plan_vlog",
        lambda config, day_label="day1", **kwargs: {"day_title": "new day1", "sequence": [{"a": 1}]},
    )

    run_plan_all_days(cfg)

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert [day["day_label"] for day in saved["days"]] == ["day1", "day2", "day3"]
    assert saved["days"][0]["day_title"] == "new day1"


# ------------------------------- R-13 --------------------------------------


def test_r13_cached_run_does_not_reprobe_capture_dates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json as json_module

    from clio.tasks.analyze import _build_day_labels, _clear_capture_date_cache

    cfg = _config(tmp_path)
    first = tmp_path / "20261108_090000.mp4"
    second = tmp_path / "20261109_090000.mp4"
    for path in (first, second):
        path.write_bytes(b"video")
    items = [
        (tmp_path / "001_a.mp4", first, "001"),
        (tmp_path / "002_b.mp4", second, "002"),
        (tmp_path / "003_b_copy.mp4", second, "003"),  # same original -> one probe
    ]
    probes: list[str] = []

    def fake_probe(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        source = Path(cmd[-1])
        probes.append(source.name)
        date = "2026-11-08T09:00:00Z" if source == first else "2026-11-09T09:00:00Z"
        return SimpleNamespace(stdout=json_module.dumps({"format": {"tags": {"creation_time": date}}}))

    monkeypatch.setattr("clio.tasks.analyze.resolve_binary", lambda *a: "ffprobe")
    monkeypatch.setattr("clio.tasks.analyze.run_probe", fake_probe)
    _clear_capture_date_cache()

    first_labels = _build_day_labels(cfg, items)
    assert len(probes) == 2
    second_labels = _build_day_labels(cfg, items)
    assert second_labels == first_labels
    assert len(probes) == 2  # cache hit: no additional ffprobe


# ------------------------------- R-14 --------------------------------------


def test_r14_file_scoped_plan_run_is_not_retryable(tmp_path: Path) -> None:
    from clio.ui.routes.run import _RunStartOptions

    common: dict[str, Any] = {
        "proj_dir": tmp_path,
        "config_path": None,
        "cfg": None,
        "day_label": "day1",
        "all_days": False,
        "overwrite": False,
        "confirm_plan_overwrite": False,
        "confirm_artifact_overwrite": False,
        "confirm_legacy_audio_removal": False,
        "confirm_analysis_rerun": False,
        "context_override": None,
        "task_prompts": None,
    }
    scoped_plan = _RunStartOptions(steps=["plan", "analyze"], files_list=["001_clip.mp4"], **common)
    assert scoped_plan.retryable is False
    scoped_analyze = _RunStartOptions(steps=["analyze"], files_list=["001_clip.mp4"], **common)
    assert scoped_analyze.retryable is True


def test_r14_explicit_confirm_allows_pipeline_retry_gate(tmp_path: Path) -> None:
    from clio.ui.routes.run import _prepare_pipeline_retry
    from clio.ui.services.run_recovery import pipeline_config_fingerprint

    cfg = _config(tmp_path)
    task = SimpleNamespace(
        project_path=str(tmp_path),
        input_data={
            "config_path": None,
            "project_dir": str(tmp_path),
            "steps": ["plan"],
            "files": ["001_clip.mp4"],
            "confirm": True,
            "run_config_fingerprint": pipeline_config_fingerprint(cfg),
        },
    )
    data = _prepare_pipeline_retry(task, cfg)
    assert data["confirm_plan_overwrite"] is True
    assert data["resume"] is True


# ------------------------------- R-15 --------------------------------------


def test_r15_rerun_transcribe_updates_numbered_transcript(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from clio.tasks.transcribe import run_transcribe_one
    from clio.vmeta import VideoMeta

    cfg = _config(tmp_path)
    cfg.paths.output_dir.mkdir(parents=True, exist_ok=True)
    original = tmp_path / "videos" / "GL010683.mp4"
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_bytes(b"original")
    compressed = cfg.compressed_dir / "001_GL010683.mp4"
    compressed.write_bytes(b"compressed")
    VideoMeta.build(original, compressed, 10.0, 10.0).write(compressed)

    wav = tmp_path / "fake.wav"
    wav.write_bytes(b"wav")
    monkeypatch.setattr(
        "clio.tasks.transcribe.check_asr_ready",
        lambda *a, **kw: SimpleNamespace(ready=True, display_name="stub", error=None),
    )
    monkeypatch.setattr("clio.tasks.transcribe._extract_audio", lambda *a, **kw: wav)
    monkeypatch.setattr("clio.tasks.transcribe.resolve_binary", lambda *a: "ffmpeg")
    monkeypatch.setattr("clio.tasks.transcribe._get_video_duration", lambda *a: 10.0)
    monkeypatch.setattr(
        "clio.tasks.transcribe.transcribe_audio",
        lambda *a, **kw: [{"start": 0.0, "end": 1.0, "text": "hello"}],
    )

    result = run_transcribe_one(cfg, original)

    assert "error" not in result
    numbered = cfg.transcripts_dir / "001_GL010683_transcript.json"
    assert numbered.is_file()
    assert json.loads(numbered.read_text(encoding="utf-8"))["source_stem"] == "001_GL010683"
    assert not (cfg.transcripts_dir / "GL010683_transcript.json").exists()


# ------------------------ R-16 / R-17 / R-18 -------------------------------


def _rerun_context(tmp_path: Path, task: str, *, use_transcripts: bool = True) -> SimpleNamespace:
    original = tmp_path / "original"
    original.mkdir(exist_ok=True)
    video = original / "clip.mp4"
    video.write_bytes(b"fake")
    (tmp_path / "out").mkdir(exist_ok=True)
    return SimpleNamespace(
        input_data={
            "project_dir": str(tmp_path),
            "task": task,
            "video_basename": "clip.mp4",
            "original_video": str(video),
            "use_transcripts": use_transcripts,
        },
        task=SimpleNamespace(project_path=str(tmp_path)),
        reporter=MagicMock(),
        cancel_event=None,
    )


def test_r16_analyze_failure_makes_rerun_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from clio.ui.routes.run import _run_rerun_task

    context = _rerun_context(tmp_path, "analyze")
    captured: dict[str, object] = {}

    def failing_analyze(*args: object, **kwargs: object) -> None:
        captured.update(kwargs)
        raise RuntimeError("AI provider failed")

    def fake_config(*args: object, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            paths=SimpleNamespace(output_dir=tmp_path / "out"),
            analyze=SimpleNamespace(skip_existing=True),
            plan=SimpleNamespace(use_transcripts=True),
        )

    monkeypatch.setattr("clio.ui.routes.run.load_config", fake_config)
    monkeypatch.setattr("clio.ui.routes.run.run_analyze_all", failing_analyze)

    with pytest.raises(RuntimeError, match="AI provider failed"):
        _run_rerun_task(context)
    assert captured["strict"] is True


def test_r17_rerun_forwards_use_transcripts_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from clio.ui.routes.run import _run_rerun_task

    context = _rerun_context(tmp_path, "analyze", use_transcripts=False)
    captured: dict[str, object] = {}

    def fake_config(*args: object, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            paths=SimpleNamespace(output_dir=tmp_path / "out"),
            analyze=SimpleNamespace(skip_existing=True),
            plan=SimpleNamespace(use_transcripts=False),
        )

    def fake_analyze(*args: object, **kwargs: object) -> list:
        captured.update(kwargs)
        return []

    monkeypatch.setattr("clio.ui.routes.run.load_config", fake_config)
    monkeypatch.setattr("clio.ui.routes.run.run_analyze_all", fake_analyze)

    _run_rerun_task(context)
    assert captured["use_transcripts"] is False


def test_r18_all_rerun_skips_disabled_transcribe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from clio.tasks._helpers import ClipRecord
    from clio.ui.routes.run import _run_rerun_task

    context = _rerun_context(tmp_path, "all", use_transcripts=False)
    texts = tmp_path / "new_title.txt"
    texts.with_suffix(".json").write_text("{}", encoding="utf-8")
    calls: list[str] = []

    def fake_config(*args: object, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            paths=SimpleNamespace(output_dir=tmp_path / "out"),
            analyze=SimpleNamespace(skip_existing=True),
            plan=SimpleNamespace(use_transcripts=False),
        )

    def fake_analyze(*args: object, **kwargs: object) -> list[ClipRecord]:
        calls.append("analyze")
        return [ClipRecord(index=1, stem="001_new_title", source_path=Path("source"), text_path=texts)]

    monkeypatch.setattr("clio.ui.routes.run.load_config", fake_config)
    monkeypatch.setattr("clio.ui.routes.run.run_compress_all", lambda *a, **kw: calls.append("compress"))
    monkeypatch.setattr("clio.ui.routes.run.run_transcribe_one", lambda *a, **kw: calls.append("transcribe"))
    monkeypatch.setattr("clio.ui.routes.run.run_analyze_all", fake_analyze)
    monkeypatch.setattr("clio.ui.routes.run.run_generate_scripts", lambda *a, **kw: calls.append("voiceover"))

    _run_rerun_task(context)

    assert calls == ["compress", "analyze", "voiceover"]
