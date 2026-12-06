"""Tests for clio/tasks/analyze.py — run_analyze_all."""

from __future__ import annotations

import json
import threading
from datetime import timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from clio.analyze_windows import select_sparse_retry_gap
from clio.config import AppConfig
from clio.tasks.analyze import run_analyze_all
from clio.vmeta import VideoMeta


def _cfg(tmp_path: Path) -> AppConfig:
    cfg = SimpleNamespace(
        paths=SimpleNamespace(
            output_dir=tmp_path / "output",
            ffmpeg="ffmpeg",
            ffprobe="ffprobe",
        ),
        compressed_dir=tmp_path / "output" / "compressed",
        texts_dir=tmp_path / "output" / "texts",
        summary_csv=tmp_path / "output" / "summary.csv",
        naming=SimpleNamespace(index_width=3),
        analyze=SimpleNamespace(
            skip_existing=False,
            max_analyze_duration_min=30,
            window_max_min=15,
            window_overlap_sec=20,
            media_resolution="medium",
            max_workers=1,
        ),
        ai=SimpleNamespace(context=""),
        compress=SimpleNamespace(fps=3, max_width=640),
        plan=SimpleNamespace(max_clips_per_day=10, target_duration_sec=300),
        script=SimpleNamespace(target_words=150),
        project_dir=tmp_path / "project",
    )
    Path(cfg.project_dir).mkdir(parents=True, exist_ok=True)
    cfg.compressed_dir.mkdir(parents=True, exist_ok=True)
    cfg.texts_dir.mkdir(parents=True, exist_ok=True)
    return cast(AppConfig, cfg)


def _add_original(cfg, name: str = "GL010695.mp4"):
    from clio.tasks._video_loader import load_selected_videos, save_selected_videos

    Path(cfg.project_dir).mkdir(parents=True, exist_ok=True)
    src = Path(cfg.project_dir) / name
    src.write_bytes(b"\x00" * 1000)
    existing = load_selected_videos(cfg.project_dir)
    if src.resolve() not in {p.resolve() for p in existing}:
        existing.append(src)
    save_selected_videos(cfg.project_dir, existing)
    return src


def _common_mocks(monkeypatch):
    """Shared mocks for analyz tests — resolve_binary, probe_video_info."""
    # _write_csv (in _helpers.py) calls resolve_binary + probe_video_info
    monkeypatch.setattr("clio.tasks._helpers.resolve_binary", lambda *a: "ffprobe")
    monkeypatch.setattr("clio.tasks._helpers.probe_video_info", lambda *a, **kw: {})
    # run_analyze_all (in analyze.py) also calls resolve_binary for duration gate
    monkeypatch.setattr("clio.tasks.analyze.resolve_binary", lambda *a: "ffprobe")
    monkeypatch.setattr("clio.tasks.analyze.detect_scene_boundaries", lambda *a, **kw: [])
    monkeypatch.setattr("clio.tasks.analyze.select_sparse_retry_gap", lambda *a, **kw: None)
    # Prevent AI calls
    monkeypatch.setattr("clio.tasks.analyze._build_stem", lambda idx, title, cfg: f"{idx:03d}_{title}")
    monkeypatch.setattr("clio.tasks.analyze._write_text_file", lambda *a: None)


def _cache_fields(
    cfg: AppConfig,
    compressed: Path,
    *,
    context_override: str | None = None,
    transcript_context: str = "",
) -> dict[str, object]:
    from clio.tasks.analyze import _analysis_lineage_components, _lineage_fingerprint_from_components

    components = _analysis_lineage_components(
        cfg,
        context_override=context_override,
        transcript_context=transcript_context,
        compressed=compressed,
    )
    return {
        "_lineage": _lineage_fingerprint_from_components(components),
        "_lineage_components": components,
    }


def _current_window_hash(cfg: AppConfig, compressed: Path) -> str:
    from clio.tasks.analyze import _analysis_lineage_components

    components = _analysis_lineage_components(cfg, None, None, "", multi_window=True, compressed=compressed)
    return components["window"]


def _multiwindow_cache_fields(cfg: AppConfig, compressed: Path, *, legacy_window: bool) -> dict[str, object]:
    from clio.tasks.analyze import (
        _analysis_lineage_components,
        _legacy_window_component_hash,
        _lineage_fingerprint_from_components,
    )

    components = _analysis_lineage_components(cfg, None, None, "", multi_window=True, compressed=compressed)
    if legacy_window:
        components = dict(components)
        components["window"] = _legacy_window_component_hash(cfg, None, multi_window=True)
    return {
        "_lineage": _lineage_fingerprint_from_components(components),
        "_lineage_components": components,
    }


def test_window_call_writes_matching_transcript_slice_to_analysis(monkeypatch, tmp_path: Path):
    from clio.tasks.analyze import _window_one_call

    cfg = _cfg(tmp_path)
    transcript = json.dumps(
        {
            "source_stem": "X",
            "segments": [
                {"start": 0.0, "end": 10.0, "text": "本窗口台词"},
                {"start": 100.0, "end": 110.0, "text": "窗口外台词"},
            ],
        }
    )
    injected: dict[str, str] = {}

    def _fake_analyze(_path, _config, **kwargs):
        injected["transcript"] = kwargs["transcript_context"]
        return {"title": "t", "summary": "s", "timeline": []}

    monkeypatch.setattr("clio.tasks.analyze.analyze_video", _fake_analyze)

    analysis = _window_one_call(
        tmp_path / "clip.mp4",
        config=cfg,
        token_store=None,
        cancel_event=None,
        effective_context=None,
        task_prompts=None,
        transcript_context=transcript,
        start_sec=0.0,
        end_sec=20.0,
    )

    assert "本窗口台词" in injected["transcript"]
    assert "窗口外台词" not in injected["transcript"]
    assert analysis["transcript_context"]["segments"][0]["text"] == "本窗口台词"


def test_effective_context_falls_back_when_gpmf_enrichment_fails(monkeypatch, tmp_path: Path, capsys):
    from clio.tasks.analyze import _effective_analysis_context

    cfg = _cfg(tmp_path)
    original = tmp_path / "video.mp4"
    original.write_bytes(b"video")

    def fail(*args, **kwargs):
        raise ValueError("broken sidecar")

    monkeypatch.setattr("clio.gpmf.merge_telemetry_into_context", fail)

    assert _effective_analysis_context(cfg, original, "base context") == "base context"
    assert "继续使用基础 context" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("analyze", "max_analyze_duration_min", 45),
        ("analyze", "window_max_min", 16),
        ("analyze", "window_overlap_sec", 25),
        ("analyze", "media_resolution", "high"),
    ],
)
def test_analysis_lineage_changes_with_window_settings(tmp_path: Path, section: str, field: str, value: object):
    from clio.tasks.analyze import _analysis_lineage_fingerprint

    cfg = _cfg(tmp_path)
    base = _analysis_lineage_fingerprint(cfg)
    setattr(getattr(cfg, section), field, value)

    assert _analysis_lineage_fingerprint(cfg) != base


def test_analysis_lineage_ignores_uncompressed_setting_changes(tmp_path: Path):
    from clio.tasks.analyze import _analysis_lineage_fingerprint

    cfg = _cfg(tmp_path)
    compressed = cfg.compressed_dir / "001_A.mp4"
    compressed.write_bytes(b"compressed")
    baseline = _analysis_lineage_fingerprint(cfg, compressed=compressed)

    compress = cast(Any, cfg.compress)
    compress.codec = "libx265"
    compress.fps = 30
    compress.remove_audio = True
    compress.crf = 28
    compress.target_size_mb = 8
    compress.max_width = 1280

    assert _analysis_lineage_fingerprint(cfg, compressed=compressed) == baseline


def test_analysis_lineage_tracks_actual_compressed_identity(tmp_path: Path):
    from clio.tasks.analyze import _analysis_lineage_fingerprint

    cfg = _cfg(tmp_path)
    original = tmp_path / "A.mp4"
    original.write_bytes(b"source")
    compressed = cfg.compressed_dir / "001_A.mp4"
    compressed.write_bytes(b"compressed")
    meta = VideoMeta.build(original, compressed, 10.0, 10.0)
    meta.write(compressed)
    baseline = _analysis_lineage_fingerprint(cfg, compressed=compressed)

    meta.target_size += 1
    meta.write(compressed)
    assert _analysis_lineage_fingerprint(cfg, compressed=compressed) != baseline

    with_meta_change = _analysis_lineage_fingerprint(cfg, compressed=compressed)
    compressed.write_bytes(b"compressed-plus")
    assert _analysis_lineage_fingerprint(cfg, compressed=compressed) != with_meta_change


def test_analysis_cache_status_reports_component_reasons(tmp_path: Path):
    from clio.tasks.analyze import analysis_cache_status

    cfg = _cfg(tmp_path)
    original = _add_original(cfg, "GL010695.mp4")
    compressed = cfg.compressed_dir / "001_GL010695.mp4"
    compressed.write_bytes(b"video")
    fields = _cache_fields(cfg, compressed)
    cached = {
        "title": "Cached",
        "source_file": original.name,
        **fields,
    }
    cache_path = cfg.texts_dir / "001_Cached.json"
    cache_path.write_text(json.dumps(cached), encoding="utf-8")
    cfg.analyze.skip_existing = True

    current = analysis_cache_status(
        cfg,
        compressed,
        original,
        "001",
        overwrite=False,
        context_override=None,
        task_prompts=None,
        duration_sec=10.0,
    )
    assert current.accepted
    assert current.reasons == ()

    cfg.analyze.window_max_min = 12
    changed = analysis_cache_status(
        cfg,
        compressed,
        original,
        "001",
        overwrite=False,
        context_override=None,
        task_prompts=None,
        duration_sec=10.0,
    )
    assert not changed.accepted
    assert changed.reasons == ("window",)


