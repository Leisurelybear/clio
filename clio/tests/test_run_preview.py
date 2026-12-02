from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from clio.config.models import (
    AnalyzeConfig,
    AppConfig,
    GlobalConfig,
    GlobalPathsConfig,
    NamingConfig,
    ProjectConfig,
    ProjectPathsConfig,
    ProjectWhisperConfig,
    ProviderConfig,
    ScriptConfig,
    TaskConfig,
)
from clio.tasks.analyze import (
    _analysis_lineage_components,
    _effective_analysis_context,
    _legacy_analysis_lineage_fingerprint,
    _lineage_fingerprint_from_components,
)
from clio.tasks.scripts import _load_script_template, _voiceover_lineage_fingerprint
from clio.ui.services.run_preview import build_run_preview
from clio.vmeta import VideoMeta


def _config(project_dir: Path, output_dir: Path) -> AppConfig:
    return AppConfig(
        global_cfg=GlobalConfig(paths=GlobalPathsConfig(), naming=NamingConfig(index_width=3)),
        project_cfg=ProjectConfig(
            paths=ProjectPathsConfig(output_dir=output_dir),
            analyze=AnalyzeConfig(compressed_subdir="compressed", texts_subdir="texts", skip_existing=True),
            script=ScriptConfig(scripts_subdir="scripts"),
            whisper=ProjectWhisperConfig(transcripts_subdir="transcripts"),
        ),
        project_dir=project_dir,
    )


@pytest.mark.parametrize(
    ("change", "expected_runs"),
    [
        ("valid", 0),
        ("source", 1),
        ("target_hash", 1),
        ("small", 1),
        ("unplayable", 1),
        ("width", 1),
        ("codec", 1),
        ("crf", 1),
        ("missing_codec", 1),
        ("missing_crf", 1),
        ("same_basename", 1),
    ],
)
def test_compression_preview_agrees_with_runtime_reuse(tmp_path, monkeypatch, change, expected_runs):
    from clio.tasks._video_loader import save_selected_videos
    from clio.tasks.compress import _compress_settings_fingerprint, run_compress_all

    cfg = _config(tmp_path, tmp_path / "output")
    assert cfg.project_cfg is not None
    cfg.project_cfg.compress.target_size_mb = 0
    cfg.compressed_dir.mkdir(parents=True)
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"source")
    save_selected_videos(tmp_path, [source])
    cached = cfg.compressed_dir / "001_clip.mp4"
    cached.write_bytes(b"a" * 60_000)
    settings = _compress_settings_fingerprint(cfg)
    if change == "missing_codec":
        settings.pop("codec")
    elif change == "missing_crf":
        settings.pop("crf")
    VideoMeta.build(source, cached, 10, 10, compress_settings=settings).write(cached)

    if change == "source":
        source.write_bytes(b"changed source")
    elif change == "target_hash":
        import os

        stat = cached.stat()
        cached.write_bytes(b"b" * stat.st_size)
        os.utime(cached, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    elif change == "small":
        cached.write_bytes(b"partial")
    elif change == "width":
        cfg.project_cfg.compress.max_width += 2
    elif change == "codec":
        cfg.global_cfg.compress.codec = "libx265"
    elif change == "crf":
        cfg.global_cfg.compress.crf += 1
    elif change == "same_basename":
        other = tmp_path / "other" / "clip.mp4"
        other.parent.mkdir()
        other.write_bytes(b"source")
        save_selected_videos(tmp_path, [source, other])

    def duration(path, *args, **kwargs):
        return 0 if change == "unplayable" and path == cached else 10

    encoded = []

    def encode(source, target, *args, **kwargs):
        encoded.append(source)
        target.write_bytes(b"c" * 60_000)

    monkeypatch.setattr("clio.tasks.compress.resolve_binary", lambda *a: "ffprobe")
    monkeypatch.setattr("clio.ui.services.run_preview.resolve_binary", lambda *a: "ffprobe")
    monkeypatch.setattr("clio.tasks.compress.get_duration_sec", duration)
    monkeypatch.setattr("clio.tasks.compress.compress_video", encode)
    monkeypatch.setattr("clio.tasks.compress._sort_items_by_capture_time", lambda items, *a: items)
    preview = build_run_preview(cfg, steps=["compress"], force=False, use_transcripts=True)["steps"][0]
    records = run_compress_all(cfg)
    assert preview["will_run"] == expected_runs
    assert len(encoded) == expected_runs
    assert preview["will_skip"] == len(records) - expected_runs


def test_size_budget_cache_ignores_ineffective_crf_changes(tmp_path):
    from clio.tasks.compress import _compress_settings_fingerprint, _meta_matches_settings

    cfg = _config(tmp_path, tmp_path / "output")
    source = tmp_path / "clip.mp4"
    source.touch()
    meta = VideoMeta.build(source, source, 10, 10, compress_settings=_compress_settings_fingerprint(cfg))
    cfg.global_cfg.compress.crf += 1
    assert _meta_matches_settings(meta, cfg)


def _not_applicable_usage() -> dict[str, Any]:
    return {
        "planned_calls": 0,
        "estimated_prompt_tokens": 0,
        "estimated_completion_tokens": 0,
        "estimated_cost_usd": 0.0,
        "estimate_status": "not_applicable",
        "estimated_upload_bytes": 0,
    }


def _write_cached_transcript(config: AppConfig, compressed: Path, *, with_segments: bool = False) -> None:
    """Write a transcript matching the runtime cache metadata gate."""
    config.transcripts_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "engine": getattr(config.whisper, "engine", "local"),
        "model_size": config.whisper.model_size,
        "language": config.whisper.language,
        "source_stem": compressed.stem,
        "segments": [{"start": 0.0, "end": 1.0, "text": "hello"}] if with_segments else [],
    }
    (config.transcripts_dir / f"{compressed.stem}_transcript.json").write_text(json.dumps(payload), encoding="utf-8")


def _price_ai_tasks(config: AppConfig) -> AppConfig:
    config.global_cfg.ai.providers = {
        "priced": ProviderConfig(
            name="priced",
            type="gemini",
            prompt_price_per_1m_usd=1.0,
            completion_price_per_1m_usd=2.0,
        )
    }
    config.global_cfg.ai.default_tasks = {
        task: TaskConfig(provider="priced") for task in ("video_analyze", "refine_text", "voiceover", "vlog_plan")
    }
    return config


def _prepare_legacy_audio_project(tmp_path: Path, *, count: int = 1) -> tuple[AppConfig, list[tuple[Path, Path]]]:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    input_dir.mkdir()
    compressed_dir.mkdir(parents=True)
    sources: list[tuple[Path, Path]] = []
    for number, name in enumerate(("A.mp4", "B.mp4")[:count], start=1):
        original = input_dir / name
        compressed = compressed_dir / f"{number:03d}_{original.stem}.mp4"
        original.write_bytes(f"source-{name}".encode())
        compressed.write_bytes(f"compressed-{name}".encode())
        VideoMeta.build(
            original,
            compressed,
            10.0,
            10.0,
            compress_settings={"remove_audio": False},
        ).write(compressed)
        sources.append((original, compressed))

    from clio.tasks._video_loader import save_selected_videos

    save_selected_videos(input_dir, [original for original, _ in sources])
    config = _config(input_dir, output_dir)
    config.global_cfg.compress.remove_audio = True
    config.texts_dir.mkdir(parents=True)
    config.scripts_dir.mkdir(parents=True)
    return config, sources


def _write_current_analysis(config: AppConfig, original: Path, compressed: Path) -> Path:
    effective_context = _effective_analysis_context(config, original, None)
    components = _analysis_lineage_components(
        config,
        None,
        effective_context,
        "",
        multi_window=False,
        compressed=compressed,
    )
    data = {
        "index": int(compressed.stem.split("_", 1)[0]),
        "title": original.stem,
        "summary": "current analysis",
        "source_file": original.name,
        "_lineage": _lineage_fingerprint_from_components(components),
        "_lineage_components": components,
    }
    path = config.texts_dir / f"{compressed.stem}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _legacy_analysis_record(
    config: AppConfig,
    original: Path,
    compressed: Path,
    *,
    source_file: str | None = None,
    task_prompts: dict[str, str] | None = None,
    context_override: str | None = None,
) -> tuple[dict[str, Any], str]:
    legacy_config = copy.deepcopy(config)
    legacy_config.global_cfg.compress.remove_audio = False
    effective_context = _effective_analysis_context(config, original, context_override)
    lineage = _legacy_analysis_lineage_fingerprint(
        legacy_config,
        task_prompts,
        effective_context,
        "",
        multi_window=False,
    )
    data = {
        "index": int(compressed.stem.split("_", 1)[0]),
        "title": original.stem,
        "summary": "legacy audio-preserving analysis",
        "source_file": source_file or original.name,
        "_lineage": lineage,
    }
    return data, lineage


_LEGACY_ANALYSIS_LINEAGE = object()


def _write_legacy_analysis(
    config: AppConfig,
    original: Path,
    compressed: Path,
    *,
    source_file: str | None = None,
    lineage: str | None | object = _LEGACY_ANALYSIS_LINEAGE,
    task_prompts: dict[str, str] | None = None,
    context_override: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    data, legacy_lineage = _legacy_analysis_record(
        config,
        original,
        compressed,
        source_file=source_file,
        task_prompts=task_prompts,
        context_override=context_override,
    )
    data["_lineage"] = legacy_lineage if lineage is _LEGACY_ANALYSIS_LINEAGE else lineage
    analysis_path = config.texts_dir / f"{compressed.stem}.json"
    analysis_path.write_text(json.dumps(data), encoding="utf-8")
    return analysis_path, data


def _current_voiceover_lineage(
    config: AppConfig,
    data: dict[str, Any],
    *,
    task_prompts: dict[str, str] | None = None,
    context_override: str | None = None,
) -> str:
    return _voiceover_lineage_fingerprint(
        config,
        data,
        _load_script_template(config),
        task_prompts,
        context_override,
    )


def test_preview_compress_counts_existing_output_as_skip(tmp_path: Path, monkeypatch) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    input_dir.mkdir()
    compressed_dir.mkdir(parents=True)
    (input_dir / "A.MP4").write_bytes(b"video")
    (input_dir / "B.mov").write_bytes(b"video")
    (compressed_dir / "001_A.mp4").write_bytes(b"x" * 60_000)
    monkeypatch.setattr("clio.tasks.compress.get_duration_sec", lambda *a: 10)
    monkeypatch.setattr("clio.ui.services.run_preview.resolve_binary", lambda *a: "ffprobe")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["compress"],
        force=False,
        use_transcripts=True,
    )

    assert preview["input"] == {"mode": "videos", "path": str(input_dir), "count": 2}
    assert preview["totals"] == {
        "selected_steps": 1,
        "will_run": 1,
        "will_skip": 1,
        "will_run_max": 1,
        "will_skip_min": 1,
        "deferred_steps": 0,
        "estimate_is_minimum": False,
        "warnings": 0,
        **_not_applicable_usage(),
    }
    step = dict(preview["steps"][0])
    assert set(step.pop("source_path")) == {str(input_dir / "A.MP4"), str(input_dir / "B.mov")}
    assert step.pop("missing_source_path") == []
    assert step.pop("by_build_preview") is True
    assert step == {
        "name": "compress",
        "label": "压缩原视频",
        "total": 2,
        "will_run": 1,
        "will_skip": 1,
        "warnings": [],
        **_not_applicable_usage(),
    }


def test_preview_compress_warns_when_bitrate_floor_exceeds_upload_cap(tmp_path: Path, monkeypatch) -> None:
    from clio.tasks._video_loader import save_selected_videos

    cfg = _config(tmp_path, tmp_path / "output")
    source = tmp_path / "long.mp4"
    source.write_bytes(b"source")
    save_selected_videos(tmp_path, [source])
    monkeypatch.setattr("clio.ui.services.run_preview.resolve_binary", lambda *a: "ffprobe")
    monkeypatch.setattr("clio.ui.services.run_preview.get_duration_sec", lambda *a, **kw: 3600.0)

    preview = build_run_preview(cfg, ["compress"], force=True, use_transcripts=True)

    assert any("上传上限" in warning for warning in preview["steps"][0]["warnings"])
    assert any("上传上限" in warning for warning in preview["warnings"])


def test_preview_compress_without_ffprobe_keeps_cached_output_pending(tmp_path: Path, monkeypatch) -> None:
    from clio.tasks._video_loader import save_selected_videos

    config = _config(tmp_path, tmp_path / "output")
    source = tmp_path / "A.mp4"
    source.write_bytes(b"source")
    save_selected_videos(tmp_path, [source])
    config.compressed_dir.mkdir(parents=True)
    cached = config.compressed_dir / "001_A.mp4"
    content = b"x" * 60_000
    cached.write_bytes(content)

    def missing_probe(*args):
        raise FileNotFoundError("ffprobe unavailable")

    monkeypatch.setattr("clio.ui.services.run_preview.resolve_binary", missing_probe)
    preview = build_run_preview(config, steps=["compress"], force=False, use_transcripts=True)

    assert preview["steps"][0]["will_run"] == 1
    assert preview["steps"][0]["will_skip"] == 0
    assert cached.read_bytes() == content


