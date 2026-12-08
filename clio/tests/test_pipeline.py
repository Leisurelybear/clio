"""Tests for clio/pipeline.py — run_pipeline_steps cancel propagation."""

from __future__ import annotations

from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, patch

import pytest

from clio.i18n import t
from clio.pipeline import run_full_pipeline, run_pipeline_steps
from clio.tasks.analyze import AnalyzeResult


def _mock_config(tmp_path: Path):
    """Create a minimal AppConfig-like object."""
    cfg = MagicMock()
    cfg.paths.output_dir = tmp_path
    cfg._project_dir = tmp_path
    cfg.analyze.skip_existing = False
    cfg.ai.providers = {}
    cfg.ai.tasks = {}
    cfg.compress.target_size_mb = 5
    cfg.compress.max_width = 640
    cfg.compress.fps = 15
    cfg.compress.codec = "libx264"
    cfg.compress.remove_audio = True
    cfg.compress.crf = 23
    cfg.plan.use_transcripts = True
    cfg.whisper.enabled = False
    return cfg


class TestRunPipelineStepsCancel:
    def test_episode_scope_resolves_members_and_preserves_file_filter(self, tmp_path: Path):
        config = _mock_config(tmp_path)
        config.project_dir = tmp_path
        source = tmp_path / "A.mp4"
        source.write_bytes(b"video")
        (tmp_path / "videos.json").write_text("[" + repr(str(source)).replace("'", '"') + "]", encoding="utf-8")
        (tmp_path / "episodes.json").write_text(
            '{"episodes":[{"id":"food","members":["A"]}]}',
            encoding="utf-8",
        )
        captured = []

        def fake_step(*args, **kwargs):
            captured.append(kwargs.get("files"))
            return None

        with (
            patch("clio.pipeline._STEP_FUNCS", {"analyze": fake_step}),
            patch("clio.pipeline.auto_reindex_if_needed"),
            patch("clio.pipeline.ProgressTracker"),
            patch("clio.pipeline.timed", lambda msg: MagicMock(__enter__=lambda s: None, __exit__=lambda *a: None)),
        ):
            run_pipeline_steps(config, steps=["analyze"], episode_id="food")
        assert captured == [[str(source)]]

    def test_default_pipeline_orders_transcribe_before_analysis(self):
        from clio.pipeline import PIPELINE_STEPS, SINGLE_VIDEO_RERUN_STEPS

        assert PIPELINE_STEPS == (
            "compress",
            "transcribe",
            "analyze",
            "consistency",
            "voiceover",
            "plan",
            "plan_voiceover",
            "label",
        )
        assert SINGLE_VIDEO_RERUN_STEPS == (
            "compress",
            "transcribe",
            "analyze",
            "voiceover",
        )

    def test_cancel_stops_after_current_step(self):
        """cancel_event 设置后 pipeline 在步骤间退出"""
        config = _mock_config(Path(""))
        cancel_event = Event()
        calls: list[str] = []

        def _fake_compress(*a, **kw):
            calls.append("compress")
            cancel_event.set()
            return None

        def _fake_analyze(*a, **kw):
            calls.append("analyze")
            return None

        fake_funcs = {"compress": _fake_compress, "analyze": _fake_analyze}
        with (
            patch("clio.pipeline._STEP_FUNCS", fake_funcs),
            patch("builtins.print"),
            patch("clio.pipeline.timed", lambda msg: MagicMock(__enter__=lambda s: None, __exit__=lambda *a: None)),
        ):
            run_pipeline_steps(config, steps=["compress", "analyze"], cancel_event=cancel_event)

        # After compress sets cancel_event, analyze should NOT run
        assert "compress" in calls
        assert "analyze" not in calls, f"analyze should not run after cancel, got calls: {calls}"

    def test_cancel_event_passed_to_compress(self):
        """cancel_event 应传递给 compress step"""
        config = _mock_config(Path(""))
        cancel_event = Event()
        compress_kwargs: dict = {}

        def _compress_mock(*a, **kw):
            compress_kwargs.update(kw)
            return None

        fake_funcs = {"compress": _compress_mock}
        with (
            patch("clio.pipeline._STEP_FUNCS", fake_funcs),
            patch("builtins.print"),
            patch("clio.pipeline.timed", lambda msg: MagicMock(__enter__=lambda s: None, __exit__=lambda *a: None)),
        ):
            run_pipeline_steps(config, steps=["compress"], cancel_event=cancel_event)

        assert compress_kwargs.get("cancel_event") is cancel_event, (
            f"Expected cancel_event to be passed, got kwargs: {compress_kwargs}"
        )

    def test_cancel_event_passed_to_transcribe(self):
        """cancel_event 应传递给 transcribe step"""
        config = _mock_config(Path(""))
        config.whisper.enabled = True
        cancel_event = Event()
        transcribe_kwargs: dict = {}

        def _transcribe_mock(*a, **kw):
            transcribe_kwargs.update(kw)
            return 0

        fake_funcs = {"transcribe": _transcribe_mock}
        with (
            patch("clio.pipeline._STEP_FUNCS", fake_funcs),
            patch("builtins.print"),
            patch("clio.pipeline.timed", lambda msg: MagicMock(__enter__=lambda s: None, __exit__=lambda *a: None)),
        ):
            run_pipeline_steps(config, steps=["transcribe"], cancel_event=cancel_event)

        assert transcribe_kwargs.get("cancel_event") is cancel_event, (
            f"Expected cancel_event to be passed, got kwargs: {transcribe_kwargs}"
        )

    def test_cancel_event_passed_to_all_steps(self):
        """cancel_event 应传递给所有 step（U-005 统一后）"""
        config = _mock_config(Path(""))
        cancel_event = Event()
        all_kwargs: dict[str, dict] = {}

        def _make_mock(name):
            def _mock(*a, **kw):
                all_kwargs[name] = kw
                return None

            return _mock

        fake_funcs = {
            s: _make_mock(s) for s in ("analyze", "consistency", "voiceover", "plan", "plan_voiceover", "label")
        }
        with (
            patch("clio.pipeline._STEP_FUNCS", fake_funcs),
            patch("builtins.print"),
            patch("clio.pipeline.timed", lambda msg: MagicMock(__enter__=lambda s: None, __exit__=lambda *a: None)),
        ):
            run_pipeline_steps(config, steps=list(fake_funcs), cancel_event=cancel_event)

        for step in ("analyze", "consistency", "voiceover", "plan", "plan_voiceover", "label"):
            assert all_kwargs[step].get("cancel_event") is cancel_event, (
                f"{step} should receive cancel_event, got: {all_kwargs[step]}"
            )

    def test_files_kwarg_propagation(self):
        config = _mock_config(Path(""))
        all_kwargs: dict[str, dict] = {}

        def _make_mock(name):
            def _mock(*a, **kw):
                all_kwargs[name] = kw
                return None

            return _mock

        fake_funcs = {
            s: _make_mock(s)
            for s in (
                "compress",
                "analyze",
                "consistency",
                "voiceover",
                "transcribe",
                "plan",
                "plan_voiceover",
                "label",
            )
        }
        with (
            patch("clio.pipeline._STEP_FUNCS", fake_funcs),
            patch("builtins.print"),
            patch("clio.pipeline.timed", lambda msg: MagicMock(__enter__=lambda s: None, __exit__=lambda *a: None)),
        ):
            run_pipeline_steps(config, steps=list(fake_funcs), files=["001_A", "002_B"])

        for step in (
            "compress",
            "analyze",
            "consistency",
            "voiceover",
            "transcribe",
            "plan",
            "plan_voiceover",
            "label",
        ):
            assert all_kwargs[step].get("files") == ["001_A", "002_B"], (
                f"{step} should receive files kwarg, got: {all_kwargs[step]}"
            )

    def test_overwrite_kwarg_propagation(self):
        config = _mock_config(Path(""))
        all_kwargs: dict[str, dict] = {}

        def _make_mock(name):
            def _mock(*a, **kw):
                all_kwargs[name] = kw
                return None

            return _mock

        fake_funcs = {
            s: _make_mock(s)
            for s in (
                "compress",
                "analyze",
                "consistency",
                "voiceover",
                "transcribe",
                "plan",
                "plan_voiceover",
                "label",
            )
        }
        with (
            patch("clio.pipeline._STEP_FUNCS", fake_funcs),
            patch("builtins.print"),
            patch("clio.pipeline.timed", lambda msg: MagicMock(__enter__=lambda s: None, __exit__=lambda *a: None)),
        ):
            run_pipeline_steps(config, steps=list(fake_funcs), overwrite=True)

        for step in (
            "compress",
            "analyze",
            "consistency",
            "voiceover",
            "transcribe",
            "plan",
            "plan_voiceover",
            "label",
        ):
            assert all_kwargs[step].get("overwrite") is True, (
                f"{step} should receive overwrite=True, got: {all_kwargs[step]}"
            )

    def test_plan_overwrite_confirmation_only_propagates_to_plan(self):
        config = _mock_config(Path(""))
        all_kwargs: dict[str, dict] = {}

        def _make_mock(name):
            def _mock(*a, **kw):
                all_kwargs[name] = kw
                return None

            return _mock

        fake_funcs = {
            s: _make_mock(s)
            for s in (
                "compress",
                "analyze",
                "consistency",
                "voiceover",
                "transcribe",
                "plan",
                "plan_voiceover",
                "label",
            )
        }
        with (
            patch("clio.pipeline._STEP_FUNCS", fake_funcs),
            patch("builtins.print"),
            patch("clio.pipeline.timed", lambda msg: MagicMock(__enter__=lambda s: None, __exit__=lambda *a: None)),
        ):
            run_pipeline_steps(config, steps=list(fake_funcs), confirm_plan_overwrite=True)

        assert all_kwargs["plan"].get("confirm_plan_overwrite") is True
        for step in ("compress", "analyze", "consistency", "voiceover", "transcribe", "label"):
            assert "confirm_plan_overwrite" not in all_kwargs[step]

    def test_artifact_overwrite_confirmation_only_propagates_to_protected_artifacts(self):
        config = _mock_config(Path(""))
        all_kwargs: dict[str, dict] = {}

        def _make_mock(name):
            def _mock(*a, **kw):
                all_kwargs[name] = kw
                return None

            return _mock

        fake_funcs = {
            s: _make_mock(s)
            for s in (
                "compress",
                "analyze",
                "consistency",
                "voiceover",
                "transcribe",
                "plan",
                "plan_voiceover",
                "label",
            )
        }
        with (
            patch("clio.pipeline._STEP_FUNCS", fake_funcs),
            patch("builtins.print"),
            patch("clio.pipeline.timed", lambda msg: MagicMock(__enter__=lambda s: None, __exit__=lambda *a: None)),
        ):
            run_pipeline_steps(config, steps=list(fake_funcs), confirm_artifact_overwrite=True)

        assert all_kwargs["analyze"].get("confirm_artifact_overwrite") is True
        assert all_kwargs["plan"].get("confirm_artifact_overwrite") is True
        assert all_kwargs["voiceover"].get("confirm_artifact_overwrite") is True
        assert all_kwargs["plan_voiceover"].get("confirm_artifact_overwrite") is True
        for step in ("compress", "consistency", "transcribe", "label"):
            assert "confirm_artifact_overwrite" not in all_kwargs[step]

    def test_nonzero_step_result_fails_pipeline(self, tmp_path: Path):
        config = _mock_config(tmp_path)
        tracker = MagicMock()
        with patch("clio.pipeline._STEP_FUNCS", {"transcribe": lambda *args, **kwargs: 1}):
            with pytest.raises(RuntimeError, match="退出码 1"):
                run_pipeline_steps(config, steps=["transcribe"], tracker=tracker)
        tracker.done.assert_not_called()
        tracker.error.assert_called_once()

    def test_returns_structured_summary(self, tmp_path: Path):
        config = _mock_config(tmp_path)
        tracker = MagicMock()
        with patch("clio.pipeline._STEP_FUNCS", {"analyze": lambda *args, **kwargs: ["a", "b"]}):
            result = run_pipeline_steps(config, steps=["analyze"], tracker=tracker)
        assert result == {
            "steps": [{"name": "analyze", "processed": 2, "failed": 0}],
            "processed": 2,
            "warning_count": 0,
            "error_count": 0,
        }

    def test_partial_analyze_failure_continues_pipeline(self, tmp_path: Path):
        config = _mock_config(tmp_path)
        tracker = MagicMock()
        calls: list[str] = []

        def _analyze(*args, **kwargs):
            calls.append("analyze")
            return AnalyzeResult(failed=1)

        def _voiceover(*args, **kwargs):
            calls.append("voiceover")
            return ["script"]

        with (
            patch("clio.pipeline.auto_reindex_if_needed"),
            patch("clio.pipeline._STEP_FUNCS", {"analyze": _analyze, "voiceover": _voiceover}),
        ):
            result = run_pipeline_steps(config, steps=["analyze", "voiceover"], tracker=tracker)

        assert calls == ["analyze", "voiceover"]
        assert result["steps"] == [
            {"name": "analyze", "processed": 0, "failed": 1},
            {"name": "voiceover", "processed": 1, "failed": 0},
        ]
        assert result["processed"] == 1
        assert result["error_count"] == 1
        tracker.done.assert_called_once()

    def test_strict_partial_analyze_failure_stops_pipeline(self, tmp_path: Path):
        config = _mock_config(tmp_path)
        tracker = MagicMock()
        calls: list[str] = []

        def _analyze(*args, **kwargs):
            calls.append("analyze")
            return AnalyzeResult(failed=1)

        def _voiceover(*args, **kwargs):
            calls.append("voiceover")
            return ["script"]

        with (
            patch("clio.pipeline.auto_reindex_if_needed"),
            patch("clio.pipeline._STEP_FUNCS", {"analyze": _analyze, "voiceover": _voiceover}),
            pytest.raises(RuntimeError) as exc_info,
        ):
            run_pipeline_steps(config, steps=["analyze", "voiceover"], tracker=tracker, strict=True)

        assert t("task.analyze.incomplete", {"completed": 0, "failed": 1}) in str(exc_info.value)
        assert calls == ["analyze"]
        tracker.error.assert_called_once()
        tracker.done.assert_not_called()

    def test_full_pipeline_propagates_transcribe_failure(self, tmp_path: Path):
        config = _mock_config(tmp_path)
        with (
            patch("clio.pipeline._STEP_FUNCS", {"transcribe": lambda *args, **kwargs: 1}),
            patch("builtins.print"),
        ):
            with pytest.raises(RuntimeError, match="语音转录失败"):
                run_full_pipeline(config)