def test_analysis_cache_status_does_not_accept_legacy_without_confirmation(tmp_path: Path):
    from clio.tasks.analyze import analysis_cache_status

    cfg = _cfg(tmp_path)
    original = _add_original(cfg, "GL010695.mp4")
    compressed = cfg.compressed_dir / "001_GL010695.mp4"
    compressed.write_bytes(b"video")
    (cfg.texts_dir / "001_Legacy.json").write_text(
        json.dumps({"title": "Legacy", "source_file": original.name}),
        encoding="utf-8",
    )
    cfg.analyze.skip_existing = True

    status = analysis_cache_status(
        cfg,
        compressed,
        original,
        "001",
        overwrite=False,
        context_override=None,
        task_prompts=None,
        duration_sec=10.0,
    )
    assert not status.accepted
    assert status.rerun_required
    assert status.legacy
    assert status.reasons == ("legacy",)


def test_window_summary_lineage_ignores_refine_text_but_tracks_video_analyze(tmp_path: Path):
    """The summary text model must not invalidate the expensive video analysis."""
    from clio.config import TaskConfig
    from clio.tasks.analyze import _analysis_lineage_fingerprint

    cfg = _cfg(tmp_path)
    ai = cast(Any, cfg.ai)
    ai.tasks = {
        "refine_text": TaskConfig(provider="text", model="model-a"),
        "video_analyze": TaskConfig(provider="text", model="model-a"),
    }
    ai.providers = {"text": SimpleNamespace(type="openai", base_url="", max_tokens=0)}
    single_before = _analysis_lineage_fingerprint(cfg)
    multi_before = _analysis_lineage_fingerprint(cfg, multi_window=True)

    cfg.ai.tasks["refine_text"] = TaskConfig(provider="text", model="model-b")

    assert _analysis_lineage_fingerprint(cfg) == single_before
    assert _analysis_lineage_fingerprint(cfg, multi_window=True) == multi_before

    # A real video-analysis input change must still invalidate the cache.
    cfg.ai.tasks["video_analyze"] = TaskConfig(provider="text", model="model-c")
    assert _analysis_lineage_fingerprint(cfg) != single_before
    assert _analysis_lineage_fingerprint(cfg, multi_window=True) != multi_before


def test_old_multiwindow_cache_survives_refine_text_model_change(tmp_path: Path):
    from clio.analyze_windows import build_analyze_windows
    from clio.config import TaskConfig
    from clio.tasks.analyze import analysis_cache_status

    cfg = _cfg(tmp_path)
    original = _add_original(cfg, "GL010695.mp4")
    compressed = cfg.compressed_dir / "001_GL010695.mp4"
    compressed.write_bytes(b"video")
    ai = cast(Any, cfg.ai)
    ai.tasks = {
        "refine_text": TaskConfig(provider="text", model="old-summary"),
        "video_analyze": TaskConfig(provider="text", model="video"),
    }
    ai.providers = {"text": SimpleNamespace(type="openai", base_url="", max_tokens=0)}
    fields = _multiwindow_cache_fields(cfg, compressed, legacy_window=True)
    cache_path = cfg.texts_dir / "001_Cached.json"
    cache_path.write_text(
        json.dumps(
            {
                "title": "Cached",
                "source_file": original.name,
                "analyze_windows": [
                    {"i": window.index, "start_sec": window.start_sec, "end_sec": window.end_sec}
                    for window in build_analyze_windows(2000.0, 15, 20)
                ],
                **fields,
            }
        ),
        encoding="utf-8",
    )
    cfg.analyze.skip_existing = True
    ai.tasks["refine_text"] = TaskConfig(provider="text", model="new-summary")

    status = analysis_cache_status(
        cfg,
        compressed,
        original,
        "001",
        overwrite=False,
        context_override=None,
        task_prompts=None,
        duration_sec=2000.0,
        use_transcripts=True,
    )
    assert status.accepted
    assert status.reasons == ()


def test_multiwindow_legacy_window_component_stays_accepted(tmp_path: Path):
    from clio.tasks.analyze import analysis_cache_status, reanalyze_if_needed

    cfg = _cfg(tmp_path)
    original = _add_original(cfg, "GL010695.mp4")
    compressed = cfg.compressed_dir / "001_GL010695.mp4"
    compressed.write_bytes(b"video")
    fields = _multiwindow_cache_fields(cfg, compressed, legacy_window=True)
    (cfg.texts_dir / "001_Legacy.json").write_text(
        json.dumps({"title": "Legacy", "source_file": original.name, **fields}), encoding="utf-8"
    )
    cfg.analyze.skip_existing = True

    status = analysis_cache_status(
        cfg,
        compressed,
        original,
        "001",
        overwrite=False,
        context_override=None,
        task_prompts=None,
        duration_sec=2000.0,
        use_transcripts=True,
    )
    assert status.accepted
    assert status.legacy is False
    assert (
        reanalyze_if_needed(cfg, compressed, original, idx_str="001", duration_sec=2000.0, use_transcripts=True)
        is False
    )


def test_refine_text_change_keeps_new_format_multiwindow_accepted(tmp_path: Path):
    from clio.config import TaskConfig
    from clio.tasks.analyze import reanalyze_if_needed

    cfg = _cfg(tmp_path)
    original = _add_original(cfg, "GL010695.mp4")
    compressed = cfg.compressed_dir / "001_GL010695.mp4"
    compressed.write_bytes(b"video")
    ai = cast(Any, cfg.ai)
    ai.tasks = {"refine_text": TaskConfig(provider="text", model="model-a")}
    ai.providers = {"text": SimpleNamespace(type="openai", base_url="", max_tokens=0)}
    fields = _multiwindow_cache_fields(cfg, compressed, legacy_window=False)
    (cfg.texts_dir / "001_Cached.json").write_text(
        json.dumps({"title": "Cached", "source_file": original.name, **fields}), encoding="utf-8"
    )
    cfg.analyze.skip_existing = True

    ai.tasks["refine_text"] = TaskConfig(provider="text", model="model-b")
    assert (
        reanalyze_if_needed(cfg, compressed, original, idx_str="001", duration_sec=2000.0, use_transcripts=True)
        is False
    )


def test_multiwindow_stored_window_mismatch_still_invalidates(tmp_path: Path):
    from clio.tasks.analyze import analysis_cache_status

    cfg = _cfg(tmp_path)
    original = _add_original(cfg, "GL010695.mp4")
    compressed = cfg.compressed_dir / "001_GL010695.mp4"
    compressed.write_bytes(b"video")
    fields = _multiwindow_cache_fields(cfg, compressed, legacy_window=False)
    (cfg.texts_dir / "001_Cached.json").write_text(
        json.dumps({"title": "Cached", "source_file": original.name, **fields}), encoding="utf-8"
    )
    cfg.analyze.skip_existing = True
    cfg.analyze.window_max_min = 12

    status = analysis_cache_status(
        cfg,
        compressed,
        original,
        "001",
        overwrite=False,
        context_override=None,
        task_prompts=None,
        duration_sec=2000.0,
        use_transcripts=True,
    )
    assert not status.accepted
    assert "window" in status.reasons


def test_legacy_window_json_migrates_without_reanalysis(monkeypatch, tmp_path: Path):
    cfg = _cfg(tmp_path)
    _add_original(cfg, "GL010695.mp4")
    compressed = cfg.compressed_dir / "001_GL010695.mp4"
    compressed.write_bytes(b"video")
    fields = _multiwindow_cache_fields(cfg, compressed, legacy_window=True)
    cache_path = cfg.texts_dir / "001_Legacy.json"
    cache_path.write_text(json.dumps({"title": "Legacy", "source_file": "GL010695.mp4", **fields}), encoding="utf-8")
    legacy_components = cast(dict[str, str], fields["_lineage_components"])
    assert legacy_components["window"] != _current_window_hash(cfg, compressed)

    _common_mocks(monkeypatch)
    monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a, **kw: 2000.0)
    analyze_called = False

    def _analyze(*a, **kw):
        nonlocal analyze_called
        analyze_called = True
        return {"title": "Fresh"}

    monkeypatch.setattr("clio.tasks.analyze.analyze_video", _analyze)
    cfg.analyze.skip_existing = True

    run_analyze_all(cfg)

    stamped = json.loads(cache_path.read_text(encoding="utf-8"))
    assert analyze_called is False
    assert stamped["title"] == "Legacy"
    assert stamped["_lineage_components"]["window"] == _current_window_hash(cfg, compressed)