def test_preview_compress_ignores_indexed_non_mp4_artifacts(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    input_dir.mkdir()
    compressed_dir.mkdir(parents=True)
    (input_dir / "A.mp4").write_bytes(b"video")
    (compressed_dir / "001_A.mov").write_bytes(b"not a real compress artifact")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["compress"],
        force=False,
        use_transcripts=True,
    )

    assert preview["steps"][0]["will_run"] == 1
    assert preview["steps"][0]["will_skip"] == 0


def test_preview_compress_rejects_existing_segment_output(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    input_dir.mkdir()
    compressed_dir.mkdir(parents=True)
    (input_dir / "A.mp4").write_bytes(b"video")
    (compressed_dir / "001_A_seg01.mp4").write_bytes(b"compressed segment")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["compress"],
        force=False,
        use_transcripts=True,
    )

    assert preview["steps"][0]["will_run"] == 1
    assert preview["steps"][0]["will_skip"] == 0


def test_preview_compress_rejects_legacy_part_output(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    input_dir.mkdir()
    compressed_dir.mkdir(parents=True)
    (input_dir / "A.mp4").write_bytes(b"video")
    (compressed_dir / "001_A_part02.mp4").write_bytes(b"compressed segment")

    from clio.tasks._video_loader import save_selected_videos

    save_selected_videos(input_dir, [input_dir / "A.mp4"])
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["compress"],
        force=False,
        use_transcripts=True,
    )

    assert preview["steps"][0]["will_run"] == 1
    assert preview["steps"][0]["will_skip"] == 0


def test_preview_force_disables_skip_counts(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    input_dir.mkdir()
    compressed_dir.mkdir(parents=True)
    (input_dir / "A.mp4").write_bytes(b"video")
    (compressed_dir / "001_A.mp4").write_bytes(b"compressed")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["compress"],
        force=True,
        use_transcripts=True,
    )

    assert preview["steps"][0]["will_run"] == 1
    assert preview["steps"][0]["will_skip"] == 0
    assert preview["totals"]["will_run"] == 1
    assert preview["totals"]["will_skip"] == 0


def test_preview_input_file_limits_video_count(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    selected = input_dir / "clip.mp4"
    selected.write_bytes(b"video")
    (input_dir / "other.mp4").write_bytes(b"video")

    config = _config(input_dir, output_dir)
    cast(Any, config).input = selected

    preview = build_run_preview(
        config,
        steps=["compress"],
        force=False,
        use_transcripts=True,
    )

    assert preview["input"] == {"mode": "file", "path": str(selected), "count": 1}
    assert preview["steps"][0]["total"] == 1


def test_preview_counts_webm_source_as_video(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    (input_dir / "clip.webm").write_bytes(b"video")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["compress"],
        force=False,
        use_transcripts=True,
    )

    assert preview["input"] == {"mode": "videos", "path": str(input_dir), "count": 1}
    assert preview["steps"][0]["total"] == 1


def test_preview_analyze_counts_source_file_matched_json_outputs(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    texts_dir = output_dir / "texts"
    input_dir.mkdir()
    compressed_dir.mkdir(parents=True)
    texts_dir.mkdir()
    (input_dir / "A.MP4").write_bytes(b"video")
    (input_dir / "B.mov").write_bytes(b"video")
    (compressed_dir / "001_A.mp4").write_bytes(b"compressed")
    (compressed_dir / "002_B.mp4").write_bytes(b"compressed")
    (compressed_dir / "003_C.mp4").write_bytes(b"compressed")
    VideoMeta.build(input_dir / "A.MP4", compressed_dir / "001_A.mp4", 10, 10).write(compressed_dir / "001_A.mp4")
    VideoMeta.build(input_dir / "B.mov", compressed_dir / "002_B.mp4", 10, 10).write(compressed_dir / "002_B.mp4")
    config = _config(input_dir, output_dir)
    _write_current_analysis(config, input_dir / "A.MP4", compressed_dir / "001_A.mp4")
    (texts_dir / "002_Broken.json").write_text("{", encoding="utf-8")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        config,
        steps=["analyze"],
        force=False,
        use_transcripts=True,
    )

    assert preview["input"] == {"mode": "compressed", "path": str(compressed_dir), "count": 3}
    assert preview["steps"][0]["total"] == 2
    assert preview["steps"][0]["will_run"] == 1
    assert preview["steps"][0]["will_skip"] == 1


def test_preview_current_analysis_cache_needs_no_rerun_confirmation(tmp_path: Path) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path)
    original, compressed = sources[0]
    _write_current_analysis(config, original, compressed)

    preview = build_run_preview(config, steps=["analyze"], force=False, use_transcripts=True)

    assert "analysis_rerun" not in preview
    assert preview["steps"][0]["will_run"] == 0
    assert preview["steps"][0]["will_skip"] == 1


@pytest.mark.parametrize(
    "component",
    ("provider_model", "prompt", "context", "transcript", "compressed_media", "window"),
)
def test_preview_analysis_rerun_reports_changed_lineage_component(
    tmp_path: Path,
    component: str,
) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path)
    original, compressed = sources[0]
    analysis_path = _write_current_analysis(config, original, compressed)
    data = json.loads(analysis_path.read_text(encoding="utf-8"))
    data["_lineage_components"][component] = "stale-component"
    analysis_path.write_text(json.dumps(data), encoding="utf-8")

    preview = build_run_preview(config, steps=["analyze"], force=False, use_transcripts=True)

    assert preview["analysis_rerun"] == {
        "required": True,
        "count": 1,
        "reasons": [{"key": component, "count": 1}],
    }
    assert preview["steps"][0]["will_run"] == 1
    assert preview["steps"][0]["will_skip"] == 0


def test_preview_analysis_rerun_reports_legacy_cache(tmp_path: Path) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path)
    original, compressed = sources[0]
    _write_legacy_analysis(config, original, compressed, lineage="stale-legacy-lineage")

    preview = build_run_preview(config, steps=["analyze"], force=False, use_transcripts=True)

    assert preview["analysis_rerun"] == {
        "required": True,
        "count": 1,
        "reasons": [{"key": "legacy", "count": 1}],
    }


def test_preview_analysis_rerun_reports_invalid_cache(tmp_path: Path) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path)
    _, compressed = sources[0]
    (config.texts_dir / f"{compressed.stem}.json").write_text("{invalid", encoding="utf-8")

    preview = build_run_preview(config, steps=["analyze"], force=False, use_transcripts=True)

    assert preview["analysis_rerun"] == {
        "required": True,
        "count": 1,
        "reasons": [{"key": "invalid", "count": 1}],
    }


def test_preview_analysis_rerun_reports_source_mismatch(tmp_path: Path) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path)
    original, compressed = sources[0]
    analysis_path = _write_current_analysis(config, original, compressed)
    data = json.loads(analysis_path.read_text(encoding="utf-8"))
    data["source_file"] = "other.mp4"
    analysis_path.write_text(json.dumps(data), encoding="utf-8")

    preview = build_run_preview(config, steps=["analyze"], force=False, use_transcripts=True)

    assert preview["analysis_rerun"] == {
        "required": True,
        "count": 1,
        "reasons": [{"key": "source_mismatch", "count": 1}],
    }


def test_preview_analysis_rerun_respects_file_selection(tmp_path: Path) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path, count=2)
    original_a, compressed_a = sources[0]
    _write_current_analysis(config, *sources[1])
    analysis_a = _write_current_analysis(config, original_a, compressed_a)
    data = json.loads(analysis_a.read_text(encoding="utf-8"))
    data["_lineage_components"]["prompt"] = "stale-component"
    analysis_a.write_text(json.dumps(data), encoding="utf-8")

    unselected = build_run_preview(
        config,
        steps=["analyze"],
        force=False,
        use_transcripts=True,
        files=[str(sources[1][0])],
    )

    assert "analysis_rerun" not in unselected
    assert unselected["steps"][0]["total"] == 1
    assert unselected["steps"][0]["will_run"] == 0

    selected = build_run_preview(
        config,
        steps=["analyze"],
        force=False,
        use_transcripts=True,
        files=[str(original_a)],
    )

    assert selected["analysis_rerun"] == {
        "required": True,
        "count": 1,
        "reasons": [{"key": "prompt", "count": 1}],
    }
    assert selected["steps"][0]["total"] == 1
    assert selected["steps"][0]["will_run"] == 1


def test_preview_analysis_rerun_counts_each_reason_once_per_video(tmp_path: Path) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path, count=2)
    original_a, compressed_a = sources[0]
    original_b, compressed_b = sources[1]
    analysis_a = _write_current_analysis(config, original_a, compressed_a)
    data = json.loads(analysis_a.read_text(encoding="utf-8"))
    data["_lineage_components"]["prompt"] = "stale-component"
    data["_lineage_components"]["context"] = "stale-component"
    analysis_a.write_text(json.dumps(data), encoding="utf-8")
    (config.texts_dir / f"{compressed_b.stem}.json").write_text("{invalid", encoding="utf-8")

    preview = build_run_preview(config, steps=["analyze"], force=False, use_transcripts=True)

    assert preview["analysis_rerun"] == {
        "required": True,
        "count": 2,
        "reasons": [
            {"key": "invalid", "count": 1},
            {"key": "prompt", "count": 1},
            {"key": "context", "count": 1},
        ],
    }


def test_preview_analysis_rerun_skips_explicit_or_disabled_reruns(tmp_path: Path) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path)
    original, compressed = sources[0]
    analysis_path = _write_current_analysis(config, original, compressed)
    data = json.loads(analysis_path.read_text(encoding="utf-8"))
    data["_lineage_components"]["prompt"] = "stale-component"
    analysis_path.write_text(json.dumps(data), encoding="utf-8")

    assert "analysis_rerun" not in build_run_preview(config, steps=["analyze"], force=True, use_transcripts=True)

    skip_disabled = copy.deepcopy(config)
    skip_disabled.analyze.skip_existing = False
    assert "analysis_rerun" not in build_run_preview(
        skip_disabled, steps=["analyze"], force=False, use_transcripts=True
    )


def test_preview_analyze_ignores_compressed_without_resolved_original(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    texts_dir = output_dir / "texts"
    input_dir.mkdir()
    compressed_dir.mkdir(parents=True)
    texts_dir.mkdir()
    (input_dir / "A.MP4").write_bytes(b"video")
    (compressed_dir / "001_A.mp4").write_bytes(b"compressed")
    (compressed_dir / "002_missing.mp4").write_bytes(b"compressed")
    VideoMeta.build(input_dir / "A.MP4", compressed_dir / "001_A.mp4", 10, 10).write(compressed_dir / "001_A.mp4")
    (texts_dir / "002_missing.json").write_text(json.dumps({"source_file": "missing.mp4"}), encoding="utf-8")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["analyze"],
        force=False,
        use_transcripts=True,
    )

    assert preview["input"] == {"mode": "compressed", "path": str(compressed_dir), "count": 2}
    assert preview["steps"][0]["total"] == 1
    assert preview["steps"][0]["will_run"] == 1
    assert preview["steps"][0]["will_skip"] == 0


def test_preview_analyze_resolves_nested_original_even_when_project_not_recursive(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    nested_dir = input_dir / "nested"
    compressed_dir = output_dir / "compressed"
    input_dir.mkdir()
    nested_dir.mkdir()
    compressed_dir.mkdir(parents=True)
    (nested_dir / "A.mp4").write_bytes(b"video")
    (compressed_dir / "001_A.mp4").write_bytes(b"compressed")
    VideoMeta.build(nested_dir / "A.mp4", compressed_dir / "001_A.mp4", 10, 10).write(compressed_dir / "001_A.mp4")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["analyze"],
        force=False,
        use_transcripts=True,
    )

    assert preview["input"] == {"mode": "compressed", "path": str(compressed_dir), "count": 1}
    assert preview["steps"][0]["total"] == 1
    assert preview["steps"][0]["will_run"] == 1
    assert preview["steps"][0]["will_skip"] == 0


def test_preview_detects_legacy_audio_analysis_rerun(tmp_path: Path) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path)
    original, compressed = sources[0]
    _write_legacy_analysis(config, original, compressed)

    preview = build_run_preview(config, steps=["analyze"], force=False, use_transcripts=True)

    assert preview["legacy_audio_removal"] == {
        "required": True,
        "analyze_count": 1,
        "voiceover_count": 0,
        "compress_count": 0,
    }


def test_preview_legacy_audio_analysis_respects_file_selection(tmp_path: Path) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path, count=2)
    for original, compressed in sources:
        _write_legacy_analysis(config, original, compressed)

    preview = build_run_preview(
        config,
        steps=["analyze"],
        force=False,
        use_transcripts=True,
        files=[str(sources[1][0])],
    )

    assert preview["legacy_audio_removal"] == {
        "required": True,
        "analyze_count": 1,
        "voiceover_count": 0,
        "compress_count": 0,
    }