class TestAllDayScoping:
    def test_plan_all_days_uses_collection_entrypoint(self, tmp_path: Path):
        config = _mock_config(tmp_path)
        tracker = MagicMock()
        plan_step = MagicMock()
        expected = {"days": [{"day_label": "day1"}, {"day_label": "day2"}]}
        with (
            patch("clio.pipeline.auto_reindex_if_needed"),
            patch("clio.pipeline.discover_day_labels", return_value=["day1", "day2"]),
            patch("clio.pipeline.run_plan_all_days", return_value=expected) as all_days,
            patch("clio.pipeline._STEP_FUNCS", {"plan": plan_step}),
            patch("builtins.print"),
            patch("clio.pipeline.timed", lambda msg: MagicMock(__enter__=lambda s: None, __exit__=lambda *a: None)),
        ):
            result = run_pipeline_steps(
                config,
                steps=["plan"],
                tracker=tracker,
                all_days=True,
                overwrite=True,
                confirm_artifact_overwrite=True,
                context_override="focus",
                task_prompts={"plan": "brief"},
            )

        plan_step.assert_not_called()
        all_days.assert_called_once_with(
            config,
            tracker=tracker,
            cancel_event=None,
            overwrite=True,
            confirm_artifact_overwrite=True,
            context_override="focus",
            task_prompts={"plan": "brief"},
        )
        assert result["processed"] == 1
        assert result["steps"] == [{"name": "plan", "processed": 1, "failed": 0}]

    def test_day_scoped_steps_run_in_sorted_day_order(self, tmp_path: Path):
        config = _mock_config(tmp_path)
        tracker = MagicMock()
        calls: dict[str, list[str]] = {"consistency": [], "plan_voiceover": []}

        def _make_mock(name):
            def _mock(config_arg, day_label, tracker_arg, **kwargs):
                calls[name].append(day_label)
                return {"day_label": day_label}

            return _mock

        fake_funcs = {name: _make_mock(name) for name in calls}
        with (
            patch("clio.pipeline.auto_reindex_if_needed"),
            patch("clio.pipeline.discover_day_labels", return_value=["day1", "day2", "day3"]),
            patch("clio.pipeline._STEP_FUNCS", fake_funcs),
            patch("builtins.print"),
            patch("clio.pipeline.timed", lambda msg: MagicMock(__enter__=lambda s: None, __exit__=lambda *a: None)),
        ):
            result = run_pipeline_steps(config, steps=list(calls), tracker=tracker, all_days=True)

        expected = ["day1", "day2", "day3"]
        assert calls == {"consistency": expected, "plan_voiceover": expected}
        assert result["processed"] == 6

    def test_non_day_step_runs_once(self, tmp_path: Path):
        config = _mock_config(tmp_path)
        tracker = MagicMock()
        analyze = MagicMock(return_value=["a"])
        with (
            patch("clio.pipeline.auto_reindex_if_needed"),
            patch("clio.pipeline.discover_day_labels", return_value=["day1", "day2"]),
            patch("clio.pipeline._STEP_FUNCS", {"analyze": analyze}),
            patch("builtins.print"),
            patch("clio.pipeline.timed", lambda msg: MagicMock(__enter__=lambda s: None, __exit__=lambda *a: None)),
        ):
            result = run_pipeline_steps(config, steps=["analyze"], tracker=tracker, all_days=True)

        analyze.assert_called_once_with(config, tracker, use_transcripts=True)
        assert result["processed"] == 1

    def test_rejects_all_days_with_selected_files(self, tmp_path: Path):
        config = _mock_config(tmp_path)
        with patch("clio.pipeline.auto_reindex_if_needed") as reindex:
            with pytest.raises(ValueError):
                run_pipeline_steps(config, steps=["plan"], files=["A.mp4"], all_days=True)
        reindex.assert_not_called()