def test_analysis_logs_timeline_coverage(monkeypatch, tmp_path: Path, capsys):
    cfg = _cfg(tmp_path)
    _add_original(cfg, "GL010695.mp4")
    (cfg.compressed_dir / "001_GL010695.mp4").write_bytes(b"video")

    _common_mocks(monkeypatch)
    monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *args: 100.0)
    monkeypatch.setattr("clio.tasks.analyze.extract_cover_frame", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "clio.tasks.analyze.analyze_video",
        lambda *args, **kwargs: {
            "title": "Coverage",
            "summary": "s",
            "location": "x",
            "timeline": [
                {"start": "00:10", "end": "00:30", "description": "a"},
                {"start": "00:20", "end": "00:40", "description": "b"},
                {"start": "01:20", "end": "01:30", "description": "c"},
            ],
        },
    )

    records = run_analyze_all(cfg)

    assert len(records) == 1
    assert "[analyze] 001_GL010695.mp4: rows=3 coverage=40.0% max_gap=40.0s" in capsys.readouterr().out


def test_build_day_labels_uses_capture_dates_and_filename_fallback(monkeypatch, tmp_path: Path):
    from clio.tasks.analyze import _build_day_labels

    cfg = _cfg(tmp_path)
    first = tmp_path / "20261108_120000.mp4"
    second = tmp_path / "20261109_090000.mp4"
    unknown = tmp_path / "GL010683.mp4"
    for path in (first, second, unknown):
        path.write_bytes(b"video")

    def fake_probe(cmd, **kwargs):
        path = Path(cmd[-1])
        date = "2026-11-08T12:00:00Z" if path == first else "2026-11-09T09:00:00Z"
        return type("ProbeResult", (), {"stdout": json.dumps({"format": {"tags": {"creation_time": date}}})})()

    monkeypatch.setattr("clio.tasks.analyze.resolve_binary", lambda *args: "ffprobe")
    monkeypatch.setattr("clio.tasks.analyze.run_probe", fake_probe)
    items = [(tmp_path / "001_first.mp4", first, "001"), (tmp_path / "002_second.mp4", second, "002")]

    labels = _build_day_labels(cfg, items)

    assert labels[str(first.resolve())] == "day1"
    assert labels[str(second.resolve())] == "day2"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-11-08T23:30:00Z", "2026-11-09"),
        ("2026-11-09T01:30:00+08:00", "2026-11-09"),
        ("2026-11-09T23:30:00-05:00", "2026-11-10"),
        ("2026-11-09T01:30:00", "2026-11-09"),
    ],
)
def test_creation_time_local_date_key(value: str, expected: str):
    from clio.tasks.analyze import _creation_time_local_date_key

    local_tz = timezone(timedelta(hours=8))
    assert _creation_time_local_date_key(value, local_tz) == expected


def test_build_day_labels_uses_local_creation_date(monkeypatch, tmp_path: Path):
    from clio.tasks.analyze import _build_day_labels

    cfg = _cfg(tmp_path)
    first = tmp_path / "nov-8.mp4"
    second = tmp_path / "nov-10.mp4"
    for path in (first, second):
        path.write_bytes(b"video")

    def fake_probe(cmd, **kwargs):
        value = "2026-11-08T01:30:00Z" if Path(cmd[-1]) == first else "2026-11-10T12:00:00Z"
        return type("ProbeResult", (), {"stdout": json.dumps({"format": {"tags": {"creation_time": value}}})})()

    monkeypatch.setattr("clio.tasks.analyze.resolve_binary", lambda *args: "ffprobe")
    monkeypatch.setattr("clio.tasks.analyze.run_probe", fake_probe)

    labels = _build_day_labels(cfg, [(tmp_path / "001_a.mp4", first, "001"), (tmp_path / "002_b.mp4", second, "002")])

    assert labels[str(first.resolve())] == "day1"
    assert labels[str(second.resolve())] == "day2"


def test_build_day_labels_uses_configured_timezone(monkeypatch, tmp_path: Path):
    """R-05: day boundaries follow analyze.timezone, not the host clock."""
    from clio.tasks.analyze import _build_day_labels

    cfg = _cfg(tmp_path)
    cfg.analyze.timezone = "+08:00"
    original = tmp_path / "clip.mp4"
    original.write_bytes(b"video")

    def fake_probe(cmd, **kwargs):
        return type(
            "ProbeResult",
            (),
            {"stdout": json.dumps({"format": {"tags": {"creation_time": "2026-11-08T23:30:00Z"}}})},
        )()

    monkeypatch.setattr("clio.tasks.analyze.resolve_binary", lambda *args: "ffprobe")
    monkeypatch.setattr("clio.tasks.analyze.run_probe", fake_probe)
    labels = _build_day_labels(cfg, [(tmp_path / "001_clip.mp4", original, "001")])
    assert labels[str(original.resolve())] == "day1"


def test_adding_earlier_day_refreshes_all_analysis_labels(monkeypatch, tmp_path: Path):
    """R-05: adding day1 after day2/day3 must relabel the existing analysis."""
    cfg = _cfg(tmp_path)
    dates: dict[str, str] = {}

    def fake_probe(cmd, **kwargs):
        source = Path(cmd[-1])
        created = dates.get(source.name, "2026-11-08T12:00:00Z")
        return type("ProbeResult", (), {"stdout": json.dumps({"format": {"tags": {"creation_time": created}}})})()

    _common_mocks(monkeypatch)
    monkeypatch.setattr("clio.tasks.analyze.run_probe", fake_probe)
    monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *args: 60.0)
    monkeypatch.setattr(
        "clio.tasks.analyze.analyze_video",
        lambda *args, **kwargs: {"title": "Story", "summary": "s", "location": "x"},
    )
    second = _add_original(cfg, "20261109_090000.mp4")
    third = _add_original(cfg, "20261110_090000.mp4")
    dates[second.name] = "2026-11-09T09:00:00Z"
    dates[third.name] = "2026-11-10T09:00:00Z"
    (cfg.compressed_dir / f"001_{second.stem}.mp4").write_bytes(b"video")
    (cfg.compressed_dir / f"002_{third.stem}.mp4").write_bytes(b"video")

    run_analyze_all(cfg)
    labels = {p.name: json.loads(p.read_text(encoding="utf-8"))["day_label"] for p in cfg.texts_dir.glob("*.json")}
    assert sorted(labels.values()) == ["day1", "day2"]

    first = _add_original(cfg, "20261108_090000.mp4")
    dates[first.name] = "2026-11-08T09:00:00Z"
    (cfg.compressed_dir / f"003_{first.stem}.mp4").write_bytes(b"video")

    run_analyze_all(cfg)
    labels = {p.name: json.loads(p.read_text(encoding="utf-8"))["day_label"] for p in cfg.texts_dir.glob("*.json")}
    assert sorted(labels.values()) == ["day1", "day2", "day3"]


def test_selected_analysis_keeps_project_day_mapping(monkeypatch, tmp_path: Path):
    cfg = _cfg(tmp_path)
    first = _add_original(cfg, "20261108_120000.mp4")
    _add_original(cfg, "20261109_090000.mp4")
    (cfg.compressed_dir / "001_20261108_120000.mp4").write_bytes(b"video")
    (cfg.compressed_dir / "002_20261109_090000.mp4").write_bytes(b"video")

    _common_mocks(monkeypatch)
    monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *args: 60.0)

    def fake_probe(cmd, **kwargs):
        source = Path(cmd[-1])
        date = "2026-11-08T12:00:00Z" if source == first else "2026-11-09T09:00:00Z"
        return type("ProbeResult", (), {"stdout": json.dumps({"format": {"tags": {"creation_time": date}}})})()

    monkeypatch.setattr("clio.tasks.analyze.run_probe", fake_probe)
    monkeypatch.setattr(
        "clio.tasks.analyze.analyze_video",
        lambda *args, **kwargs: {"title": "selected", "summary": "s", "location": "x"},
    )

    records = run_analyze_all(cfg, files=["002_20261109_090000"])

    assert len(records) == 1
    saved = next(cfg.texts_dir.glob("*.json"))
    assert json.loads(saved.read_text(encoding="utf-8"))["day_label"] == "day2"


def test_same_named_originals_only_analyze_selected_path(monkeypatch, tmp_path: Path):
    from clio.tasks._video_loader import save_selected_videos

    cfg = _cfg(tmp_path)
    a_dir = tmp_path / "a"
    b_dir = tmp_path / "b"
    a_dir.mkdir()
    b_dir.mkdir()
    a = a_dir / "clip.mp4"
    b = b_dir / "clip.mp4"
    a.write_bytes(b"a")
    b.write_bytes(b"b")
    assert cfg.project_dir is not None
    save_selected_videos(cfg.project_dir, [a, b])

    comp_a = cfg.compressed_dir / "001_clip.mp4"
    comp_b = cfg.compressed_dir / "002_clip.mp4"
    comp_a.write_bytes(b"ca")
    comp_b.write_bytes(b"cb")
    VideoMeta.build(a, comp_a, 60.0, 60.0).write(comp_a)
    VideoMeta.build(b, comp_b, 60.0, 60.0).write(comp_b)

    _common_mocks(monkeypatch)
    monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *args: 60.0)
    seen: list[str] = []

    def _fake_analyze(video_path, *args, **kwargs):
        seen.append(str(video_path))
        return {"title": "clip", "summary": "s", "location": "x"}

    monkeypatch.setattr("clio.tasks.analyze.analyze_video", _fake_analyze)

    records = run_analyze_all(cfg, files=[str(a)])

    assert len(records) == 1
    assert seen == [str(comp_a)]