def test_preview_legacy_audio_analysis_skips_when_current_workflow_would_not_rerun(
    tmp_path: Path,
) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path)
    original, compressed = sources[0]
    effective_context = _effective_analysis_context(config, original, None)
    current_lineage = _legacy_analysis_lineage_fingerprint(
        config,
        None,
        effective_context,
        "",
        multi_window=False,
    )

    _write_legacy_analysis(config, original, compressed, lineage=current_lineage)
    assert "legacy_audio_removal" not in build_run_preview(config, steps=["analyze"], force=False, use_transcripts=True)

    _write_legacy_analysis(config, original, compressed, lineage=None)
    assert "legacy_audio_removal" not in build_run_preview(config, steps=["analyze"], force=False, use_transcripts=True)

    _write_legacy_analysis(config, original, compressed, lineage="other-lineage")
    assert "legacy_audio_removal" not in build_run_preview(config, steps=["analyze"], force=False, use_transcripts=True)


def test_preview_legacy_audio_analysis_skips_invalid_or_mismatched_sources(tmp_path: Path) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path, count=2)
    original_a, compressed_a = sources[0]
    original_b, compressed_b = sources[1]
    _write_legacy_analysis(config, original_a, compressed_a, source_file="other.mp4")
    (config.texts_dir / f"{compressed_b.stem}.json").write_text("{invalid", encoding="utf-8")

    preview = build_run_preview(config, steps=["analyze"], force=False, use_transcripts=True)

    assert "legacy_audio_removal" not in preview


def test_preview_legacy_audio_analysis_skips_explicit_or_disabled_reruns(tmp_path: Path) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path)
    original, compressed = sources[0]
    _write_legacy_analysis(config, original, compressed)

    assert "legacy_audio_removal" not in build_run_preview(config, steps=["analyze"], force=True, use_transcripts=True)

    skip_disabled = copy.deepcopy(config)
    skip_disabled.analyze.skip_existing = False
    assert "legacy_audio_removal" not in build_run_preview(
        skip_disabled, steps=["analyze"], force=False, use_transcripts=True
    )

    audio_kept = copy.deepcopy(config)
    audio_kept.global_cfg.compress.remove_audio = False
    assert "legacy_audio_removal" not in build_run_preview(
        audio_kept, steps=["analyze"], force=False, use_transcripts=True
    )


def test_preview_detects_legacy_audio_voiceover_rerun(tmp_path: Path) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path)
    original, compressed = sources[0]
    analysis_path, analysis_data = _write_legacy_analysis(config, original, compressed)
    (config.scripts_dir / f"{analysis_path.stem}_voiceover.json").write_text(
        json.dumps({"_lineage": _current_voiceover_lineage(config, analysis_data)}),
        encoding="utf-8",
    )

    preview = build_run_preview(
        config,
        steps=["analyze", "voiceover"],
        force=False,
        use_transcripts=True,
    )

    assert preview["legacy_audio_removal"] == {
        "required": True,
        "analyze_count": 1,
        "voiceover_count": 1,
        "compress_count": 0,
    }


def test_preview_legacy_audio_voiceover_skips_unrelated_or_missing_lineage(tmp_path: Path) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path)
    original, compressed = sources[0]
    analysis_path, analysis_data = _write_legacy_analysis(config, original, compressed)
    voiceover_path = config.scripts_dir / f"{analysis_path.stem}_voiceover.json"

    voiceover_path.write_text(
        json.dumps(
            {
                "_lineage": _current_voiceover_lineage(
                    config,
                    analysis_data,
                    task_prompts={"voiceover": "different task prompt"},
                )
            }
        ),
        encoding="utf-8",
    )
    preview = build_run_preview(
        config,
        steps=["analyze", "voiceover"],
        force=False,
        use_transcripts=True,
    )
    assert preview["legacy_audio_removal"]["voiceover_count"] == 0

    voiceover_path.write_text(json.dumps({"_lineage": None}), encoding="utf-8")
    preview = build_run_preview(
        config,
        steps=["analyze", "voiceover"],
        force=False,
        use_transcripts=True,
    )
    assert preview["legacy_audio_removal"] == {
        "required": True,
        "analyze_count": 1,
        "voiceover_count": 0,
        "compress_count": 0,
    }


def test_preview_detects_legacy_audio_compression_rerun(tmp_path: Path) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path, count=2)

    preview = build_run_preview(
        config,
        steps=["compress"],
        force=False,
        use_transcripts=True,
        files=[str(sources[0][0])],
    )

    assert preview["legacy_audio_removal"] == {
        "required": True,
        "analyze_count": 0,
        "voiceover_count": 0,
        "compress_count": 1,
    }


def test_preview_transcribe_uses_compressed_inputs_and_transcript_json_outputs(tmp_path: Path, monkeypatch) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    transcripts_dir = output_dir / "transcripts"
    input_dir.mkdir()
    compressed_dir.mkdir(parents=True)
    transcripts_dir.mkdir()
    (input_dir / "A.mp4").write_bytes(b"video")
    (input_dir / "B.mp4").write_bytes(b"video")
    (compressed_dir / "001_A.mp4").write_bytes(b"compressed")
    (compressed_dir / "002_B.mp4").write_bytes(b"compressed")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    # ASR readiness depends on optional local runtime deps (faster-whisper /
    # cuBLAS) that are absent on CI; pin the readiness verdict in the test.
    monkeypatch.setattr("clio.ui.services.run_preview.check_asr_ready", _asr_ready)
    _write_cached_transcript(_config(input_dir, output_dir), compressed_dir / "001_A.mp4")
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["transcribe"],
        force=False,
        use_transcripts=True,
    )

    assert preview["input"] == {"mode": "compressed", "path": str(compressed_dir), "count": 2}
    assert preview["steps"][0]["total"] == 2
    assert preview["steps"][0]["will_run"] == 1
    assert preview["steps"][0]["will_skip"] == 1


def test_preview_transcribe_invalid_transcript_json_does_not_skip(tmp_path: Path, monkeypatch) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    transcripts_dir = output_dir / "transcripts"
    input_dir.mkdir()
    compressed_dir.mkdir(parents=True)
    transcripts_dir.mkdir()
    (input_dir / "A.mp4").write_bytes(b"video")
    (compressed_dir / "001_A.mp4").write_bytes(b"compressed")
    (transcripts_dir / "001_A_transcript.json").write_text("{", encoding="utf-8")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    monkeypatch.setattr("clio.ui.services.run_preview.check_asr_ready", _asr_ready)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["transcribe"],
        force=False,
        use_transcripts=True,
    )

    assert preview["steps"][0]["total"] == 1
    assert preview["steps"][0]["will_run"] == 1
    assert preview["steps"][0]["will_skip"] == 0


def test_preview_transcribe_ignores_compressed_without_resolved_original(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    input_dir.mkdir()
    compressed_dir.mkdir(parents=True)
    (compressed_dir / "001_missing.mp4").write_bytes(b"compressed")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["transcribe"],
        force=False,
        use_transcripts=True,
    )

    assert preview["input"] == {"mode": "compressed", "path": str(compressed_dir), "count": 1}
    assert preview["steps"][0]["total"] == 0
    assert preview["steps"][0]["will_run"] == 0
    assert preview["steps"][0]["will_skip"] == 0


def test_preview_voiceover_counts_voiceover_json_outputs_per_analysis_json(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    texts_dir = output_dir / "texts"
    scripts_dir = output_dir / "scripts"
    input_dir.mkdir()
    texts_dir.mkdir(parents=True)
    scripts_dir.mkdir()
    (texts_dir / "001_A.json").write_text("{}", encoding="utf-8")
    (texts_dir / "002_B.json").write_text("{}", encoding="utf-8")
    (scripts_dir / "001_A_voiceover.json").write_text("{}", encoding="utf-8")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["voiceover"],
        force=False,
        use_transcripts=True,
    )

    assert preview["steps"][0]["name"] == "voiceover"
    assert preview["steps"][0]["label"] == "生成口播文案"
    assert preview["steps"][0]["total"] == 2
    assert preview["steps"][0]["will_run"] == 1
    assert preview["steps"][0]["will_skip"] == 1


def test_preview_label_counts_labeled_outputs_per_analysis_json(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    texts_dir = output_dir / "texts"
    labeled_dir = output_dir / "labeled"
    input_dir.mkdir()
    texts_dir.mkdir(parents=True)
    labeled_dir.mkdir()
    (texts_dir / "001_A.json").write_text('{"index": 1}', encoding="utf-8")
    (texts_dir / "002_B.json").write_text('{"index": 2}', encoding="utf-8")
    compressed_dir = output_dir / "compressed"
    compressed_dir.mkdir()
    (compressed_dir / "001_A.mp4").write_bytes(b"compressed")
    (compressed_dir / "002_B.mp4").write_bytes(b"compressed")
    (labeled_dir / "001_A_labeled.mp4").write_bytes(b"labeled")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["label"],
        force=False,
        use_transcripts=True,
    )

    assert preview["steps"][0]["total"] == 2
    assert preview["steps"][0]["will_run"] == 1
    assert preview["steps"][0]["will_skip"] == 1


def test_preview_plan_warns_when_no_analysis_json(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["plan"],
        force=False,
        use_transcripts=True,
    )

    assert preview["steps"][0] == {
        "name": "plan",
        "label": "vlog 剪辑规划",
        "total": 0,
        "will_run": 0,
        "will_skip": 0,
        "warnings": ["未找到分析 JSON，规划步骤可能没有输入。"],
        **_not_applicable_usage(),
    }
    assert preview["totals"]["warnings"] == 1


def test_preview_plan_skips_only_when_day_outputs_exist_and_json_valid(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    texts_dir = output_dir / "texts"
    plans_dir = output_dir / "plans"
    input_dir.mkdir()
    texts_dir.mkdir(parents=True)
    plans_dir.mkdir()
    (texts_dir / "001_A.json").write_text('{"day_label": "day2"}', encoding="utf-8")
    (plans_dir / "day2_plan.json").write_text("{}", encoding="utf-8")
    (plans_dir / "day2_plan.md").write_text("# plan", encoding="utf-8")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["plan"],
        force=False,
        use_transcripts=True,
        day_label="day2",
    )

    assert preview["steps"][0]["total"] == 1
    assert preview["steps"][0]["will_run"] == 0
    assert preview["steps"][0]["will_skip"] == 1


def test_preview_plan_skips_sanitized_day_outputs(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    texts_dir = output_dir / "texts"
    plans_dir = output_dir / "plans"
    input_dir.mkdir()
    texts_dir.mkdir(parents=True)
    plans_dir.mkdir()
    (texts_dir / "001_A.json").write_text('{"day_label": "Ep2 - agnes-3-flash"}', encoding="utf-8")
    (plans_dir / "Ep2_-_agnes-3-flash_plan.json").write_text("{}", encoding="utf-8")
    (plans_dir / "Ep2_-_agnes-3-flash_plan.md").write_text("# plan", encoding="utf-8")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["plan"],
        force=False,
        use_transcripts=True,
        day_label="Ep2 - agnes-3-flash",
    )

    assert preview["steps"][0]["total"] == 1
    assert preview["steps"][0]["will_run"] == 0
    assert preview["steps"][0]["will_skip"] == 1


def test_preview_plan_invalid_json_does_not_skip(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    texts_dir = output_dir / "texts"
    plans_dir = output_dir / "plans"
    input_dir.mkdir()
    texts_dir.mkdir(parents=True)
    plans_dir.mkdir()
    (texts_dir / "001_A.json").write_text('{"day_label": "day2"}', encoding="utf-8")
    (plans_dir / "day2_plan.json").write_text("{", encoding="utf-8")
    (plans_dir / "day2_plan.md").write_text("# plan", encoding="utf-8")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["plan"],
        force=False,
        use_transcripts=True,
        day_label="day2",
    )

    assert preview["steps"][0]["total"] == 1
    assert preview["steps"][0]["will_run"] == 1
    assert preview["steps"][0]["will_skip"] == 0