def test_all_days_discovers_outputs_created_by_prior_steps(tmp_path: Path):
    from clio.tests.test_run_preview import _config, _write_day_analysis

    config = _config(tmp_path, tmp_path / "output")
    calls = []

    def analyze(*args, **kwargs):
        _write_day_analysis(config, "001", "A", "day1")
        _write_day_analysis(config, "002", "B", "day2")
        return []

    def consistency(cfg, day, *args, **kwargs):
        calls.append(("consistency", day))

    def voiceover(cfg, day, *args, **kwargs):
        calls.append(("plan_voiceover", day))

    with (
        patch("clio.pipeline.auto_reindex_if_needed"),
        patch(
            "clio.pipeline._STEP_FUNCS",
            {
                "analyze": analyze,
                "consistency": consistency,
                "plan_voiceover": voiceover,
            },
        ),
    ):
        run_pipeline_steps(
            config, steps=["analyze", "consistency", "plan_voiceover"], all_days=True, tracker=MagicMock()
        )
    assert calls == [
        ("consistency", "day1"),
        ("consistency", "day2"),
        ("plan_voiceover", "day1"),
        ("plan_voiceover", "day2"),
    ]


@pytest.mark.parametrize("enabled", [True, False])
def test_pipeline_forwards_transcript_option_only_to_analysis(tmp_path: Path, enabled: bool):
    from clio.tests.test_run_preview import _config

    config = _config(tmp_path, tmp_path / "output")
    config.plan.use_transcripts = enabled
    analyze = MagicMock(return_value=[])
    other = MagicMock(return_value=None)
    with (
        patch("clio.pipeline.auto_reindex_if_needed"),
        patch("clio.pipeline._STEP_FUNCS", {"analyze": analyze, "voiceover": other}),
    ):
        run_pipeline_steps(config, steps=["analyze", "voiceover"], tracker=MagicMock())
    assert analyze.call_args.kwargs["use_transcripts"] is enabled
    assert "use_transcripts" not in other.call_args.kwargs


def test_disabled_transcription_is_not_executed(tmp_path: Path):
    config = _mock_config(tmp_path)
    config.plan.use_transcripts = False
    transcribe = MagicMock(return_value=0)
    with patch("clio.pipeline.auto_reindex_if_needed"), patch("clio.pipeline._STEP_FUNCS", {"transcribe": transcribe}):
        run_pipeline_steps(config, steps=["transcribe"], tracker=MagicMock())
    transcribe.assert_not_called()


def test_empty_explicit_steps_fail_before_any_mutation(tmp_path: Path):
    config = _mock_config(tmp_path / "output")
    with patch("clio.pipeline.auto_reindex_if_needed") as reindex:
        with pytest.raises(ValueError, match=t("run.need_steps")):
            run_pipeline_steps(config, steps=[])
    reindex.assert_not_called()
    assert not config.paths.output_dir.exists()