def test_failure_counter_is_thread_safe():
    from clio.tasks.analyze import _FailureCounter

    counter = _FailureCounter()
    barrier = threading.Barrier(8)

    def increment() -> None:
        barrier.wait()
        for _ in range(1000):
            counter.increment()

    threads = [threading.Thread(target=increment) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert counter.value == 8000


class TestRunAnalyzeAll:
    def test_analyze_single_file(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"\x00" * 100)

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 60.0)
        monkeypatch.setattr(
            "clio.tasks.analyze.analyze_video",
            lambda *a, **kw: {
                "title": "Test Clip",
                "summary": "A test",
                "location": "Paris",
                "source_file": "GL010695.mp4",
            },
        )

        records = run_analyze_all(cfg)
        assert len(records) == 1
        assert records[0].index == 1

    def test_partial_failure_continues_and_writes_successful_results(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        for name in ("GL010695.mp4", "GL010696.mp4"):
            _add_original(cfg, name)
        (cfg.compressed_dir / "001_GL010695.mp4").write_bytes(b"video")
        (cfg.compressed_dir / "002_GL010696.mp4").write_bytes(b"video")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 60.0)

        def _analyze(path, *args, **kwargs):
            if Path(path).name.startswith("001_"):
                raise RuntimeError("provider failed")
            return {"title": "Success", "summary": "usable", "location": "Paris"}

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", _analyze)

        records = run_analyze_all(cfg)

        assert len(records) == 1
        assert records[0].index == 2
        assert records.failed == 1
        assert len(list(cfg.texts_dir.glob("*.json"))) == 1
        assert cfg.summary_csv.exists()

    def test_partial_failure_strict_raises_after_processing(self, monkeypatch, tmp_path: Path):
        from clio.i18n import t

        cfg = _cfg(tmp_path)
        for name in ("GL010695.mp4", "GL010696.mp4"):
            _add_original(cfg, name)
        (cfg.compressed_dir / "001_GL010695.mp4").write_bytes(b"video")
        (cfg.compressed_dir / "002_GL010696.mp4").write_bytes(b"video")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 60.0)

        def _analyze(path, *args, **kwargs):
            if Path(path).name.startswith("001_"):
                raise RuntimeError("provider failed")
            return {"title": "Success", "summary": "usable", "location": "Paris"}

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", _analyze)

        with pytest.raises(RuntimeError) as exc_info:
            run_analyze_all(cfg, strict=True)

        assert t("task.analyze.incomplete", {"completed": 1, "failed": 1}) in str(exc_info.value)
        assert "provider failed" in str(exc_info.value)
        assert len(list(cfg.texts_dir.glob("*.json"))) == 1

    def test_low_compress_fps_warns_once_per_batch(self, monkeypatch, tmp_path: Path, capsys):
        from clio.i18n import t
        from clio.progress import ProgressTracker

        cfg = _cfg(tmp_path)
        cast(Any, cfg.compress).fps = 1
        cast(Any, cfg.analyze).media_resolution = "medium"
        for name in ("GL010695.mp4", "GL010696.mp4"):
            _add_original(cfg, name)
        (cfg.compressed_dir / "001_GL010695.mp4").write_bytes(b"video")
        (cfg.compressed_dir / "002_GL010696.mp4").write_bytes(b"video")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 60.0)
        monkeypatch.setattr(
            "clio.tasks.analyze.analyze_video",
            lambda *a, **kw: {"title": "Test Clip", "summary": "A test", "location": "Paris"},
        )
        tracker = ProgressTracker(tmp_path / "tracker")

        records = run_analyze_all(cfg, tracker=tracker)

        warning = t("task.analyze.low_compress_fps", {"fps": 1})
        assert len(records) == 2
        assert capsys.readouterr().out.count(warning) == 1
        assert tracker._data["logs"].count(warning) == 1
        assert not (tmp_path / "tracker" / ".progress.json").exists()

    def test_high_resolution_low_width_warns_once_per_batch(self, monkeypatch, tmp_path: Path, capsys):
        from clio.i18n import t
        from clio.progress import ProgressTracker

        cfg = _cfg(tmp_path)
        cast(Any, cfg.analyze).media_resolution = "high"
        cast(Any, cfg.compress).max_width = 640
        for name in ("GL010695.mp4", "GL010696.mp4"):
            _add_original(cfg, name)
        (cfg.compressed_dir / "001_GL010695.mp4").write_bytes(b"video")
        (cfg.compressed_dir / "002_GL010696.mp4").write_bytes(b"video")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 60.0)
        monkeypatch.setattr(
            "clio.tasks.analyze.analyze_video",
            lambda *a, **kw: {"title": "Test Clip", "summary": "A test", "location": "Paris"},
        )
        tracker = ProgressTracker(tmp_path / "tracker")

        records = run_analyze_all(cfg, tracker=tracker)

        warning = t(
            "task.analyze.high_resolution_low_compress_width",
            {"width": 640, "recommended_min": 960, "recommended_max": 1280},
        )
        assert len(records) == 2
        assert capsys.readouterr().out.count(warning) == 1
        assert tracker._data["logs"].count(warning) == 1
        assert not (tmp_path / "tracker" / ".progress.json").exists()

    def test_low_compress_fps_is_silent_for_low_media_resolution(self, monkeypatch, tmp_path: Path, capsys):
        from clio.i18n import t

        cfg = _cfg(tmp_path)
        cast(Any, cfg.analyze).media_resolution = "low"
        cast(Any, cfg.compress).fps = 1
        _add_original(cfg, "GL010695.mp4")
        (cfg.compressed_dir / "001_GL010695.mp4").write_bytes(b"video")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 60.0)
        monkeypatch.setattr(
            "clio.tasks.analyze.analyze_video",
            lambda *a, **kw: {"title": "Test Clip", "summary": "A test", "location": "Paris"},
        )

        records = run_analyze_all(cfg)

        warning = t("task.analyze.low_compress_fps", {"fps": 1})
        assert len(records) == 1
        assert warning not in capsys.readouterr().out

    def test_skip_existing(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"\x00" * 100)
        existing_json = cfg.texts_dir / "001_Test_Clip.json"
        existing_json.write_text(
            json.dumps(
                {
                    "title": "Test Clip",
                    "summary": "A test",
                    "source_file": "GL010695.mp4",
                    **_cache_fields(cfg, comp),
                }
            ),
            encoding="utf-8",
        )

        _common_mocks(monkeypatch)
        analyze_called = False

        def _analyze(*a):
            nonlocal analyze_called
            analyze_called = True
            return {"title": "New"}

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", _analyze)

        cfg.analyze.skip_existing = True
        records = run_analyze_all(cfg)
        assert len(records) == 1
        assert analyze_called is False

    def test_cached_day_label_is_refreshed_every_run(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        _add_original(cfg, "GL010695.mp4")
        (cfg.compressed_dir / "001_GL010695.mp4").write_bytes(b"video")
        existing_json = cfg.texts_dir / "001_Test_Clip.json"
        existing_data = {
            "title": "Test Clip",
            "source_file": "GL010695.mp4",
            "day_label": "custom-day",
            **_cache_fields(cfg, cfg.compressed_dir / "001_GL010695.mp4"),
        }
        existing_json.write_text(json.dumps(existing_data), encoding="utf-8")

        _common_mocks(monkeypatch)
        cfg.analyze.skip_existing = True

        run_analyze_all(cfg)
        stamped = json.loads(existing_json.read_text(encoding="utf-8"))
        assert stamped["day_label"] == "day1"
        assert stamped["_lineage"] == existing_data["_lineage"]
        assert stamped["_lineage_components"] == existing_data["_lineage_components"]

        stamped.pop("day_label")
        existing_json.write_text(json.dumps(stamped), encoding="utf-8")
        run_analyze_all(cfg)

        assert json.loads(existing_json.read_text(encoding="utf-8"))["day_label"] == "day1"

    def test_skip_invalidated_when_lineage_changes(self, monkeypatch, tmp_path: Path):
        """Changing the prompt/model grants a new _lineage and re-analyzes."""
        cfg = _cfg(tmp_path)
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"\x00" * 100)

        from clio.tasks.analyze import _analysis_lineage_fingerprint

        stale_lineage = {"title": "Old", "source_file": "GL010695.mp4", "_lineage": "stale-old-lineage"}
        existing_json = cfg.texts_dir / "001_Old.json"
        existing_json.write_text(json.dumps(stale_lineage), encoding="utf-8")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a, **kw: 60.0)

        def _analyze(*a, **kw):
            return {
                "title": "Fresh",
                "summary": "re-analyzed",
                "location": "Tokyo",
                "source_file": "GL010695.mp4",
            }

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", _analyze)

        cfg.analyze.skip_existing = True
        records = run_analyze_all(cfg)
        assert len(records) == 1
        analysis = records[0].analysis
        assert analysis is not None
        assert analysis["title"] == "Fresh"

        # Old stale files are removed after the fresh one is committed.
        assert not existing_json.exists()

        saved = sorted(cfg.texts_dir.glob("*.json"))
        assert len(saved) == 1
        assert saved[0].name != existing_json.name
        assert json.loads(saved[0].read_text(encoding="utf-8"))["_lineage"] == _analysis_lineage_fingerprint(
            cfg, compressed=comp
        )

        # Second run now skips (lineage matches).
        analyze_calls: list = []

        def _analyze2(*a, **kw):
            analyze_calls.append(a)
            return {"title": "Fresh2", "source_file": "GL010695.mp4"}

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", _analyze2)
        records2 = run_analyze_all(cfg)
        assert len(records2) == 1
        assert analyze_calls == []

    def test_user_edited_stale_analysis_requires_confirmation(self, monkeypatch, tmp_path: Path):
        from clio.artifact_guard import ArtifactOverwriteConfirmationRequired

        cfg = _cfg(tmp_path)
        _add_original(cfg, "GL010695.mp4")
        (cfg.compressed_dir / "001_GL010695.mp4").write_bytes(b"video")
        existing_json = cfg.texts_dir / "001_Old.json"
        original_bytes = json.dumps(
            {"title": "Old", "source_file": "GL010695.mp4", "_lineage": "stale", "_user_edited": True}
        ).encode()
        existing_json.write_bytes(original_bytes)
        existing_text = existing_json.with_suffix(".txt")
        existing_text.write_text("user edit", encoding="utf-8")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a, **kw: 60.0)
        analyze_called = False

        def _analyze(*a, **kw):
            nonlocal analyze_called
            analyze_called = True
            return {"title": "Fresh", "source_file": "GL010695.mp4"}

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", _analyze)
        cfg.analyze.skip_existing = True

        with pytest.raises(ArtifactOverwriteConfirmationRequired):
            run_analyze_all(cfg)

        assert analyze_called is False
        assert existing_json.read_bytes() == original_bytes
        assert existing_text.read_text(encoding="utf-8") == "user edit"
        assert not list(cfg.texts_dir.glob("*.bak.*"))

    def test_confirmed_stale_analysis_is_backed_up_before_replacement(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        _add_original(cfg, "GL010695.mp4")
        (cfg.compressed_dir / "001_GL010695.mp4").write_bytes(b"video")
        existing_json = cfg.texts_dir / "001_Old.json"
        existing_json.write_text(
            json.dumps({"title": "Old", "source_file": "GL010695.mp4", "_lineage": "stale", "_user_edited": True}),
            encoding="utf-8",
        )
        existing_json.with_suffix(".txt").write_text("user edit", encoding="utf-8")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a, **kw: 60.0)
        monkeypatch.setattr("clio.tasks.analyze.extract_cover_frame", lambda *a, **kw: None)
        monkeypatch.setattr(
            "clio.tasks.analyze.analyze_video",
            lambda *a, **kw: {"title": "Fresh", "source_file": "GL010695.mp4"},
        )
        cfg.analyze.skip_existing = True

        records = run_analyze_all(cfg, confirm_artifact_overwrite=True)

        assert len(records) == 1
        assert not existing_json.exists()
        assert not existing_json.with_suffix(".txt").exists()
        json_backups = list(cfg.texts_dir.glob("001_Old.json.bak.*"))
        text_backups = list(cfg.texts_dir.glob("001_Old.txt.bak.*"))
        assert len(json_backups) == 1
        assert len(text_backups) == 1
        assert json.loads(json_backups[0].read_text(encoding="utf-8"))["_user_edited"] is True
        assert text_backups[0].read_text(encoding="utf-8") == "user edit"

    def test_duration_gate_skips_long_legacy_segment(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        _add_original(cfg, "GL010695.mp4")
        # Legacy segment name so is_legacy_split_path is true
        comp = cfg.compressed_dir / "001_GL010695_seg01.mp4"
        comp.write_bytes(b"\x00" * 100)

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 3600.0)
        analyze_called = False

        def _analyze(*a, **kw):
            nonlocal analyze_called
            analyze_called = True
            return {"title": "Should not be called"}

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", _analyze)

        cfg.analyze.max_analyze_duration_min = 30
        records = run_analyze_all(cfg)
        assert len(records) == 0
        assert analyze_called is False

    def test_duration_gate_blocks_windowed_whole_file(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        cfg.analyze.max_analyze_duration_min = 30
        cfg.analyze.window_max_min = 15
        cfg.analyze.window_overlap_sec = 20
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"\x00" * 100)

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 2400.0)
        monkeypatch.setattr("clio.tasks.analyze.is_legacy_split_path", lambda p: False)

        analyze_called = False

        def fake_analyze(*args, **kwargs):
            nonlocal analyze_called
            analyze_called = True
            return {"title": "W", "summary": "s", "timeline": [], "location": "X"}

        monkeypatch.setattr(
            "clio.tasks.analyze.analyze_video",
            fake_analyze,
        )

        records = run_analyze_all(cfg)
        assert records == []
        assert analyze_called is False

    def test_duration_gate_allows_short_video(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"\x00" * 100)

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 60.0)
        monkeypatch.setattr(
            "clio.tasks.analyze.analyze_video",
            lambda *a, **kw: {"title": "Short Clip", "summary": "A short test", "location": "Paris"},
        )

        cfg.analyze.max_analyze_duration_min = 30
        records = run_analyze_all(cfg)
        assert len(records) == 1
        assert records[0].index == 1

    def test_no_matching_original(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        comp = cfg.compressed_dir / "001_NOMATCH.mp4"
        comp.write_bytes(b"\x00" * 100)

        _common_mocks(monkeypatch)
        analyze_called = False

        def _analyze(*a):
            nonlocal analyze_called
            analyze_called = True
            return {"title": "x"}

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", _analyze)

        records = run_analyze_all(cfg)
        assert len(records) == 0
        assert analyze_called is False

    def test_empty_compressed_dir(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        _common_mocks(monkeypatch)
        records = run_analyze_all(cfg)
        assert len(records) == 0

    def test_files_filter(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        pairs = [("GL010683", "001_GL010683"), ("GL010684", "002_GL010684"), ("GL010685", "003_GL010685")]
        for orig_stem, comp_stem in pairs:
            _add_original(cfg, f"{orig_stem}.mp4")
            (cfg.compressed_dir / f"{comp_stem}.mp4").write_bytes(b"\x00" * 100)
        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 60.0)
        monkeypatch.setattr(
            "clio.tasks.analyze.analyze_video",
            lambda *a, **kw: {"title": "x", "summary": "x", "location": "x"},
        )

        records = run_analyze_all(cfg, files=["002_GL010684"])
        assert len(records) == 1
        compressed_path = records[0].compressed_path
        assert compressed_path is not None
        assert compressed_path.name == "002_GL010684.mp4"

    def test_files_filter_merges_summary_csv_not_truncate(self, monkeypatch, tmp_path: Path):
        """Selection re-analyze must not drop other rows from summary.csv (I3 family)."""
        import csv

        cfg = _cfg(tmp_path)
        pairs = [("GL010683", "001_GL010683"), ("GL010684", "002_GL010684")]
        for orig_stem, comp_stem in pairs:
            _add_original(cfg, f"{orig_stem}.mp4")
            (cfg.compressed_dir / f"{comp_stem}.mp4").write_bytes(b"\x00" * 100)
        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 60.0)
        monkeypatch.setattr(
            "clio.tasks.analyze.analyze_video",
            lambda *a, **kw: {"title": "x", "summary": "x", "location": "x"},
        )

        # Full analyze → 2 CSV rows
        run_analyze_all(cfg)
        with cfg.summary_csv.open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 2
        stems_before = {r["stem"] for r in rows}

        # Re-analyze one file only
        run_analyze_all(cfg, files=["002_GL010684"])
        with cfg.summary_csv.open(encoding="utf-8-sig") as f:
            rows2 = list(csv.DictReader(f))
        stems_after = {r["stem"] for r in rows2}
        assert len(rows2) == 2, f"expected merge keep 2 rows, got {len(rows2)}: {stems_after}"
        assert stems_before == stems_after

    def test_slow_video_does_not_block_worker_refill(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        cfg.analyze.max_workers = 2
        for name in ("GL010695.mp4", "GL010696.mp4", "GL010697.mp4"):
            _add_original(cfg, name)
        for index, name in enumerate(("GL010695", "GL010696", "GL010697"), start=1):
            (cfg.compressed_dir / f"{index:03d}_{name}.mp4").write_bytes(b"video")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze._build_day_labels", lambda *args: {})
        second_finished = threading.Event()
        third_started = threading.Event()
        started: list[str] = []
        started_lock = threading.Lock()

        def fake_process(compressed, *args, **kwargs):
            name = compressed.name
            with started_lock:
                started.append(name)
            if name == "001_GL010695.mp4":
                assert third_started.wait(2), "third video never started"
            elif name == "002_GL010696.mp4":
                second_finished.set()
            elif name == "003_GL010697.mp4":
                assert second_finished.is_set()
                third_started.set()
            return None

        monkeypatch.setattr("clio.tasks.analyze._process_video_item", fake_process)

        run_analyze_all(cfg)

        assert set(started) == {
            "001_GL010695.mp4",
            "002_GL010696.mp4",
            "003_GL010697.mp4",
        }

    def test_single_file_with_vindex_includes_all_segments(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        src = _add_original(cfg, "GL010695.mp4")
        comp1 = cfg.compressed_dir / "001_GL010695_seg01.mp4"
        comp1.write_bytes(b"\x00" * 100)
        comp2 = cfg.compressed_dir / "002_GL010695_seg02.mp4"
        comp2.write_bytes(b"\x00" * 100)

        from clio.vmeta import SegmentEntry, VideoIndex

        segs = [
            SegmentEntry(
                index="001",
                filename="001_GL010695_seg01.mp4",
                offset_sec=0.0,
                duration_sec=30.0,
                segment_number=1,
                total_segments=2,
            ),
            SegmentEntry(
                index="002",
                filename="002_GL010695_seg02.mp4",
                offset_sec=30.0,
                duration_sec=30.0,
                segment_number=2,
                total_segments=2,
            ),
        ]
        vindex = VideoIndex.build(source=src, source_duration=60.0, segments=segs)
        vindex.write(cfg.compressed_dir)

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 30.0)
        monkeypatch.setattr(
            "clio.tasks.analyze.analyze_video",
            lambda *a, **kw: {"title": "Seg", "summary": "x", "location": "x", "source_file": "GL010695.mp4"},
        )

        records = run_analyze_all(cfg, single_file=src)
        assert len(records) == 2
        first_path = records[0].compressed_path
        second_path = records[1].compressed_path
        assert first_path is not None
        assert second_path is not None
        assert first_path.name == "001_GL010695_seg01.mp4"
        assert second_path.name == "002_GL010695_seg02.mp4"

    def test_overwrite_flag(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"\x00" * 100)
        existing = cfg.texts_dir / "001_Test.json"
        existing.write_text(
            json.dumps({"title": "x", "summary": "x", "location": "x", "source_file": "GL010695.mp4"}),
            encoding="utf-8",
        )
        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 60.0)
        analyze_called = False

        def _analyze(*a, **kw):
            nonlocal analyze_called
            analyze_called = True
            return {"title": "overwritten"}

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", _analyze)

        cfg.analyze.skip_existing = True
        records = run_analyze_all(cfg, overwrite=True)
        assert len(records) == 1
        assert analyze_called is True
        assert not existing.exists()

    def test_overwrite_removes_all_old_titles_after_success(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"\x00" * 100)
        old_files = [cfg.texts_dir / "001_Old.json", cfg.texts_dir / "001_Older.json"]
        for path in old_files:
            path.write_text(
                json.dumps({"title": path.stem, "source_file": "GL010695.mp4"}),
                encoding="utf-8",
            )
            path.with_suffix(".txt").write_text("old", encoding="utf-8")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 60.0)
        monkeypatch.setattr(
            "clio.tasks.analyze.analyze_video",
            lambda *a, **kw: {"title": "Fresh", "summary": "new", "location": "X"},
        )

        records = run_analyze_all(cfg, overwrite=True)

        assert len(records) == 1
        assert sorted(path.name for path in cfg.texts_dir.glob("*.json")) == ["001_Fresh.json"]
        assert not any(path.with_suffix(".txt").exists() for path in old_files)

    def test_overwrite_failure_keeps_old_results(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"\x00" * 100)
        existing = cfg.texts_dir / "001_Old.json"
        existing.write_text(json.dumps({"title": "Old", "source_file": "GL010695.mp4"}), encoding="utf-8")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 60.0)
        monkeypatch.setattr(
            "clio.tasks.analyze.analyze_video", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("failed"))
        )

        records = run_analyze_all(cfg, overwrite=True)

        assert len(records) == 0
        assert records.failed == 1
        assert existing.exists()

        with pytest.raises(RuntimeError):
            run_analyze_all(cfg, overwrite=True, strict=True)

        assert existing.exists()

    def test_title_change_keeps_user_edited_voiceover(self, monkeypatch, tmp_path: Path):
        """R-08: a renamed analysis must carry its user-edited voiceover along."""
        from clio.tasks.plan import _read_voiceover as read_plan_voiceover

        cfg = _cfg(tmp_path)
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"\x00" * 100)
        # _cfg() builds a mutable SimpleNamespace stand-in, not the real
        # read-only AppConfig.scripts_dir property.
        cast(Any, cfg).scripts_dir = tmp_path / "output" / "scripts"
        cfg.scripts_dir.mkdir(parents=True, exist_ok=True)
        cfg.texts_dir.joinpath("001_Old.json").write_text(
            json.dumps({"title": "Old", "source_file": "GL010695.mp4", **_cache_fields(cfg, comp)}),
            encoding="utf-8",
        )
        voiceover = {
            "voiceover": "user keeps this line",
            "_user_edited": True,
        }
        (cfg.scripts_dir / "001_Old_voiceover.json").write_text(json.dumps(voiceover), encoding="utf-8")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 60.0)
        monkeypatch.setattr(
            "clio.tasks.analyze.analyze_video",
            lambda *a, **kw: {"title": "New", "summary": "new", "location": "X"},
        )

        run_analyze_all(cfg, overwrite=True)

        new_json = cfg.texts_dir / "001_New.json"
        assert new_json.is_file()
        assert json.loads((cfg.scripts_dir / "001_New_voiceover.json").read_text(encoding="utf-8"))["voiceover"] == (
            "user keeps this line"
        )
        assert read_plan_voiceover(cfg, new_json) == "user keeps this line"
        assert list(cfg.scripts_dir.glob("001_Old_voiceover.json.bak.*"))

    def test_multi_window_merges_and_writes_one_json(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        cfg.analyze.max_analyze_duration_min = 0
        cfg.analyze.window_max_min = 15
        cfg.analyze.window_overlap_sec = 20
        cast(Any, cfg.ai).tasks = {"refine_text": SimpleNamespace(provider="text", model="model")}
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"\x00" * 100)

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 2400.0)
        monkeypatch.setattr("clio.tasks.analyze.is_legacy_split_path", lambda p: False)

        call_args: list[tuple[str, dict]] = []
        summary_calls: list[dict] = []

        def _summarize(analysis, *args, **kwargs):
            summary_calls.append(analysis)
            result = dict(analysis)
            result.update(
                title="Whole trip",
                summary="Full journey",
                location="X and Y",
                mood="varied",
                suggested_use="journey",
            )
            return result

        monkeypatch.setattr("clio.tasks.analyze.summarize_window_analysis", _summarize)

        def _analyze(path, *a, **kw):
            call_args.append((str(path), kw))
            return {
                "title": f"W{len(call_args)}",
                "summary": f"sum{len(call_args)}",
                "timeline": [{"start": 5, "end": 10, "text": f"e{len(call_args)}"}],
                "location": "X",
            }

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", _analyze)

        records = run_analyze_all(cfg)
        assert len(records) == 1
        assert len(call_args) >= 3
        assert {path for path, _kwargs in call_args} == {str(comp)}
        actual_windows = [(kwargs["video_start_sec"], kwargs["video_end_sec"]) for _path, kwargs in call_args[:3]]
        expected_windows = [
            (0.0, 813.3333333333334),
            (793.3333333333334, 1606.6666666666667),
            (1586.6666666666667, 2400.0),
        ]
        # pytest.approx() rejects nested data structures on some versions, so
        # compare each scalar of every window separately (CI independence).
        assert len(actual_windows) == len(expected_windows)
        for (actual_start, actual_end), (expected_start, expected_end) in zip(
            actual_windows, expected_windows, strict=True
        ):
            assert actual_start == pytest.approx(expected_start)
            assert actual_end == pytest.approx(expected_end)
        assert all(kwargs["video_fps"] == 3 for _path, kwargs in call_args)
        assert all(kwargs["media_resolution"] == "medium" for _path, kwargs in call_args)
        assert len(summary_calls) == 1
        assert records[0].analysis is not None
        assert records[0].analysis["title"] == "Whole trip"
        assert records[0].analysis["summary"] == "Full journey"
        assert records[0].analysis["location"] == "X and Y"
        assert records[0].analysis["timeline"] == summary_calls[0]["timeline"]
        assert records[0].analysis["highlights"] == summary_calls[0]["highlights"]
        assert len(records[0].analysis.get("analyze_windows", [])) >= 3
        texts = list(cfg.texts_dir.glob("*.json"))
        assert len(texts) == 1
        data = json.loads(texts[0].read_text(encoding="utf-8"))
        assert data["timeline"][0]["start"] == 5
        assert any(t["start"] >= 880 for t in data["timeline"])

    def test_single_window_does_not_summarize(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        cfg.analyze.max_analyze_duration_min = 0
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"video")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *args: 60.0)
        calls: list[dict] = []

        def fake_analyze(path, *args, **kwargs):
            calls.append(kwargs)
            return {"title": "Short", "summary": "One window", "timeline": []}

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", fake_analyze)
        monkeypatch.setattr("clio.tasks.analyze.summarize_window_analysis", lambda *a, **kw: pytest.fail("unexpected"))

        records = run_analyze_all(cfg)

        assert len(records) == 1
        assert len(calls) == 1
        assert calls[0]["video_start_sec"] == 0.0
        assert calls[0]["video_end_sec"] == 60.0
        assert calls[0]["video_fps"] == 3
        assert calls[0]["media_resolution"] == "medium"

    def test_sparse_single_window_retries_once_and_saves_merged_timeline(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        cfg.analyze.max_analyze_duration_min = 0
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"video")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.select_sparse_retry_gap", select_sparse_retry_gap)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *args: 60.0)
        calls: list[tuple[float | None, float | None]] = []

        def fake_analyze(path, *args, **kwargs):
            calls.append((kwargs["video_start_sec"], kwargs["video_end_sec"]))
            if len(calls) == 1:
                return {
                    "title": "Sparse",
                    "summary": "base",
                    "location": "X",
                    "timeline": [{"start": 0, "end": 10, "text": "base"}],
                }
            return {
                "title": "Completion",
                "summary": "retry",
                "location": "X",
                "timeline": [{"start": 5, "end": 15, "text": "retry"}],
                "key_moments": [{"start": 5, "end": 8, "text": "moment"}],
            }

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", fake_analyze)

        records = run_analyze_all(cfg)

        assert len(records) == 1
        assert calls == [(0.0, 60.0), (10.0, 60.0)]
        analysis = records[0].analysis
        assert analysis is not None
        assert analysis["summary"] == "base\nretry"
        assert [(item["start"], item["text"]) for item in analysis["timeline"]] == [
            (0, "base"),
            (15, "retry"),
        ]
        assert analysis["key_moments"][0]["start"] == 15
        assert analysis["key_moments"][0]["text"] == "moment"

    def test_dense_single_window_does_not_retry(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        cfg.analyze.max_analyze_duration_min = 0
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"video")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.select_sparse_retry_gap", select_sparse_retry_gap)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *args: 60.0)
        calls: list[tuple[float | None, float | None]] = []

        def fake_analyze(path, *args, **kwargs):
            calls.append((kwargs["video_start_sec"], kwargs["video_end_sec"]))
            return {
                "title": "Dense",
                "summary": "covered",
                "location": "X",
                "timeline": [{"start": 0, "end": 60, "text": "full"}],
            }

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", fake_analyze)

        records = run_analyze_all(cfg)

        assert len(records) == 1
        assert calls == [(0.0, 60.0)]

    def test_multi_window_sparse_window_retries_once(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        cfg.analyze.max_analyze_duration_min = 0
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"video")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.select_sparse_retry_gap", select_sparse_retry_gap)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *args: 2400.0)
        monkeypatch.setattr("clio.tasks.analyze.summarize_window_analysis", lambda analysis, *a, **kw: analysis)
        calls: list[tuple[float | None, float | None]] = []
        first_window_requested = False
        first_end = (2400.0 + 2 * 20) / 3

        def fake_analyze(path, *args, **kwargs):
            nonlocal first_window_requested
            span = (kwargs["video_start_sec"], kwargs["video_end_sec"])
            calls.append(span)
            if span[0] == 0.0 and not first_window_requested:
                first_window_requested = True
                return {
                    "title": "Sparse",
                    "summary": "base",
                    "location": "X",
                    "timeline": [{"start": 0, "end": 10, "text": "base"}],
                }
            if span == (10.0, first_end):
                return {
                    "title": "Completion",
                    "summary": "retry",
                    "location": "X",
                    "timeline": [{"start": 5, "end": 15, "text": "retry"}],
                }
            assert span is not None
            return {
                "title": "Dense",
                "summary": "covered",
                "location": "X",
                "timeline": [{"start": 0, "end": span[1] - span[0], "text": "full"}],
            }

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", fake_analyze)

        records = run_analyze_all(cfg)

        assert len(records) == 1
        assert len(calls) == 4
        assert calls.count((10.0, first_end)) == 1
        analysis = records[0].analysis
        assert analysis is not None
        assert any(item.get("text") == "retry" for item in analysis["timeline"])

    def test_sparse_retry_failure_preserves_original_analysis(self, monkeypatch, tmp_path: Path, capsys):
        cfg = _cfg(tmp_path)
        cfg.analyze.max_analyze_duration_min = 0
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"video")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.select_sparse_retry_gap", select_sparse_retry_gap)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *args: 60.0)
        calls = 0

        def fake_analyze(path, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {
                    "title": "Sparse",
                    "summary": "base",
                    "location": "X",
                    "timeline": [{"start": 0, "end": 10, "text": "base"}],
                }
            raise ValueError("completion failed")

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", fake_analyze)

        records = run_analyze_all(cfg)

        assert len(records) == 1
        assert calls == 2
        analysis = records[0].analysis
        assert analysis is not None
        assert analysis["timeline"] == [{"start": 0, "end": 10, "text": "base"}]
        assert "completion failed" in capsys.readouterr().out

    def test_sparse_retry_cancellation_propagates(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        cfg.analyze.max_analyze_duration_min = 0
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"video")
        cancel_event = threading.Event()

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.select_sparse_retry_gap", select_sparse_retry_gap)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *args: 60.0)
        calls = 0

        def fake_analyze(path, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {
                    "title": "Sparse",
                    "summary": "base",
                    "location": "X",
                    "timeline": [{"start": 0, "end": 10, "text": "base"}],
                }
            cancel_event.set()
            raise RuntimeError("stopped")

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", fake_analyze)

        records = run_analyze_all(cfg, cancel_event=cancel_event)

        assert records == []
        assert calls == 2
        assert list(cfg.texts_dir.glob("*.json")) == []

    def test_single_window_passes_detected_scene_boundaries(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        cfg.analyze.max_analyze_duration_min = 0
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"video")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *args: 60.0)
        detected: list[tuple[str, float, str]] = []

        def fake_detect(path, duration, ffmpeg, **kwargs):
            detected.append((str(path), duration, str(ffmpeg)))
            return [0.0, 20.0, 60.0]

        monkeypatch.setattr("clio.tasks.analyze.detect_scene_boundaries", fake_detect)
        calls: list[dict] = []

        def fake_analyze(path, *args, **kwargs):
            calls.append(kwargs)
            return {"title": "Short", "summary": "One window", "timeline": []}

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", fake_analyze)

        records = run_analyze_all(cfg)

        assert len(records) == 1
        assert detected == [(str(comp), 60.0, "ffmpeg")]
        assert calls[0]["scene_boundaries"] == [0.0, 20.0, 60.0]

    def test_multi_window_slices_scene_boundaries_to_each_window(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        cfg.analyze.max_analyze_duration_min = 0
        cfg.analyze.window_max_min = 15
        cfg.analyze.window_overlap_sec = 20
        cast(Any, cfg.ai).tasks = {"refine_text": SimpleNamespace(provider="text", model="model")}
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"video")

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *args: 2400.0)
        monkeypatch.setattr("clio.tasks.analyze.is_legacy_split_path", lambda path: False)
        monkeypatch.setattr(
            "clio.tasks.analyze.detect_scene_boundaries",
            lambda *args, **kwargs: [0.0, 100.0, 930.0, 1800.0, 2330.0, 2400.0],
        )
        monkeypatch.setattr("clio.tasks.analyze.summarize_window_analysis", lambda analysis, *a, **kw: analysis)
        calls: list[dict] = []

        def fake_analyze(path, *args, **kwargs):
            calls.append(kwargs)
            return {"title": f"W{len(calls)}", "summary": "s", "timeline": [], "location": "X"}

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", fake_analyze)

        run_analyze_all(cfg)

        assert calls[0]["scene_boundaries"] == pytest.approx([0.0, 100.0, 813.3333333333334])
        assert calls[1]["scene_boundaries"] == pytest.approx([0.0, 136.66666666666663, 813.3333333333333])
        assert calls[2]["scene_boundaries"] == pytest.approx(
            [0.0, 213.33333333333326, 743.3333333333333, 813.3333333333333]
        )

    def test_window_failure_writes_nothing(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        cfg.analyze.max_analyze_duration_min = 0
        cfg.analyze.window_max_min = 15
        cfg.analyze.window_overlap_sec = 20
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"\x00" * 100)

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 2400.0)
        monkeypatch.setattr("clio.tasks.analyze.is_legacy_split_path", lambda p: False)

        n = 0

        def _analyze(path, *a, **kw):
            nonlocal n
            n += 1
            if n >= 2:
                raise RuntimeError("boom")
            return {"title": "ok", "summary": "s", "timeline": [], "location": "X"}

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", _analyze)

        import pytest

        records = run_analyze_all(cfg)

        assert records == []
        assert records.failed == 1
        assert list(cfg.texts_dir.glob("*.json")) == []

        with pytest.raises(RuntimeError):
            run_analyze_all(cfg, strict=True)

        assert list(cfg.texts_dir.glob("*.json")) == []

    def test_window_summary_failure_keeps_merged_analysis(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        cfg.analyze.max_analyze_duration_min = 0
        cfg.analyze.window_max_min = 15
        cfg.analyze.window_overlap_sec = 20
        _add_original(cfg, "GL010695.mp4")
        comp = cfg.compressed_dir / "001_GL010695.mp4"
        comp.write_bytes(b"\x00" * 100)

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a: 2400.0)
        monkeypatch.setattr("clio.tasks.analyze.is_legacy_split_path", lambda p: False)

        monkeypatch.setattr(
            "clio.tasks.analyze.analyze_video",
            lambda *a, **kw: {"title": "partial", "summary": "partial", "timeline": []},
        )

        def fail_summary(*args, **kwargs):
            raise RuntimeError("summary failed")

        monkeypatch.setattr("clio.tasks.analyze.summarize_window_analysis", fail_summary)

        records = run_analyze_all(cfg)

        assert len(records) == 1
        assert records[0].analysis is not None
        assert records[0].analysis["_summary_failed"] is True
        saved = sorted(cfg.texts_dir.glob("*.json"))
        assert len(saved) == 1
        assert json.loads(saved[0].read_text(encoding="utf-8"))["_summary_failed"] is True

    def test_hybrid_directory_prefers_canonical_whole(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        cfg.analyze.max_analyze_duration_min = 0
        source = _add_original(cfg, "GL010695.mp4")
        segment = cfg.compressed_dir / "001_GL010695_seg01.mp4"
        whole = cfg.compressed_dir / "003_GL010695.mp4"
        segment.write_bytes(b"segment")
        whole.write_bytes(b"whole")
        VideoMeta.build(source, whole, 60.0, 60.0, split_info=None).write(whole)

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *args: 60.0)
        analyzed_paths = []

        def fake_analyze(path, *args, **kwargs):
            analyzed_paths.append(Path(path).name)
            return {"title": "Whole", "summary": "s", "timeline": [], "location": "X"}

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", fake_analyze)

        records = run_analyze_all(cfg)

        assert len(records) == 1
        assert analyzed_paths == [whole.name]

    def test_window_cancel_is_not_reported_as_ai_failure(self, monkeypatch, tmp_path: Path):
        cfg = _cfg(tmp_path)
        cfg.analyze.max_analyze_duration_min = 0
        source = _add_original(cfg, "GL010695.mp4")
        compressed = cfg.compressed_dir / "001_GL010695.mp4"
        compressed.write_bytes(b"video")
        VideoMeta.build(source, compressed, 2400.0, 2400.0, split_info=None).write(compressed)
        cancel_event = threading.Event()

        _common_mocks(monkeypatch)
        monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *args: 2400.0)

        calls = 0

        def fake_analyze(*args, **kwargs):
            nonlocal calls
            calls += 1
            cancel_event.set()
            return {"title": "W", "summary": "s", "timeline": [], "location": "X"}

        monkeypatch.setattr("clio.tasks.analyze.analyze_video", fake_analyze)

        records = run_analyze_all(cfg, cancel_event=cancel_event)

        assert records == []
        assert records.failed == 0
        assert calls == 1