def test_preview_blocks_unknown_day_scope_even_when_voiceover_can_run(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    _write_day_analysis(config, "001", "A", "day1")
    _write_day_analysis(config, "002", "B", "day2")

    preview = build_run_preview(
        config,
        steps=["consistency", "voiceover", "plan"],
        force=False,
        use_transcripts=True,
        day_label="new",
    )

    consistency = _row(preview, "consistency")
    plan = _row(preview, "plan")
    for row in (consistency, plan):
        assert row["will_run"] == 0
        assert row["blocking"] is True
        assert any("new" in warning and "day1" in warning and "day2" in warning for warning in row["warnings"])

    assert _row(preview, "voiceover")["will_run"] == 2
    stage = next(stage for stage in preview["stages"] if stage["key"] == "plan_alignment")
    assert stage["status"] == "blocked"
    assert preview["next_stage"] == "plan_alignment"
    # The same day-scope message is emitted by consistency and plan; the stage
    # projection must show it once, in both warnings and blockers.
    assert len(stage["warnings"]) == len(set(stage["warnings"]))
    assert len(stage["blockers"]) == len(set(stage["blockers"]))
    scoped_warnings = [w for w in stage["warnings"] if "new" in w and "day1" in w and "day2" in w]
    scoped_blockers = [b for b in stage["blockers"] if "new" in b and "day1" in b and "day2" in b]
    assert len(scoped_warnings) == 1
    assert len(scoped_blockers) == 1


def test_consistency_preview_uses_files_as_scope(tmp_path: Path, monkeypatch) -> None:
    from clio.ui.services import run_preview as rp

    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    _write_day_analysis(config, "001", "A", "day1")

    captured: list[bool | None] = []
    real = rp._collect_plan_clips

    def _spy(*args, **kwargs):
        captured.append(kwargs.get("filter_by_day"))
        return real(*args, **kwargs)

    monkeypatch.setattr(rp, "_collect_plan_clips", _spy)
    analyses = rp._analysis_jsons(config)

    rp._consistency_step(
        config,
        analyses,
        day_labels=["day1"],
        force=False,
        context_override=None,
        task_prompts=None,
        files=["A.mp4"],
    )
    rp._consistency_step(
        config,
        analyses,
        day_labels=["day1"],
        force=False,
        context_override=None,
        task_prompts=None,
        files=None,
    )
    assert captured == [False, True]


def test_preview_files_selection_filters_non_plan_steps(tmp_path: Path, monkeypatch) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    texts_dir = output_dir / "texts"
    transcripts_dir = output_dir / "transcripts"
    scripts_dir = output_dir / "scripts"
    labeled_dir = output_dir / "labeled"
    input_dir.mkdir()
    compressed_dir.mkdir(parents=True)
    texts_dir.mkdir()
    transcripts_dir.mkdir()
    scripts_dir.mkdir()
    labeled_dir.mkdir()
    (input_dir / "A.mp4").write_bytes(b"video")
    (input_dir / "B.mp4").write_bytes(b"video")
    (compressed_dir / "001_A.mp4").write_bytes(b"x" * 60_000)
    (compressed_dir / "002_B.mp4").write_bytes(b"x" * 60_000)
    monkeypatch.setattr("clio.tasks.compress.get_duration_sec", lambda *a: 10)
    monkeypatch.setattr("clio.ui.services.run_preview.resolve_binary", lambda *a: "ffprobe")
    config = _config(input_dir, output_dir)
    from clio.tasks.compress import _compress_settings_fingerprint

    settings = _compress_settings_fingerprint(config)
    VideoMeta.build(input_dir / "A.mp4", compressed_dir / "001_A.mp4", 10, 10, compress_settings=settings).write(
        compressed_dir / "001_A.mp4"
    )
    VideoMeta.build(input_dir / "B.mp4", compressed_dir / "002_B.mp4", 10, 10, compress_settings=settings).write(
        compressed_dir / "002_B.mp4"
    )
    _write_current_analysis(config, input_dir / "A.mp4", compressed_dir / "001_A.mp4")
    _write_current_analysis(config, input_dir / "B.mp4", compressed_dir / "002_B.mp4")
    _write_cached_transcript(config, compressed_dir / "001_A.mp4")
    (scripts_dir / "001_A_voiceover.json").write_text("{}", encoding="utf-8")
    (labeled_dir / "001_A_labeled.mp4").write_bytes(b"labeled")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        config,
        steps=["compress", "transcribe", "analyze", "voiceover", "label"],
        force=False,
        use_transcripts=True,
        files=["A.mp4"],
    )

    assert [(step["name"], step["total"], step["will_skip"]) for step in preview["steps"]] == [
        ("compress", 1, 1),
        ("transcribe", 1, 1),
        ("analyze", 1, 1),
        ("voiceover", 1, 1),
        ("label", 1, 1),
    ]


def test_preview_files_selection_does_not_filter_plan(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    texts_dir = output_dir / "texts"
    input_dir.mkdir()
    texts_dir.mkdir(parents=True)
    (texts_dir / "001_A.json").write_text("{}", encoding="utf-8")
    (texts_dir / "002_B.json").write_text("{}", encoding="utf-8")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["plan"],
        force=False,
        use_transcripts=True,
        files=["A.mp4"],
    )

    assert preview["steps"][0]["total"] == 1
    assert preview["steps"][0]["will_run"] == 1


def test_preview_warns_when_partial_plan_would_overwrite_existing_plan(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    texts_dir = output_dir / "texts"
    plans_dir = output_dir / "plans"
    input_dir.mkdir()
    texts_dir.mkdir(parents=True)
    plans_dir.mkdir()
    (texts_dir / "001_A.json").write_text("{}", encoding="utf-8")
    (texts_dir / "002_B.json").write_text("{}", encoding="utf-8")
    (plans_dir / "day2_plan.json").write_text("{}", encoding="utf-8")
    (input_dir / "A.mp4").write_bytes(b"video")
    (input_dir / "B.mp4").write_bytes(b"video")

    from clio.tasks._video_loader import save_selected_videos

    save_selected_videos(input_dir, [input_dir / "A.mp4", input_dir / "B.mp4"])
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["plan"],
        force=False,
        use_transcripts=True,
        files=["A.mp4"],
        day_label="day2",
    )

    assert preview["plan_overwrite"] == {"required": True, "day_label": "day2"}
    assert preview["steps"][0]["will_run"] == 1
    assert preview["steps"][0]["will_skip"] == 0