def _add_source_at(cfg: AppConfig, path: Path) -> Path:
    """Register a source video at an arbitrary path in the project selection."""
    from clio.tasks._video_loader import load_selected_videos, save_selected_videos

    project_dir = cfg.project_dir
    assert project_dir is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00" * 1000)
    selected = load_selected_videos(project_dir)
    if path.resolve() not in {item.resolve() for item in selected}:
        selected.append(path)
    save_selected_videos(project_dir, selected)
    return path


def _compressed_with_meta(source: Path, cfg: AppConfig, name: str) -> Path:
    compressed = cfg.compressed_dir / name
    compressed.write_bytes(b"\x00" * 1000)
    VideoMeta.build(source, compressed, 60.0, 60.0).write(compressed)
    return compressed


def _mock_single_analyze(monkeypatch, seen: list[str]) -> None:
    _common_mocks(monkeypatch)
    monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a, **kw: 60.0)

    def _fake(path, *args, **kwargs):
        seen.append(Path(path).name)
        return {"title": "x", "summary": "s", "location": "L"}

    monkeypatch.setattr("clio.tasks.analyze.analyze_video", _fake)


def test_single_file_rerun_matches_exact_source_not_prefix(monkeypatch, tmp_path: Path):
    """R-01: IMG_1 must never inherit IMG_12's compressed artifact."""
    from clio.tasks.analyze import _collect_single_file_items

    cfg = _cfg(tmp_path)
    project_dir = cfg.project_dir
    assert project_dir is not None
    src1 = _add_source_at(cfg, project_dir / "IMG_0001.mp4")
    src12 = _add_source_at(cfg, project_dir / "IMG_0012.mp4")
    comp1 = _compressed_with_meta(src1, cfg, "001_IMG_0001.mp4")
    comp12 = _compressed_with_meta(src12, cfg, "002_IMG_0012.mp4")

    assert [(p.name, s.name, idx) for p, s, idx in _collect_single_file_items(src1, cfg)] == [
        (comp1.name, src1.name, "001")
    ]
    assert [(p.name, s.name, idx) for p, s, idx in _collect_single_file_items(src12, cfg)] == [
        (comp12.name, src12.name, "002")
    ]

    seen: list[str] = []
    _mock_single_analyze(monkeypatch, seen)
    records = run_analyze_all(cfg, single_file=src1)
    assert seen == [comp1.name]
    assert len(records) == 1
    assert records[0].source_path.resolve() == src1.resolve()
    assert records[0].analysis is not None
    assert records[0].analysis["source_file"] == src1.name

    seen.clear()
    records12 = run_analyze_all(cfg, single_file=src12)
    assert seen == [comp12.name]
    assert len(records12) == 1
    assert records12[0].source_path.resolve() == src12.resolve()
    assert records12[0].analysis is not None
    assert records12[0].analysis["source_file"] == src12.name


def test_single_file_rerun_same_name_in_two_dirs(monkeypatch, tmp_path: Path):
    """R-01: same basename in different dirs must use sidecar source paths."""
    from clio.tasks.analyze import _collect_single_file_items
    from clio.vmeta import SegmentEntry, VideoIndex

    cfg = _cfg(tmp_path)
    src_a = _add_source_at(cfg, tmp_path / "camA" / "IMG_0001.MP4")
    src_b = _add_source_at(cfg, tmp_path / "camB" / "IMG_0001.MP4")
    comp_a = _compressed_with_meta(src_a, cfg, "001_IMG_0001.mp4")
    comp_b = _compressed_with_meta(src_b, cfg, "002_IMG_0001.mp4")

    # Both sources share a stem, so their .vindex file collides on disk. It
    # belongs to src_a and must not capture src_b's rerun.
    VideoIndex.build(
        src_a,
        60.0,
        [
            SegmentEntry(
                index="001",
                filename=comp_a.name,
                offset_sec=0.0,
                duration_sec=60.0,
                segment_number=1,
                total_segments=1,
            )
        ],
    ).write(cfg.compressed_dir)

    assert [(p.name, s.name, idx) for p, s, idx in _collect_single_file_items(src_a, cfg)] == [
        (comp_a.name, src_a.name, "001")
    ]
    assert [(p.name, s.name, idx) for p, s, idx in _collect_single_file_items(src_b, cfg)] == [
        (comp_b.name, src_b.name, "002")
    ]

    seen: list[str] = []
    _mock_single_analyze(monkeypatch, seen)
    records = run_analyze_all(cfg, single_file=src_b)
    assert seen == [comp_b.name]
    assert len(records) == 1
    assert records[0].source_path.resolve() == src_b.resolve()
    assert records[0].analysis is not None
    assert records[0].analysis["source_file"] == src_b.name