def test_preview_omits_overwrite_warning_for_full_or_new_plan(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    texts_dir = output_dir / "texts"
    plans_dir = output_dir / "plans"
    input_dir.mkdir()
    texts_dir.mkdir(parents=True)
    plans_dir.mkdir()
    (texts_dir / "001_A.json").write_text("{}", encoding="utf-8")
    (plans_dir / "day1_plan.json").write_text("{}", encoding="utf-8")
    (input_dir / "A.mp4").write_bytes(b"video")

    from clio.tasks._video_loader import save_selected_videos

    save_selected_videos(input_dir, [input_dir / "A.mp4"])
    config = _config(input_dir, output_dir)

    full = build_run_preview(config, steps=["plan"], force=False, use_transcripts=True)
    new_day = build_run_preview(
        config,
        steps=["plan"],
        force=False,
        use_transcripts=True,
        files=["A.mp4"],
        day_label="day2",
    )
    non_plan = build_run_preview(
        config,
        steps=["analyze"],
        force=False,
        use_transcripts=True,
        files=["A.mp4"],
        day_label="day1",
    )

    assert "plan_overwrite" not in full
    assert "plan_overwrite" not in new_day
    assert "plan_overwrite" not in non_plan


def test_preview_transcribe_warns_when_transcripts_disabled(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    (input_dir / "A.mp4").write_bytes(b"video")

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["transcribe"],
        force=False,
        use_transcripts=False,
    )

    assert preview["steps"][0]["disabled"] is True
    assert preview["steps"][0]["warnings"] == ["字幕开关未启用，转录步骤不会在本次运行中执行。"]
    assert preview["steps"][0]["will_run"] == 0
    assert preview["totals"]["warnings"] == 1


def test_preview_unknown_steps_are_reported_as_warnings(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()

    from clio.tasks._video_loader import save_selected_videos

    vids = [
        p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv", ".avi"}
    ]
    save_selected_videos(input_dir, vids)
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["compress", "unknown"],
        force=False,
        use_transcripts=True,
    )

    assert preview["steps"][1] == {
        "name": "unknown",
        "label": "unknown",
        "total": 0,
        "will_run": 0,
        "will_skip": 0,
        "warnings": ["未知步骤：unknown"],
        **_not_applicable_usage(),
    }
    assert preview["totals"]["selected_steps"] == 2
    assert preview["totals"]["warnings"] == 1


def test_preview_files_selection_keeps_same_named_originals_apart(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    input_dir.mkdir()
    compressed_dir.mkdir(parents=True)
    a_dir = input_dir / "a"
    b_dir = input_dir / "b"
    a_dir.mkdir()
    b_dir.mkdir()
    a = a_dir / "clip.mp4"
    b = b_dir / "clip.mp4"
    a.write_bytes(b"a")
    b.write_bytes(b"b")
    comp_a = compressed_dir / "001_clip.mp4"
    comp_b = compressed_dir / "002_clip.mp4"
    comp_a.write_bytes(b"ca")
    comp_b.write_bytes(b"cb")
    VideoMeta.build(a, comp_a, 10.0, 10.0).write(comp_a)
    VideoMeta.build(b, comp_b, 10.0, 10.0).write(comp_b)

    from clio.tasks._video_loader import save_selected_videos

    save_selected_videos(input_dir, [a, b])
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["compress", "transcribe"],
        force=False,
        use_transcripts=True,
        files=[str(a)],
    )

    assert [(step["name"], step["total"]) for step in preview["steps"]] == [
        ("compress", 1),
        ("transcribe", 1),
    ]


def _write_analysis(config: AppConfig, summary: str) -> None:
    config.texts_dir.mkdir(parents=True, exist_ok=True)
    config.compressed_dir.mkdir(parents=True, exist_ok=True)
    (config.compressed_dir / "001_A.mp4").write_bytes(b"compressed")
    (config.texts_dir / "001_A.json").write_text(
        json.dumps(
            {
                "index": 1,
                "title": "A",
                "summary": summary,
                "source_file": "A.mp4",
                "compressed_file": "001_A.mp4",
                "media_identity": {
                    "original_stem": "A",
                    "original_path": "A.mp4",
                    "compressed_stem": "001_A",
                    "compressed_path": "001_A.mp4",
                    "index": "001",
                    "segment_index": None,
                    "segment_offset_sec": 0.0,
                },
            }
        ),
        encoding="utf-8",
    )


def test_preview_reports_user_edited_plan_after_input_change(tmp_path: Path) -> None:
    from clio.artifact_guard import mark_user_edited
    from clio.tasks.plan import run_plan_vlog

    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    (output_dir / "texts").mkdir(parents=True)
    config = _config(input_dir, output_dir)
    _write_analysis(config, "before")
    generated = {
        "day_title": "Day 1",
        "theme": "trip",
        "total_estimated_sec": 60,
        "sequence": [{"index": "001", "title": "A", "use_timeline": "00:00-00:10"}],
    }
    with patch("clio.tasks.plan.plan_daily_vlog", return_value=generated):
        run_plan_vlog(config, day_label="day1", overwrite=True)

    plan_path = config.plans_dir / "day1_plan.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    mark_user_edited(plan, edited_at="2026-11-10T00:00:00Z")
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    _write_analysis(config, "after")

    preview = build_run_preview(config, steps=["plan"], force=False, use_transcripts=True)

    assert preview["artifact_overwrite"] == {
        "required": True,
        "items": ["day1_plan.json", "day1_plan.md"],
    }


def test_preview_reports_user_edited_stale_analysis(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    (output_dir / "compressed").mkdir(parents=True)
    (output_dir / "texts").mkdir(parents=True)
    config = _config(input_dir, output_dir)
    original = input_dir / "A.mp4"
    compressed = config.compressed_dir / "001_A.mp4"
    original.write_bytes(b"source")
    compressed.write_bytes(b"compressed")
    VideoMeta.build(original, compressed, 10.0, 10.0).write(compressed)

    from clio.tasks._video_loader import save_selected_videos

    save_selected_videos(input_dir, [original])
    analysis = config.texts_dir / "001_A.json"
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

    preview = build_run_preview(config, steps=["analyze"], force=False, use_transcripts=True)

    assert preview["artifact_overwrite"] == {
        "required": True,
        "items": ["001_A.json", "001_A.txt"],
    }


def test_preview_reports_user_edited_voiceover_after_prompt_context_change(tmp_path: Path) -> None:
    from clio.artifact_guard import mark_user_edited
    from clio.tasks.scripts import run_generate_scripts

    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    (output_dir / "texts").mkdir(parents=True)
    config = _config(input_dir, output_dir)
    _write_analysis(config, "same")
    with patch(
        "clio.tasks.scripts.generate_voiceover",
        return_value={"title": "A", "voiceover": "old", "edit_tip": ""},
    ):
        run_generate_scripts(config)

    out = config.scripts_dir / "001_A_voiceover.json"
    voiceover = json.loads(out.read_text(encoding="utf-8"))
    mark_user_edited(voiceover, edited_at="2026-11-10T00:00:00Z")
    out.write_text(json.dumps(voiceover), encoding="utf-8")

    unchanged = build_run_preview(config, steps=["voiceover"], force=False, use_transcripts=True)
    changed_context = build_run_preview(
        config,
        steps=["voiceover"],
        force=False,
        use_transcripts=True,
        context_override="关注海边镜头",
    )

    assert "artifact_overwrite" not in unchanged
    assert changed_context["artifact_overwrite"] == {
        "required": True,
        "items": ["001_A_voiceover.json", "001_A_voiceover.md"],
    }


def _prepare_plan_voiceover_preview(config: AppConfig, *, with_plan: bool = True, with_analysis: bool = True) -> None:
    config.texts_dir.mkdir(parents=True, exist_ok=True)
    config.plans_dir.mkdir(parents=True, exist_ok=True)
    config.scripts_dir.mkdir(parents=True, exist_ok=True)
    if with_analysis:
        _write_analysis(config, "harbor")
    if with_plan:
        plan = {
            "day_title": "Day 1",
            "theme": "harbor",
            "sequence": [{"index": "001", "title": "A", "use_timeline": "00:00-00:10"}],
            "source_inputs": [{"index": "001", "source_stem": "001_A", "match_stem": "A", "segment_offset_sec": 0}],
        }
        (config.plans_dir / "day1_plan.json").write_text(json.dumps(plan), encoding="utf-8")


def _write_current_consistency(config: AppConfig, day: str = "day1") -> None:
    from clio.schema import ARTIFACT_SCHEMA_VERSION
    from clio.tasks.consistency import entity_consistency_lineage_fingerprint, entity_consistency_paths
    from clio.tasks.plan import _collect_plan_clips

    clips, _, _ = _collect_plan_clips(config, day, None, filter_by_day=True, cancel_event=None, report=False)
    out, md = entity_consistency_paths(config, day)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(
            {
                "entities": [],
                "duplicate_scenes": [],
                "day_label": day,
                "_schema_version": ARTIFACT_SCHEMA_VERSION,
                "_lineage": entity_consistency_lineage_fingerprint(config, clips),
            }
        ),
        encoding="utf-8",
    )
    md.write_text("# consistency", encoding="utf-8")


def _write_current_planned_voiceover(config: AppConfig, day: str = "day1") -> None:
    from clio.tasks.scripts import _load_plan_voiceover_inputs, _plan_voiceover_lineage_fingerprint

    plan = json.loads((config.plans_dir / f"{day}_plan.json").read_text(encoding="utf-8"))
    _, _, inputs = _load_plan_voiceover_inputs(config, plan)
    lineage = _plan_voiceover_lineage_fingerprint(config, plan, inputs, _load_script_template(config))
    config.scripts_dir.mkdir(parents=True, exist_ok=True)
    (config.scripts_dir / f"{day}_plan_voiceover.json").write_text(json.dumps({"_lineage": lineage}), encoding="utf-8")
    (config.scripts_dir / f"{day}_plan_voiceover.md").write_text("# voiceover", encoding="utf-8")


def test_preview_consistency_warns_when_analysis_is_missing(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    config.texts_dir.mkdir(parents=True)

    preview = build_run_preview(config, steps=["consistency"], force=False, use_transcripts=True)

    assert preview["steps"] == [
        {
            "name": "consistency",
            "label": "统一实体与重复场景",
            "total": 0,
            "will_run": 0,
            "will_skip": 0,
            "warnings": ["未找到分析 JSON，实体一致性步骤可能没有输入。"],
            **_not_applicable_usage(),
        }
    ]


def test_preview_consistency_skips_only_complete_valid_outputs(tmp_path: Path) -> None:
    from clio.tasks.consistency import entity_consistency_paths

    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    config.texts_dir.mkdir(parents=True)
    config.plans_dir.mkdir(parents=True)
    _write_analysis(config, "harbor")
    out_json, out_md = entity_consistency_paths(config, "day1")
    out_json.write_text("{}", encoding="utf-8")
    out_md.write_text("# consistency", encoding="utf-8")

    _write_current_consistency(config)
    skipped = build_run_preview(config, steps=["consistency"], force=False, use_transcripts=True)
    assert skipped["steps"][0]["will_run"] == 0
    assert skipped["steps"][0]["will_skip"] == 1
    assert skipped["steps"][0]["planned_calls"] == 0
    assert skipped["steps"][0]["estimated_cost_usd"] == 0.0
    assert skipped["steps"][0]["estimate_status"] == "not_applicable"

    out_json.write_text("{invalid", encoding="utf-8")
    invalid_json = build_run_preview(config, steps=["consistency"], force=False, use_transcripts=True)
    assert invalid_json["steps"][0]["will_run"] == 1

    out_json.write_text("{}", encoding="utf-8")
    out_md.unlink()
    missing_markdown = build_run_preview(config, steps=["consistency"], force=False, use_transcripts=True)
    assert missing_markdown["steps"][0]["will_run"] == 1

    forced = build_run_preview(config, steps=["consistency"], force=True, use_transcripts=True)
    assert forced["steps"][0]["will_run"] == 1
    assert forced["steps"][0]["will_skip"] == 0


def test_preview_plan_voiceover_warns_when_plan_is_missing(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    _prepare_plan_voiceover_preview(config, with_plan=False)

    preview = build_run_preview(config, steps=["plan_voiceover"], force=False, use_transcripts=True)

    step = preview["steps"][0]
    assert step["name"] == "plan_voiceover"
    assert step["label"] == "生成计划口播"
    assert step["total"] == 0
    assert step["will_run"] == 0
    assert step["will_skip"] == 0
    assert step["warnings"] == ["未找到日度计划，请先生成规划再生成计划口播。"]


def test_preview_plan_voiceover_warns_when_analysis_is_missing(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    _prepare_plan_voiceover_preview(config, with_analysis=False)

    preview = build_run_preview(config, steps=["plan_voiceover"], force=False, use_transcripts=True)

    assert preview["steps"][0]["warnings"] == ["未找到分析 JSON，计划口播步骤可能没有输入。"]


def test_preview_plan_voiceover_skips_only_complete_valid_outputs(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    _prepare_plan_voiceover_preview(config)
    out_json = config.scripts_dir / "day1_plan_voiceover.json"
    out_md = config.scripts_dir / "day1_plan_voiceover.md"
    out_json.write_text("{}", encoding="utf-8")
    out_md.write_text("# voiceover", encoding="utf-8")

    _write_current_planned_voiceover(config)
    skipped = build_run_preview(config, steps=["plan_voiceover"], force=False, use_transcripts=True)

    assert skipped["steps"][0]["will_run"] == 0
    assert skipped["steps"][0]["will_skip"] == 1
    assert skipped["steps"][0]["planned_calls"] == 0
    assert skipped["steps"][0]["estimated_cost_usd"] == 0.0
    assert skipped["steps"][0]["estimate_status"] == "not_applicable"

    out_json.write_text("{invalid", encoding="utf-8")
    invalid_json = build_run_preview(config, steps=["plan_voiceover"], force=False, use_transcripts=True)
    assert invalid_json["steps"][0]["will_run"] == 1

    out_json.write_text("{}", encoding="utf-8")
    out_md.unlink()
    missing_markdown = build_run_preview(config, steps=["plan_voiceover"], force=False, use_transcripts=True)
    assert missing_markdown["steps"][0]["will_run"] == 1


def test_preview_reports_user_edited_plan_voiceover_after_context_change(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    _prepare_plan_voiceover_preview(config)
    out_json = config.scripts_dir / "day1_plan_voiceover.json"
    out_md = config.scripts_dir / "day1_plan_voiceover.md"
    out_json.write_text(
        json.dumps(
            {
                "segments": [],
                "_lineage": "old-lineage",
                "_user_edited": True,
                "_user_edited_at": "2026-11-10T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    out_md.write_text("# edited voiceover", encoding="utf-8")

    preview = build_run_preview(
        config,
        steps=["plan_voiceover"],
        force=False,
        use_transcripts=True,
        context_override="关注码头声音",
    )

    assert preview["artifact_overwrite"] == {
        "required": True,
        "items": ["day1_plan_voiceover.json", "day1_plan_voiceover.md"],
    }


def _write_day_analysis(config: AppConfig, index: str, source: str, day_label: str) -> None:
    config.texts_dir.mkdir(parents=True, exist_ok=True)
    compressed_stem = f"{index}_{source}"
    data = {
        "index": int(index),
        "title": source,
        "summary": day_label,
        "source_file": f"{source}.mp4",
        "compressed_file": f"{compressed_stem}.mp4",
        "day_label": day_label,
        "media_identity": {
            "original_stem": source,
            "original_path": f"{source}.mp4",
            "compressed_stem": compressed_stem,
            "compressed_path": f"{compressed_stem}.mp4",
            "index": index,
            "segment_index": None,
            "segment_offset_sec": 0.0,
        },
    }
    (config.texts_dir / f"{compressed_stem}.json").write_text(json.dumps(data), encoding="utf-8")
    config.compressed_dir.mkdir(parents=True, exist_ok=True)
    (config.compressed_dir / f"{compressed_stem}.mp4").write_bytes(b"compressed")


def test_preview_all_days_counts_each_discovered_plan(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    _write_day_analysis(config, "001", "A", "day1")
    _write_day_analysis(config, "002", "B", "day2")
    config.plans_dir.mkdir(parents=True)
    (config.plans_dir / "day1_plan.json").write_text("{}", encoding="utf-8")
    (config.plans_dir / "day1_plan.md").write_text("# plan", encoding="utf-8")

    preview = build_run_preview(
        config,
        steps=["plan"],
        force=False,
        use_transcripts=True,
        all_days=True,
    )

    step = preview["steps"][0]
    assert step["total"] == 2
    assert step["will_run"] == 1
    assert step["will_skip"] == 1


def test_preview_all_days_counts_consistency_per_day(tmp_path: Path) -> None:
    from clio.tasks.consistency import entity_consistency_paths

    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    _write_day_analysis(config, "001", "A", "day2")
    _write_day_analysis(config, "002", "B", "day1")
    out_json, out_md = entity_consistency_paths(config, "day1")
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text("{}", encoding="utf-8")
    out_md.write_text("# consistency", encoding="utf-8")

    _write_current_consistency(config)
    preview = build_run_preview(
        config,
        steps=["consistency"],
        force=False,
        use_transcripts=True,
        all_days=True,
    )

    step = preview["steps"][0]
    assert step["total"] == 2
    assert step["will_run"] == 1
    assert step["will_skip"] == 1


def test_preview_all_days_plan_voiceover_uses_only_planned_days(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    _write_day_analysis(config, "001", "A", "day1")
    _write_day_analysis(config, "002", "B", "day2")
    config.plans_dir.mkdir(parents=True)
    (config.plans_dir / "day1_plan.json").write_text("{}", encoding="utf-8")
    config.scripts_dir.mkdir(parents=True)
    (config.scripts_dir / "day1_plan_voiceover.json").write_text("{}", encoding="utf-8")
    (config.scripts_dir / "day1_plan_voiceover.md").write_text("# voiceover", encoding="utf-8")

    _write_current_planned_voiceover(config)
    preview = build_run_preview(
        config,
        steps=["plan_voiceover"],
        force=False,
        use_transcripts=True,
        all_days=True,
    )

    step = preview["steps"][0]
    assert step["total"] == 1
    assert step["will_run"] == 0
    assert step["will_skip"] == 1


def test_preview_all_days_reports_protected_artifact_on_later_day(tmp_path: Path) -> None:
    from clio.artifact_guard import mark_user_edited
    from clio.tasks.plan import run_plan_vlog

    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    _write_day_analysis(config, "001", "A", "day1")
    _write_day_analysis(config, "002", "B", "day2")
    generated = {
        "day_title": "Day",
        "theme": "trip",
        "total_estimated_sec": 60,
        "sequence": [{"index": "001", "title": "A", "use_timeline": "00:00-00:10"}],
    }
    with patch("clio.tasks.plan.plan_daily_vlog", return_value=generated):
        run_plan_vlog(config, day_label="day1", overwrite=True)
        run_plan_vlog(config, day_label="day2", overwrite=True)

    plan_path = config.plans_dir / "day2_plan.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    mark_user_edited(plan, edited_at="2026-11-10T00:00:00Z")
    plan_path.write_text(json.dumps(plan), encoding="utf-8")

    preview = build_run_preview(
        config,
        steps=["plan"],
        force=False,
        use_transcripts=True,
        all_days=True,
        context_override="changed planning context",
    )

    assert preview["artifact_overwrite"] == {
        "required": True,
        "items": ["day2_plan.json", "day2_plan.md"],
    }


def test_preview_estimates_analyze_windows_summary_and_upload(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    input_dir.mkdir()
    compressed_dir.mkdir(parents=True)
    original = input_dir / "A.mp4"
    compressed = compressed_dir / "001_A.mp4"
    original.write_bytes(b"source")
    compressed.write_bytes(b"x" * 1000)
    VideoMeta.build(original, compressed, 1700.0, 1700.0).write(compressed)

    from clio.tasks._video_loader import save_selected_videos

    save_selected_videos(input_dir, [original])
    config = _price_ai_tasks(_config(input_dir, output_dir))

    preview = build_run_preview(config, steps=["analyze"], force=True, use_transcripts=True)

    step = preview["steps"][0]
    assert step["planned_calls"] == 3  # two 15-minute windows plus the summary call
    assert step["estimate_status"] == "estimated"
    assert step["estimated_cost_usd"] is not None and step["estimated_cost_usd"] > 0
    assert step["estimated_upload_bytes"] > compressed.stat().st_size
    assert preview["totals"]["planned_calls"] == 3
    assert preview["totals"]["estimated_upload_bytes"] == step["estimated_upload_bytes"]


def test_preview_aggregates_ai_usage_across_steps(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _price_ai_tasks(_config(input_dir, output_dir))
    assert config.project_cfg is not None
    config.project_cfg.script.target_words = 50
    _prepare_plan_voiceover_preview(config)
    plan_path = config.plans_dir / "day1_plan.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    plan["sequence"] = [
        {"index": "001", "title": "A", "use_timeline": "00:00-00:05"},
        {"index": "001", "title": "B", "use_timeline": "00:05-00:10"},
    ]
    plan_path.write_text(json.dumps(plan), encoding="utf-8")

    preview = build_run_preview(
        config,
        steps=["consistency", "plan_voiceover"],
        force=False,
        use_transcripts=True,
    )

    totals = preview["totals"]
    assert totals["planned_calls"] == 3
    assert totals["estimated_prompt_tokens"] == 9000
    assert totals["estimated_completion_tokens"] == 2000
    assert totals["estimated_cost_usd"] == pytest.approx(0.013)
    assert totals["estimate_status"] == "estimated"
    by_name = {step["name"]: step for step in preview["steps"]}
    assert by_name["consistency"]["planned_calls"] == 1
    assert by_name["plan_voiceover"]["planned_calls"] == 2
    assert by_name["plan_voiceover"]["estimated_prompt_tokens"] == 5000
    by_stage = {stage["key"]: stage for stage in preview["stages"]}
    assert by_stage["plan_alignment"]["estimate"]["planned_calls"] == 1
    assert by_stage["plan_alignment"]["estimate"]["estimated_cost_usd"] == pytest.approx(
        by_name["consistency"]["estimated_cost_usd"]
    )
    assert by_stage["voiceover_delivery"]["estimate"]["planned_calls"] == 2
    assert by_stage["voiceover_delivery"]["estimate"]["estimated_cost_usd"] == pytest.approx(
        by_name["plan_voiceover"]["estimated_cost_usd"]
    )
    assert by_stage["voiceover_delivery"]["output"] == {
        "target": "plan",
        "steps": ["plan_voiceover"],
    }


def test_preview_reports_unknown_cost_when_prices_are_unconfigured(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    config.texts_dir.mkdir(parents=True)
    config.plans_dir.mkdir(parents=True)
    _write_analysis(config, "harbor")

    preview = build_run_preview(config, steps=["consistency"], force=False, use_transcripts=True)

    step = preview["steps"][0]
    assert step["planned_calls"] == 1
    assert step["estimate_status"] == "unknown"
    assert step["estimated_cost_usd"] is None
    assert preview["totals"]["estimated_cost_usd"] is None
    assert preview["totals"]["estimate_status"] == "unknown"


def test_preview_exposes_user_facing_stage_summary(tmp_path: Path) -> None:
    config = _config(tmp_path, tmp_path / "output")
    preview = build_run_preview(config, steps=["compress", "analyze"], force=False, use_transcripts=True)

    assert [stage["key"] for stage in preview["stages"]] == [
        "source_prep",
        "ai_analysis",
        "plan_alignment",
        "voiceover_delivery",
    ]
    assert preview["stages"][0]["steps"] == ["compress"]
    assert preview["stages"][1]["steps"] == ["analyze"]
    assert preview["stages"][2]["status"] == "excluded"
    assert preview["next_stage"] == "source_prep"
    assert preview["blockers"] == []
    assert preview["stages"][0]["estimate"]["planned_calls"] == 0
    assert preview["stages"][0]["output"] == {"target": "video", "steps": ["compress"]}
    assert preview["outputs"] == []


def test_preview_stage_summary_does_not_block_disabled_transcribe(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    (input_dir / "A.mp4").write_bytes(b"video")

    from clio.tasks._video_loader import save_selected_videos

    save_selected_videos(input_dir, [input_dir / "A.mp4"])
    preview = build_run_preview(
        _config(input_dir, output_dir),
        steps=["transcribe"],
        force=False,
        use_transcripts=False,
    )

    source_prep = preview["stages"][0]
    assert preview["steps"][0]["disabled"] is True
    assert source_prep["status"] == "disabled"
    assert source_prep["warnings"] == preview["steps"][0]["warnings"]
    assert source_prep["warnings"] != []
    assert preview["next_stage"] is None
    assert preview["blockers"] == []
    assert preview["outputs"] == []


def test_stage_summary_surfaces_cascade_sources() -> None:
    from clio.ui.services.run_preview import _build_stage_summary

    summary = _build_stage_summary(
        ["compress", "analyze"],
        [
            {"name": "compress", "total": 1, "will_run": 1, "will_skip": 0, "warnings": []},
            {
                "name": "analyze",
                "total": 1,
                "will_run": 0,
                "will_skip": 1,
                "cascade_from": ["compress"],
                "cascade_assumed": 1,
                "warnings": [],
            },
        ],
    )

    ai_analysis = next(stage for stage in summary["stages"] if stage["key"] == "ai_analysis")
    assert ai_analysis["status"] == "ready"
    assert ai_analysis["cascade_from"] == ["compress"]
    assert ai_analysis["estimate_is_minimum"] is True


def test_stage_summary_keeps_mixed_runnable_and_deferred_stage_ready() -> None:
    from clio.ui.services.run_preview import _build_stage_summary

    summary = _build_stage_summary(
        ["plan_voiceover", "label"],
        [
            {
                "name": "plan_voiceover",
                "total": 1,
                "will_run": 0,
                "will_run_max": 1,
                "will_skip": 1,
                "will_skip_min": 0,
                "deferred": True,
                "waiting_on": ["plan"],
                "warnings": [],
            },
            {"name": "label", "total": 1, "will_run": 1, "will_skip": 0, "warnings": []},
        ],
    )

    delivery = next(stage for stage in summary["stages"] if stage["key"] == "voiceover_delivery")
    assert delivery["status"] == "ready"
    # A partially waiting stage still exposes why part of it is not runnable yet.
    assert delivery["waiting_on"] == ["plan"]
    assert delivery["deferred"] is False
    assert delivery["blockers"] == []
    assert delivery["will_run"] == 1
    assert delivery["will_run_max"] == 2
    assert summary["next_stage"] == "voiceover_delivery"


def test_stage_summary_blocks_on_missing_required_input() -> None:
    from clio.ui.services.run_preview import _build_stage_summary

    summary = _build_stage_summary(
        ["compress", "transcribe"],
        [
            {"name": "compress", "total": 0, "will_run": 0, "will_skip": 0, "warnings": ["no sources"]},
            {
                "name": "transcribe",
                "total": 0,
                "will_run": 0,
                "will_skip": 0,
                "warnings": ["transcription disabled"],
                "disabled": True,
            },
        ],
    )

    source_prep = summary["stages"][0]
    assert source_prep["status"] == "blocked"
    assert summary["next_stage"] == "source_prep"
    # A disabled optional step explains itself but must not become a blocker.
    assert summary["blockers"] == ["no sources"]


def test_stage_summary_reuses_compress_when_transcribe_is_disabled() -> None:
    from clio.ui.services.run_preview import _build_stage_summary

    summary = _build_stage_summary(
        ["compress", "transcribe"],
        [
            {"name": "compress", "total": 2, "will_run": 0, "will_skip": 2, "warnings": []},
            {
                "name": "transcribe",
                "total": 0,
                "will_run": 0,
                "will_skip": 0,
                "warnings": ["transcription disabled"],
                "disabled": True,
            },
        ],
    )

    source_prep = summary["stages"][0]
    assert source_prep["status"] == "reusable"
    assert source_prep["warnings"] == ["transcription disabled"]
    assert summary["blockers"] == []


@pytest.mark.parametrize("step", ["plan", "consistency", "voiceover", "plan_voiceover"])
def test_preview_cache_matches_runtime_lineage_and_is_read_only(tmp_path: Path, step: str) -> None:
    from clio.tasks.plan import _collect_plan_clips, _plan_lineage_fingerprint

    config = _config(tmp_path, tmp_path / "output")
    _prepare_plan_voiceover_preview(config)
    _write_current_consistency(config)
    clips, _, _ = _collect_plan_clips(config, "day1", None, filter_by_day=False, cancel_event=None, report=False)
    plan_path = config.plans_dir / "day1_plan.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    plan["_lineage"] = _plan_lineage_fingerprint(config, clips, day_label="day1")
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    plan_path.with_suffix(".md").write_text("# plan", encoding="utf-8")
    for analysis_path in config.texts_dir.glob("*.json"):
        data = json.loads(analysis_path.read_text(encoding="utf-8"))
        data["index"] = data.get("index", analysis_path.stem[:3])
        out = config.scripts_dir / f"{analysis_path.stem}_voiceover.json"
        out.write_text(json.dumps({"_lineage": _current_voiceover_lineage(config, data)}), encoding="utf-8")
    # Voiceover text is part of planning inputs; stamp the plan after creating it.
    clips, _, _ = _collect_plan_clips(config, "day1", None, filter_by_day=False, cancel_event=None, report=False)
    plan["_lineage"] = _plan_lineage_fingerprint(config, clips, day_label="day1")
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    _write_current_consistency(config)
    _write_current_planned_voiceover(config)
    before = {p: p.read_bytes() for p in config.paths.output_dir.rglob("*") if p.is_file()}
    current = build_run_preview(config, [step], force=False, use_transcripts=True)
    assert current["steps"][0]["will_skip"] == 1
    changed = build_run_preview(config, [step], force=False, use_transcripts=True, context_override="new trip context")
    assert changed["steps"][0]["will_run"] == 1
    assert changed["steps"][0]["planned_calls"] > 0
    config.analyze.skip_existing = False
    forced = build_run_preview(config, [step], force=False, use_transcripts=True)
    assert forced["steps"][0]["will_run"] == 1
    assert before == {p: p.read_bytes() for p in config.paths.output_dir.rglob("*") if p.is_file()}

    # A successful upstream rerun may change analysis without changing settings.
    # Existing downstream JSON/Markdown must then stop being advertised as reusable.
    config.analyze.skip_existing = True
    _write_analysis(config, "updated harbor analysis after upstream rerun")
    changed_source = build_run_preview(config, [step], force=False, use_transcripts=True)
    assert changed_source["steps"][0]["will_run"] == 1
    assert changed_source["steps"][0]["will_skip"] == 0


@pytest.mark.parametrize("payload", ["[]", "null", "123"])
def test_plan_voiceover_preview_rejects_non_object_plan(tmp_path: Path, payload: str):
    config = _config(tmp_path, tmp_path / "output")
    _prepare_plan_voiceover_preview(config)
    (config.plans_dir / "day1_plan.json").write_text(payload, encoding="utf-8")
    step = build_run_preview(config, ["plan_voiceover"], force=False, use_transcripts=True)["steps"][0]
    assert step["will_run"] == 0
    assert step["warnings"]


# ---------------------------------------------------------------------------
# Same-run cascade / deferred plan voiceover regression coverage
# ---------------------------------------------------------------------------


def _write_current_voiceover(config: AppConfig, analysis_path: Path, *, text: str = "harbor walk") -> Path:
    data = json.loads(analysis_path.read_text(encoding="utf-8"))
    data["index"] = data.get("index", analysis_path.stem[:3])
    out = config.scripts_dir / f"{analysis_path.stem}_voiceover.json"
    out.write_text(
        json.dumps({"voiceover": text, "_lineage": _current_voiceover_lineage(config, data)}),
        encoding="utf-8",
    )
    return out


def _write_current_plan(config: AppConfig, day: str = "day1") -> Path:
    from clio.tasks.plan import _collect_plan_clips, _plan_lineage_fingerprint

    config.plans_dir.mkdir(parents=True, exist_ok=True)
    clips, _, _ = _collect_plan_clips(config, day, None, filter_by_day=False, cancel_event=None, report=False)
    plan: dict[str, Any] = {
        "day_title": "Day 1",
        "theme": "harbor",
        "sequence": [{"index": "001", "title": "A", "use_timeline": "00:00-00:10"}],
        "source_inputs": [{"index": "001", "source_stem": "001_A", "match_stem": "A", "segment_offset_sec": 0}],
        "_lineage": _plan_lineage_fingerprint(config, clips, day_label=day),
    }
    path = config.plans_dir / f"{day}_plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    path.with_suffix(".md").write_text("# plan", encoding="utf-8")
    return path


def _prepare_reusable_downstream(tmp_path: Path) -> tuple[AppConfig, Path, Path]:
    """One analyzed clip with current voiceover, plan, and plan voiceover artifacts."""
    config, sources = _prepare_legacy_audio_project(tmp_path)
    analysis_path = _write_current_analysis(config, *sources[0])
    _write_current_voiceover(config, analysis_path)
    _write_current_plan(config)
    _write_current_planned_voiceover(config)
    return config, analysis_path, sources[0][1]


def _make_analysis_stale(analysis_path: Path) -> None:
    data = json.loads(analysis_path.read_text(encoding="utf-8"))
    data["_lineage_components"]["prompt"] = "stale-prompt"
    analysis_path.write_text(json.dumps(data), encoding="utf-8")


def _make_plan_stale(config: AppConfig, day: str = "day1") -> None:
    path = config.plans_dir / f"{day}_plan.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["_lineage"] = "stale-plan"
    path.write_text(json.dumps(data), encoding="utf-8")


def _read_output_snapshot(config: AppConfig) -> dict[Path, tuple[int, int]]:
    return {
        path: (path.stat().st_size, path.stat().st_mtime_ns)
        for path in config.paths.output_dir.rglob("*")
        if path.is_file()
    }


def _row(preview: dict[str, Any], name: str) -> dict[str, Any]:
    return next(step for step in preview["steps"] if step["name"] == name)


@pytest.mark.parametrize(("force", "expected_run", "expected_skip"), [(False, 0, 2), (True, 1, 1)])
def test_label_preview_skips_analyses_without_compressed_input(
    tmp_path: Path,
    force: bool,
    expected_run: int,
    expected_skip: int,
) -> None:
    config = _config(tmp_path / "videos", tmp_path / "output")
    config.texts_dir.mkdir(parents=True)
    (config.texts_dir / "001_stale.json").write_text(json.dumps({"index": 1}), encoding="utf-8")
    config.compressed_dir.mkdir()
    (config.compressed_dir / "002_current.mp4").write_bytes(b"compressed")
    (config.texts_dir / "002_current.json").write_text(json.dumps({"index": 2}), encoding="utf-8")
    labeled_dir = config.paths.output_dir / "labeled"
    labeled_dir.mkdir()
    (labeled_dir / "002_current_labeled.mp4").write_bytes(b"labeled")

    preview = build_run_preview(config, ["label"], force=force, use_transcripts=True)
    row = _row(preview, "label")

    assert row["total"] == 2
    assert row["will_run"] == expected_run
    assert row["will_skip"] == expected_skip
    delivery = next(stage for stage in preview["stages"] if stage["key"] == "voiceover_delivery")
    assert delivery["status"] == ("ready" if force else "reusable")
    assert preview["next_stage"] == ("voiceover_delivery" if force else None)


def test_preview_compress_rerun_cascades_to_reusable_analyze(tmp_path: Path, monkeypatch) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path)
    original, compressed = sources[0]
    _write_current_analysis(config, original, compressed)

    def missing_probe(*args):
        raise FileNotFoundError("ffprobe unavailable")

    monkeypatch.setattr("clio.ui.services.run_preview.resolve_binary", missing_probe)
    before = _read_output_snapshot(config)
    preview = build_run_preview(config, ["compress", "analyze"], force=False, use_transcripts=True)

    compress_row = _row(preview, "compress")
    analyze_row = _row(preview, "analyze")
    assert compress_row["will_run"] == 1
    assert analyze_row["cascade_from"] == ["compress"]
    assert analyze_row["cascade_assumed"] == 1
    assert analyze_row["will_run"] == 0
    assert analyze_row["will_skip"] == 1
    assert analyze_row["will_run_max"] == 1
    assert analyze_row["will_skip_min"] == 0
    assert analyze_row["estimate_is_minimum"] is True
    assert preview["totals"]["will_run"] == 1
    assert preview["totals"]["will_run_max"] == 2
    assert preview["totals"]["will_skip_min"] == 0
    assert preview["totals"]["estimate_is_minimum"] is True
    assert preview["analysis_rerun"] == {
        "required": True,
        "count": 1,
        "reasons": [{"key": "upstream", "count": 1}],
    }
    assert _read_output_snapshot(config) == before


def test_preview_transcribe_rerun_cascades_to_reusable_analyze(tmp_path: Path, monkeypatch) -> None:
    config, sources = _prepare_legacy_audio_project(tmp_path)
    original, compressed = sources[0]
    _write_current_analysis(config, original, compressed)

    def missing_probe(*args):
        raise FileNotFoundError("ffprobe unavailable")

    monkeypatch.setattr("clio.ui.services.run_preview.resolve_binary", missing_probe)
    monkeypatch.setattr("clio.ui.services.run_preview.check_asr_ready", _asr_ready)
    preview = build_run_preview(config, ["transcribe", "analyze"], force=False, use_transcripts=True)

    assert _row(preview, "transcribe")["will_run"] == 1
    analyze_row = _row(preview, "analyze")
    # A transcript regenerated in this run invalidates the analysis input, so
    # analysis is confirmed work rather than a merely uncertain reusable row.
    assert analyze_row["will_run"] == 1
    assert analyze_row["will_skip"] == 0
    assert preview["analysis_rerun"]["reasons"] == [{"key": "upstream", "count": 1}]


def test_preview_analyze_rerun_cascades_to_reusable_voiceover_and_plan(tmp_path: Path) -> None:
    config, analysis_path, _compressed = _prepare_reusable_downstream(tmp_path)
    _make_analysis_stale(analysis_path)
    # Rebuild downstream artifacts against the stale analysis so they are
    # currently reusable and only become uncertain because analyze will rerun.
    _write_current_voiceover(config, analysis_path)
    _write_current_plan(config)

    preview = build_run_preview(
        config,
        ["analyze", "voiceover", "plan"],
        force=False,
        use_transcripts=True,
    )

    assert _row(preview, "analyze")["will_run"] == 1
    voiceover = _row(preview, "voiceover")
    assert voiceover["cascade_from"] == ["analyze"]

    plan = _row(preview, "plan")
    # Plan consumes both analysis and voiceover. Since the selected voiceover
    # step can rerun after analysis changes, plan must show the whole chain.
    assert plan["cascade_from"] == ["analyze", "voiceover"]
    for row in (voiceover, plan):
        assert row["will_run"] == 0
        assert row["will_skip"] == 1
        assert row["will_run_max"] == 1
        assert row["will_skip_min"] == 0
        assert row["estimate_is_minimum"] is True


def test_preview_selecting_only_downstream_steps_does_not_cascade(tmp_path: Path) -> None:
    config, _analysis, _compressed = _prepare_reusable_downstream(tmp_path)
    preview = build_run_preview(
        config,
        ["voiceover", "plan", "plan_voiceover"],
        force=False,
        use_transcripts=True,
    )

    for name in ("voiceover", "plan", "plan_voiceover"):
        row = _row(preview, name)
        assert row["will_run"] == 0
        assert row["will_skip"] == 1
        assert "cascade_from" not in row
        assert "cascade_assumed" not in row
    assert preview["totals"]["will_run_max"] == 0
    assert preview["totals"]["will_skip_min"] == 3
    assert preview["totals"]["estimate_is_minimum"] is False


def test_preview_plan_and_plan_voiceover_wait_for_same_run_plan(tmp_path: Path) -> None:
    config, _analysis, _compressed = _prepare_reusable_downstream(tmp_path)
    _make_plan_stale(config)

    preview = build_run_preview(config, ["plan", "plan_voiceover"], force=False, use_transcripts=True)

    assert _row(preview, "plan")["will_run"] == 1
    deferred = _row(preview, "plan_voiceover")
    assert deferred["deferred"] is True
    assert deferred["waiting_on"] == ["plan"]
    assert deferred["warnings"] == []
    assert deferred["will_run"] == 0
    assert deferred["will_skip"] == 0
    assert deferred["will_run_max"] == 1
    assert deferred["will_skip_min"] == 0
    assert deferred["estimate_is_minimum"] is True
    assert "cascade_from" not in deferred
    assert "cascade_assumed" not in deferred

    delivery = next(stage for stage in preview["stages"] if stage["key"] == "voiceover_delivery")
    assert delivery["status"] == "waiting"
    assert delivery["deferred"] is True
    assert delivery["waiting_on"] == ["plan"]
    assert delivery["blockers"] == []
    assert preview["next_stage"] == "plan_alignment"
    assert preview["blockers"] == []
    assert preview["totals"]["deferred_steps"] == 1
    assert preview["totals"]["estimate_is_minimum"] is True


def test_preview_plan_voiceover_without_selected_or_existing_plan_stays_blocked(tmp_path: Path) -> None:
    config, _analysis, _compressed = _prepare_reusable_downstream(tmp_path)
    (config.plans_dir / "day1_plan.json").unlink()
    (config.plans_dir / "day1_plan.md").unlink()

    preview = build_run_preview(config, ["plan_voiceover"], force=False, use_transcripts=True)

    row = _row(preview, "plan_voiceover")
    assert row["will_run"] == 0
    assert row["warnings"]
    assert "waiting_on" not in row
    delivery = next(stage for stage in preview["stages"] if stage["key"] == "voiceover_delivery")
    assert delivery["status"] == "blocked"
    assert preview["blockers"]
    assert preview["next_stage"] == "voiceover_delivery"


def test_preview_copies_per_step_counts_without_mixing_day_and_media_units(tmp_path: Path) -> None:
    config, _analysis, _compressed = _prepare_reusable_downstream(tmp_path)
    from clio.tasks._video_loader import save_selected_videos

    project_dir = config.project_dir
    assert project_dir is not None
    sources: list[Path] = [project_dir / "A.mp4"]
    for index in range(2, 182):
        source = project_dir / f"clip_{index:03d}.mp4"
        compressed = config.compressed_dir / f"{index:03d}_clip_{index}.mp4"
        source.write_bytes(b"source")
        compressed.write_bytes(b"compressed")
        analysis = _write_current_analysis(config, source, compressed)
        _write_current_voiceover(config, analysis)
        sources.append(source)
    save_selected_videos(project_dir, sources)

    preview = build_run_preview(
        config,
        ["consistency", "voiceover", "plan", "plan_voiceover"],
        force=False,
        use_transcripts=True,
    )

    alignment = next(stage for stage in preview["stages"] if stage["key"] == "plan_alignment")
    counts = {row["name"]: row for row in alignment["step_counts"]}
    assert counts["consistency"]["will_run"] == 1
    assert counts["consistency"]["will_skip"] == 0
    assert counts["voiceover"]["will_run"] == 0
    assert counts["voiceover"]["will_skip"] == 181
    assert counts["plan"]["will_run"] == 1
    assert counts["plan"]["will_skip"] == 0
    assert alignment["will_run"] == 2
    assert alignment["will_skip"] == 181

    delivery = next(stage for stage in preview["stages"] if stage["key"] == "voiceover_delivery")
    plan_voiceover = next(row for row in delivery["step_counts"] if row["name"] == "plan_voiceover")
    assert plan_voiceover["deferred"] is True
    assert plan_voiceover["waiting_on"] == ["plan"]
    assert delivery["waiting_on"] == ["plan"]


def test_preview_plan_voiceover_waits_when_cascade_makes_plan_possibly_run(tmp_path: Path) -> None:
    config, analysis_path, _compressed = _prepare_reusable_downstream(tmp_path)
    _make_analysis_stale(analysis_path)
    # Keep voiceover and plan deterministic to preview, while analysis itself
    # is confirmed to rerun. Their fate depends on the new analysis output.
    _write_current_voiceover(config, analysis_path)
    _write_current_plan(config)

    preview = build_run_preview(
        config,
        ["analyze", "plan", "plan_voiceover"],
        force=False,
        use_transcripts=True,
    )

    plan_row = _row(preview, "plan")
    assert plan_row["will_run"] == 0
    assert plan_row["cascade_from"] == ["analyze"]
    assert plan_row["will_run_max"] == 1
    deferred = _row(preview, "plan_voiceover")
    assert deferred["deferred"] is True
    assert deferred["waiting_on"] == ["plan"]
    assert deferred["warnings"] == []
    assert deferred["will_run_max"] == 1
    assert "cascade_from" not in deferred
    delivery = next(stage for stage in preview["stages"] if stage["key"] == "voiceover_delivery")
    assert delivery["status"] == "waiting"
    assert preview["blockers"] == []
    assert preview["next_stage"] == "ai_analysis"


def test_preview_plan_voiceover_waits_even_with_stale_existing_output(tmp_path: Path) -> None:
    config, _analysis, _compressed = _prepare_reusable_downstream(tmp_path)
    _make_plan_stale(config)
    (config.scripts_dir / "day1_plan_voiceover.json").write_text(
        json.dumps({"_lineage": "stale-plan-voiceover"}),
        encoding="utf-8",
    )

    preview = build_run_preview(config, ["plan", "plan_voiceover"], force=False, use_transcripts=True)

    deferred = _row(preview, "plan_voiceover")
    assert deferred["deferred"] is True
    assert deferred["will_skip"] == 0
    assert deferred["will_run_max"] == 1
    assert deferred["estimate_is_minimum"] is True
    assert deferred["planned_calls"] == 0
    assert deferred["estimated_prompt_tokens"] == 0
    assert deferred["estimated_completion_tokens"] == 0
    assert deferred["estimated_cost_usd"] == 0.0
    assert deferred["estimate_status"] == "not_applicable"
    delivery = next(stage for stage in preview["stages"] if stage["key"] == "voiceover_delivery")
    assert delivery["estimate"]["planned_calls"] == 0
    assert delivery["estimate"]["estimate_status"] == "not_applicable"
    assert preview["totals"]["planned_calls"] == _row(preview, "plan")["planned_calls"]


def test_delivery_stage_counts_deduplicated_identities(tmp_path: Path) -> None:
    """Reference-project symptom: one clip analysed under two indexes.

    ``001_clip`` is stale (its compressed media is gone); ``182_clip`` is the
    current analysis. The delivery stage must treat them as one media identity.
    """
    config = _config(tmp_path / "videos", tmp_path / "output")
    config.compressed_dir.mkdir(parents=True)
    (config.compressed_dir / "182_clip.mp4").write_bytes(b"compressed")
    stable = {
        "index": 1,
        "source_file": "clip.MP4",
        "compressed_file": "001_clip.mp4",
        "media_identity": {"original_stem": "clip", "compressed_stem": "001_clip", "index": "001"},
    }
    current = {
        "index": 182,
        "source_file": "clip.MP4",
        "compressed_file": "182_clip.mp4",
        "media_identity": {"original_stem": "clip", "compressed_stem": "182_clip", "index": "182"},
    }
    config.texts_dir.mkdir(parents=True)
    (config.texts_dir / "001_clip.json").write_text(json.dumps(stable), encoding="utf-8")
    (config.texts_dir / "182_clip.json").write_text(json.dumps(current), encoding="utf-8")

    preview = build_run_preview(config, ["plan_voiceover", "label"], force=False, use_transcripts=True)
    delivery = next(stage for stage in preview["stages"] if stage["key"] == "voiceover_delivery")

    assert delivery["total"] == 1


# ---------------------------------------------------------------------------
# P2 preview review fixes (R-41 .. R-48)
# ---------------------------------------------------------------------------


def _asr_ready(_config: AppConfig):  # type: ignore[no-untyped-def]
    from types import SimpleNamespace

    return SimpleNamespace(ready=True, display_name="local", error="")


def _asr_not_ready(_config: AppConfig):  # type: ignore[no-untyped-def]
    from types import SimpleNamespace

    return SimpleNamespace(ready=False, display_name="local", error="binary missing")


def _prepare_preview_project(
    tmp_path: Path,
    names: list[str],
    *,
    durations: dict[str, float] | None = None,
    settings: dict[str, Any] | None = None,
) -> tuple[AppConfig, list[tuple[Path, Path]]]:
    """Create selected sources plus compressed artifacts with probe-free sidecars."""
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    input_dir.mkdir(parents=True)
    compressed_dir.mkdir(parents=True)
    durations = durations or {}
    from clio.tasks.compress import _compress_settings_fingerprint

    config = _config(input_dir, output_dir)
    pairs: list[tuple[Path, Path]] = []
    for index, name in enumerate(names, start=1):
        original = input_dir / name
        compressed = compressed_dir / f"{index:03d}_{Path(name).stem}.mp4"
        original.write_bytes(f"source-{name}".encode())
        compressed.write_bytes(f"compressed-{name}".encode())
        duration = durations.get(name, 10.0)
        VideoMeta.build(
            original,
            compressed,
            duration,
            duration,
            compress_settings=settings if settings is not None else _compress_settings_fingerprint(config),
        ).write(compressed)
        pairs.append((original, compressed))
    from clio.tasks._video_loader import save_selected_videos

    save_selected_videos(input_dir, [original for original, _compressed in pairs])
    return config, pairs


def test_preview_transcript_model_change_marks_transcribe_and_analyze_to_redo(tmp_path, monkeypatch) -> None:
    """R-41: changing whisper.model_size invalidates both cached artifacts."""
    from clio.i18n import t
    from clio.tasks.analyze import _analysis_lineage_components, _lineage_fingerprint_from_components

    config, pairs = _prepare_preview_project(tmp_path, ["A.mp4"])
    original, compressed = pairs[0]
    monkeypatch.setattr("clio.ui.services.run_preview.check_asr_ready", _asr_ready)
    _write_cached_transcript(config, compressed, with_segments=True)
    context = json.dumps(
        {"source_stem": compressed.stem, "segments": [{"start": 0.0, "end": 1.0, "text": "hello"}]},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    components = _analysis_lineage_components(config, None, None, context, multi_window=False, compressed=compressed)
    config.texts_dir.mkdir(parents=True, exist_ok=True)
    (config.texts_dir / f"{compressed.stem}.json").write_text(
        json.dumps(
            {
                "index": 1,
                "title": "A",
                "source_file": original.name,
                "_lineage": _lineage_fingerprint_from_components(components),
                "_lineage_components": components,
            }
        ),
        encoding="utf-8",
    )

    before = build_run_preview(config, ["transcribe", "analyze"], force=False, use_transcripts=True)
    assert [row["will_skip"] for row in before["steps"]] == [1, 1]
    assert t("api.preview_transcribe_disabled") not in before["steps"][0]["warnings"]

    assert config.project_cfg is not None
    config.project_cfg.whisper.model_size = "small"
    after = build_run_preview(config, ["transcribe", "analyze"], force=False, use_transcripts=True)
    assert [row["will_run"] for row in after["steps"]] == [1, 1]
    assert [row["will_skip"] for row in after["steps"]] == [0, 0]


def test_preview_compress_matches_same_named_sources_by_resolved_path(tmp_path, monkeypatch) -> None:
    """R-42: two same-named videos in different dirs keep independent reuse."""
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    a_dir = input_dir / "a"
    b_dir = input_dir / "b"
    a_dir.mkdir(parents=True)
    b_dir.mkdir(parents=True)
    compressed_dir.mkdir(parents=True)
    a = a_dir / "clip.mp4"
    b = b_dir / "clip.mp4"
    a.write_bytes(b"a")
    b.write_bytes(b"b")
    config = _config(input_dir, output_dir)
    monkeypatch.setattr("clio.ui.services.run_preview.resolve_binary", lambda *a: "ffprobe")
    monkeypatch.setattr("clio.tasks.compress.get_duration_sec", lambda *a: 10)
    from clio.tasks.compress import _compress_settings_fingerprint

    settings = _compress_settings_fingerprint(config)
    comp_a = compressed_dir / "001_clip.mp4"
    comp_b = compressed_dir / "002_clip.mp4"
    comp_a.write_bytes(b"ca")
    comp_b.write_bytes(b"cb")
    VideoMeta.build(a, comp_a, 10.0, 10.0, compress_settings=settings).write(comp_a)
    changed = {**settings, "codec": "libx265"}
    VideoMeta.build(b, comp_b, 10.0, 10.0, compress_settings=changed).write(comp_b)

    from clio.tasks._video_loader import save_selected_videos

    save_selected_videos(input_dir, [a, b])
    preview = build_run_preview(config, ["compress"], force=False, use_transcripts=True)
    step = preview["steps"][0]
    assert step["total"] == 2
    assert step["will_run"] == 1
    assert step["will_skip"] == 1


def test_preview_new_media_raises_downstream_limits(tmp_path, monkeypatch) -> None:
    """R-43: newly added sources extend voiceover/label upper limits."""
    config, pairs = _prepare_preview_project(tmp_path, ["A.mp4"])
    monkeypatch.setattr("clio.ui.services.run_preview.resolve_binary", lambda *a: "ffprobe")
    monkeypatch.setattr("clio.tasks.compress.get_duration_sec", lambda *a: 10)
    original, compressed = pairs[0]
    config.texts_dir.mkdir(parents=True, exist_ok=True)
    _write_current_analysis(config, original, compressed)
    input_dir = config.project_dir
    assert input_dir is not None
    for name in ("new1.mp4", "new2.mp4"):
        (input_dir / name).write_bytes(b"new")
    from clio.tasks._video_loader import save_selected_videos

    save_selected_videos(input_dir, [original, input_dir / "new1.mp4", input_dir / "new2.mp4"])

    preview = build_run_preview(
        config,
        ["compress", "analyze", "voiceover", "label"],
        force=False,
        use_transcripts=True,
    )
    by_name = {row["name"]: row for row in preview["steps"]}
    assert by_name["compress"]["will_run"] == 2
    assert by_name["voiceover"]["total"] == 3
    assert by_name["voiceover"]["will_run_max"] >= 2
    assert by_name["label"]["total"] == 3
    assert by_name["label"]["will_run_max"] >= 2


def test_preview_excludes_runtime_skipped_analyses_and_warns(tmp_path) -> None:
    """R-44: over-long and unreadable-duration items cost nothing in preview."""
    from clio.i18n import t

    config, pairs = _prepare_preview_project(
        tmp_path,
        ["short.mp4", "long.mp4", "broken.mp4"],
        durations={"short.mp4": 60.0, "long.mp4": 700.0},
    )
    # The third artifact has no sidecar and no ffprobe, so runtime skips it.
    (config.compressed_dir / "003_broken.mp4").unlink(missing_ok=True)
    (config.compressed_dir / "003_broken.vmeta").unlink(missing_ok=True)
    (config.compressed_dir / "003_broken.mp4").write_bytes(b"broken")
    assert config.project_cfg is not None
    config.project_cfg.analyze.max_analyze_duration_min = 10

    preview = build_run_preview(config, ["analyze"], force=True, use_transcripts=True)
    step = preview["steps"][0]
    assert step["total"] == 1
    assert step["will_run"] == 1
    assert step["estimated_prompt_tokens"] > 0
    assert t("api.preview_analyze_skipped_too_long", {"count": 1}) in step["warnings"]
    assert t("api.preview_analyze_skipped_no_duration", {"count": 1}) in step["warnings"]


def test_preview_transcribe_warns_when_asr_not_ready(tmp_path, monkeypatch) -> None:
    """R-44: ASR-not-ready means runtime skips every transcription item."""
    from clio.i18n import t

    config, _pairs = _prepare_preview_project(tmp_path, ["A.mp4"])
    monkeypatch.setattr("clio.ui.services.run_preview.check_asr_ready", _asr_not_ready)
    preview = build_run_preview(config, ["transcribe"], force=False, use_transcripts=True)
    step = preview["steps"][0]
    assert step["total"] == 1
    assert step["will_run"] == 0
    assert step["planned_calls"] == 0
    assert t("api.preview_transcribe_not_ready") in step["warnings"]


def test_preview_large_project_probe_calls_are_bounded(tmp_path, monkeypatch) -> None:
    """R-45: one reuse snapshot keeps ffprobe calls linear in video count."""
    import time

    import clio.utils as utils

    count = 600
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    compressed_dir = output_dir / "compressed"
    input_dir.mkdir(parents=True)
    compressed_dir.mkdir(parents=True)
    sources: list[Path] = []
    for index in range(count):
        original = input_dir / f"clip{index:04d}.mp4"
        compressed = compressed_dir / f"{index + 1:03d}_clip{index:04d}.mp4"
        original.write_bytes(b"src")
        compressed.write_bytes(b"cmp")
        sources.append(original)
    from clio.tasks._video_loader import save_selected_videos

    save_selected_videos(input_dir, sources)
    config = _config(input_dir, output_dir)
    monkeypatch.setattr("clio.ui.services.run_preview.check_asr_ready", _asr_ready)
    monkeypatch.setattr("clio.ui.services.run_preview.resolve_binary", lambda *a: "ffprobe")
    monkeypatch.setattr("clio.tasks.analyze.resolve_binary", lambda *a: "ffprobe")
    monkeypatch.setattr("clio.utils.resolve_binary", lambda *a: "ffprobe")
    probe_calls: list[list[str]] = []

    def fake_probe(cmd, **_kwargs):  # type: ignore[no-untyped-def]
        probe_calls.append(list(cmd))
        return subprocess.CompletedProcess(list(cmd), 0, "10", "")

    monkeypatch.setattr("clio.utils.run_probe", fake_probe)
    utils._PROBE_INFO_CACHE.clear()
    assert 4 * count <= utils._PROBE_INFO_CACHE_MAX

    started = time.perf_counter()
    preview = build_run_preview(config, ["analyze"], force=True, use_transcripts=True)
    elapsed = time.perf_counter() - started
    print(f"R-45: {count} videos, {len(probe_calls)} ffprobe calls, {elapsed:.2f}s")
    assert preview["steps"][0]["total"] == count
    assert len(probe_calls) <= 4 * count


def test_preview_ignores_leftover_split_file(tmp_path) -> None:
    """R-46: preview uses the runtime analysis-item collector."""
    config, pairs = _prepare_preview_project(tmp_path, ["A.mp4"])
    _original, compressed = pairs[0]
    leftover = compressed.with_name(f"{compressed.stem}_seg2.mp4")
    leftover.write_bytes(b"leftover")

    preview = build_run_preview(config, ["analyze"], force=False, use_transcripts=True)
    assert preview["steps"][0]["total"] == 1


def test_preview_ignores_removed_video_in_voiceover_and_overwrites(tmp_path) -> None:
    """R-47: removed videos produce no voiceover count or overwrite prompt."""
    config, pairs = _prepare_preview_project(tmp_path, ["A.mp4", "B.mp4"])
    config.texts_dir.mkdir(parents=True, exist_ok=True)
    config.scripts_dir.mkdir(parents=True, exist_ok=True)
    for original, compressed in pairs:
        analysis_path = _write_current_analysis(config, original, compressed)
        voiceover = _write_current_voiceover(config, analysis_path)
        voiceover.write_text(
            json.dumps({"voiceover": "stale", "_lineage": "stale", "_user_edited": True}),
            encoding="utf-8",
        )
        (voiceover.with_suffix(".md")).write_text("stale", encoding="utf-8")
    input_dir = config.project_dir
    assert input_dir is not None
    from clio.tasks._video_loader import save_selected_videos

    save_selected_videos(input_dir, [pairs[0][0]])

    preview = build_run_preview(config, ["voiceover"], force=False, use_transcripts=True)
    step = preview["steps"][0]
    assert step["total"] == 1
    items = preview["artifact_overwrite"]["items"]
    assert all("001_A" in item for item in items)
    assert not any("002_B" in item for item in items)


def test_preview_analyze_cost_uses_3fps_frame_and_audio_formula(tmp_path) -> None:
    """R-48: fixed duration/resolution matches the documented token formula."""
    config, _pairs = _prepare_preview_project(tmp_path, ["A.mp4"], durations={"A.mp4": 60.0})
    config = _price_ai_tasks(config)
    assert config.project_cfg is not None
    config.project_cfg.analyze.media_resolution = "low"

    preview = build_run_preview(config, ["analyze"], force=True, use_transcripts=True)
    step = preview["steps"][0]
    # 60s * 3 fps * 66 tokens/frame + 60s * 32 audio tokens/s + 1200 overhead.
    assert step["estimated_prompt_tokens"] == 1200 + 60 * 3 * 66 + 60 * 32
    assert step["estimated_completion_tokens"] == 900
    assert step["estimated_cost_usd"] == pytest.approx(0.0168)
    formula = preview["estimate_formula"]
    assert "3 fps" in formula and "66 tokens/frame" in formula and "32 audio tokens/sec" in formula