def test_single_file_unresolved_identity_raises_numbered_error(tmp_path: Path):
    """R-01: missing or ambiguous artifacts must fail loudly, not guess."""
    from clio.tasks.analyze import _collect_single_file_items

    cfg = _cfg(tmp_path)
    project_dir = cfg.project_dir
    assert project_dir is not None
    missing = _add_source_at(cfg, project_dir / "IMG_0002.mp4")
    with pytest.raises(RuntimeError, match=r"E-R01"):
        _collect_single_file_items(missing, cfg)

    src_a = _add_source_at(cfg, tmp_path / "dupA" / "IMG_0003.mp4")
    src_b = _add_source_at(cfg, tmp_path / "dupB" / "IMG_0003.mp4")
    for name in ("001_IMG_0003.mp4", "002_IMG_0003.mp4"):
        (cfg.compressed_dir / name).write_bytes(b"\x00" * 1000)
    with pytest.raises(RuntimeError, match=r"E-R01"):
        _collect_single_file_items(src_a, cfg)
    with pytest.raises(RuntimeError, match=r"E-R01"):
        _collect_single_file_items(src_b, cfg)


def test_analysis_user_save_during_ai_is_backed_up_and_preserved(monkeypatch, tmp_path: Path):
    """R-02: the analyze finalize writeback must not clobber a mid-AI save."""
    from clio.artifact_guard import mark_user_edited

    cfg = _cfg(tmp_path)
    source = _add_original(cfg, "GL010695.mp4")
    compressed = cfg.compressed_dir / "001_GL010695.mp4"
    compressed.write_bytes(b"video")
    VideoMeta.build(source, compressed, 60.0, 60.0).write(compressed)
    _common_mocks(monkeypatch)
    monkeypatch.setattr("clio.tasks.analyze.get_duration_sec", lambda *a, **kw: 60.0)

    target = cfg.texts_dir / "001_Fresh.json"

    def _user_saves_during_ai(*args, **kwargs):
        edited = {"title": "Fresh", "source_file": source.name, "voiceover": "user saved during AI"}
        mark_user_edited(edited, edited_at="2026-11-28T00:00:00Z")
        target.write_text(json.dumps(edited), encoding="utf-8")
        return {"title": "Fresh", "summary": "s", "location": "L"}

    monkeypatch.setattr("clio.tasks.analyze.analyze_video", _user_saves_during_ai)
    records = run_analyze_all(cfg)

    assert len(records) == 1
    preserved = json.loads(target.read_text(encoding="utf-8"))
    assert preserved["_user_edited"] is True
    assert preserved["voiceover"] == "user saved during AI"
    backups = sorted(cfg.texts_dir.glob("001_Fresh.json.bak.*"))
    assert len(backups) == 1
    assert json.loads(backups[0].read_text(encoding="utf-8"))["voiceover"] == "user saved during AI"
