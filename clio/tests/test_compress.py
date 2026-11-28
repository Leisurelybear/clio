"""Tests for clio/compress.py — compress_video."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from clio.compress import _is_hdr_source, _select_video_bitrate, analysis_compress_advice, compress_video
from clio.config import AppConfig


def _default_config() -> AppConfig:
    return cast(
        AppConfig,
        SimpleNamespace(
            paths=SimpleNamespace(ffmpeg="ffmpeg", ffprobe="ffprobe"),
            compress=SimpleNamespace(
                target_size_mb=5,
                max_width=640,
                fps=15,
                codec="libx264",
                remove_audio=True,
                crf=23,
                min_video_kbps=800,
                max_video_kbps=8000,
            ),
        ),
    )


def _mock_ffmpeg(ffmpeg_calls: list[list[str]]) -> Callable[..., None]:
    """Create a mock run_ffmpeg that records calls and creates the output file."""

    def _run(args, ff, progress_callback=None, **kwargs):
        ffmpeg_calls.append(args)
        # Create the output file (last arg after -y) so stat() works
        if "-y" in args:
            out_path = Path(args[-1])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"\x00" * 50_000)

    return _run


class TestAnalysisCompressAdvice:
    @pytest.mark.parametrize(
        ("resolution", "width", "fps", "expected"),
        [
            ("high", 640, 15, ["max_width"]),
            ("high", 1279, 15, ["max_width"]),
            ("high", 1280, 15, []),
            ("medium", 640, 15, []),
            ("medium", 640, 1, ["fps"]),
            ("medium", 640, 2, []),
            ("low", 640, 1, []),
            ("high", 640, 1, ["max_width", "fps"]),
        ],
    )
    def test_recommendations_are_deterministic(self, resolution: str, width: int, fps: float, expected: list[str]):
        advice = analysis_compress_advice(media_resolution=resolution, max_width=width, fps=fps)

        assert [item.field for item in advice] == expected


class TestHdrDetection:
    @pytest.mark.parametrize(
        ("transfer", "expected"),
        [
            ("smpte2084", True),
            ("ARIB-STD-B67", True),
            ("bt709", False),
            ("", False),
        ],
    )
    def test_detects_pq_and_hlg_sources(self, monkeypatch, tmp_path: Path, transfer: str, expected: bool):
        monkeypatch.setattr("clio.compress.probe_media_details", lambda *_: {"color_transfer": transfer})

        assert _is_hdr_source(tmp_path / "input.mp4", "ffprobe") is expected

    def test_probe_failure_is_treated_as_sdr(self, monkeypatch, tmp_path: Path):
        def _fail(*_args):
            raise RuntimeError("probe failed")

        monkeypatch.setattr("clio.compress.probe_media_details", _fail)

        assert _is_hdr_source(tmp_path / "input.mp4", "ffprobe") is False


class TestCompressVideo:
    @pytest.fixture(autouse=True)
    def _assume_sdr_source(self, monkeypatch):
        monkeypatch.setattr("clio.compress._is_hdr_source", lambda *_args: False)

    def test_zero_duration_raises(self, monkeypatch, tmp_path: Path):
        src = tmp_path / "input.mp4"
        src.write_bytes(b"")
        out = tmp_path / "out.mp4"
        monkeypatch.setattr("clio.compress.resolve_binary", lambda *a: "ffmpeg")
        monkeypatch.setattr("clio.compress.get_duration_sec", lambda *a: 0.0)

        with pytest.raises(ValueError, match="无法读取视频时长"):
            compress_video(src, out, _default_config())

    def test_negative_duration_raises(self, monkeypatch, tmp_path: Path):
        src = tmp_path / "input.mp4"
        src.write_bytes(b"")
        out = tmp_path / "out.mp4"
        monkeypatch.setattr("clio.compress.resolve_binary", lambda *a: "ffmpeg")
        monkeypatch.setattr("clio.compress.get_duration_sec", lambda *a: -1.0)

        with pytest.raises(ValueError, match="无法读取视频时长"):
            compress_video(src, out, _default_config())

    def _run_compress(self, monkeypatch, tmp_path, **cfg_overrides):
        src = tmp_path / "input.mp4"
        src.write_bytes(b"\x00" * 100_000)
        out = tmp_path / "out.mp4"
        monkeypatch.setattr("clio.compress.resolve_binary", lambda *a: "ffmpeg")
        monkeypatch.setattr("clio.compress.get_duration_sec", lambda *a: 60.0)
        ffmpeg_calls: list[list[str]] = []
        monkeypatch.setattr("clio.compress.run_ffmpeg", _mock_ffmpeg(ffmpeg_calls))
        cfg = _default_config()
        for k, v in cfg_overrides.items():
            setattr(cfg.compress, k, v)
        result = compress_video(src, out, cfg)
        return result, out, ffmpeg_calls

    def test_basic_compress_no_audio(self, monkeypatch, tmp_path: Path):
        result, out, calls = self._run_compress(monkeypatch, tmp_path)
        assert result == out
        assert len(calls) == 1
        args = calls[0]
        vf_idx = args.index("-vf")
        assert "scale" in args[vf_idx + 1]
        assert "fps=15" in args[vf_idx + 1]
        assert "+faststart" in args
        assert "-an" in args
        assert "-b:v" in args

    def test_forces_8_bit_yuv420p_output(self, monkeypatch, tmp_path: Path):
        _result, _out, calls = self._run_compress(monkeypatch, tmp_path)

        args = calls[0]
        assert args[args.index("-pix_fmt") + 1] == "yuv420p"
        assert args[args.index("-vf") + 1].endswith(",format=yuv420p")

    def test_hdr_source_gets_hdr_to_sdr_tonemap(self, monkeypatch, tmp_path: Path):
        monkeypatch.setattr("clio.compress._is_hdr_source", lambda *_args: True)
        # The local ffmpeg build may omit zscale; the tone-map branch itself is
        # what this test covers (fallback is covered in the review regression test).
        monkeypatch.setattr("clio.compress.has_filter", lambda *_args: True)

        _result, _out, calls = self._run_compress(monkeypatch, tmp_path)

        args = calls[0]
        vf = args[args.index("-vf") + 1]
        assert vf.startswith("zscale=t=linear:npl=100")
        assert "tonemap=tonemap=hable:desat=0" in vf
        assert "zscale=t=bt709:m=bt709:r=tv" in vf
        assert args[args.index("-pix_fmt") + 1] == "yuv420p"

    def test_compress_with_audio(self, monkeypatch, tmp_path: Path):
        result, out, calls = self._run_compress(monkeypatch, tmp_path, remove_audio=False)
        assert result == out
        args = calls[0]
        assert "-an" not in args
        assert args[args.index("-ac") + 1] == "1"
        assert args[args.index("-c:a") + 1] == "aac"
        assert args[args.index("-b:a") + 1] == "64k"
        assert "-b:v" in args

    def test_crf_mode(self, monkeypatch, tmp_path: Path):
        result, out, calls = self._run_compress(monkeypatch, tmp_path, target_size_mb=0)
        assert result == out
        args = calls[0]
        assert "-b:v" not in args
        crf_idx = args.index("-crf")
        assert args[crf_idx + 1] == "23"

    def test_temp_output_names_muxer_explicitly(self, monkeypatch, tmp_path: Path):
        """The ".part" temp suffix hides the container from ffmpeg's muxer guess."""
        _, _, calls = self._run_compress(monkeypatch, tmp_path)
        args = calls[0]
        assert "-f" in args
        assert args[args.index("-f") + 1] == "mp4"
        # The format flag must be an output option, i.e. before the output path.
        assert args.index("-f") < len(args) - 1
        assert args[-1].endswith(".part")

    def test_mov_output_uses_mov_muxer(self, monkeypatch, tmp_path: Path):
        src = tmp_path / "input.mp4"
        src.write_bytes(b"\x00" * 100_000)
        out = tmp_path / "out.mov"
        monkeypatch.setattr("clio.compress.resolve_binary", lambda *a: "ffmpeg")
        monkeypatch.setattr("clio.compress.get_duration_sec", lambda *a: 60.0)
        ffmpeg_calls: list[list[str]] = []
        monkeypatch.setattr("clio.compress.run_ffmpeg", _mock_ffmpeg(ffmpeg_calls))
        compress_video(src, out, _default_config())
        args = ffmpeg_calls[0]
        assert args[args.index("-f") + 1] == "mov"

    def test_bitrate_floor(self, monkeypatch, tmp_path: Path):
        src = tmp_path / "input.mp4"
        src.write_bytes(b"\x00" * 100_000)
        out = tmp_path / "out.mp4"
        monkeypatch.setattr("clio.compress.resolve_binary", lambda *a: "ffmpeg")
        monkeypatch.setattr("clio.compress.get_duration_sec", lambda *a: 1.0)
        ffmpeg_calls: list[list[str]] = []
        monkeypatch.setattr("clio.compress.run_ffmpeg", _mock_ffmpeg(ffmpeg_calls))
        cfg = _default_config()
        cast(Any, cfg.compress).target_size_mb = 1
        compress_video(src, out, cfg)
        args = ffmpeg_calls[0]
        bv_idx = args.index("-b:v")
        assert int(args[bv_idx + 1]) >= 800_000

    def test_forty_minute_source_is_capped_to_upload_budget(self):
        duration = 40 * 60
        bitrate = _select_video_bitrate(
            target_size_mb=1000.0,
            duration_sec=duration,
            remove_audio=True,
            min_video_kbps=800,
            max_video_kbps=8000,
        )
        projected_mb = bitrate * duration / 8 / 1024 / 1024

        assert projected_mb <= 200 * 0.95
        assert bitrate < 800_000  # the generic analysis floor must yield to the cap

    def test_budget_overflow_surfaces_a_clear_error(self):
        with pytest.raises(ValueError, match="上传上限"):
            _select_video_bitrate(
                target_size_mb=1000.0,
                duration_sec=30_000,
                remove_audio=True,
                min_video_kbps=800,
                max_video_kbps=8000,
                upload_max_mb=1,
            )

    def test_crf_mode_switches_to_capped_bitrate_for_very_long_source(self, monkeypatch, tmp_path: Path, capsys):
        src = tmp_path / "input.mp4"
        src.write_bytes(b"\x00" * 100_000)
        out = tmp_path / "out.mp4"
        monkeypatch.setattr("clio.compress.resolve_binary", lambda *a: "ffmpeg")
        monkeypatch.setattr("clio.compress.get_duration_sec", lambda *a: 2400.0)
        ffmpeg_calls: list[list[str]] = []
        monkeypatch.setattr("clio.compress.run_ffmpeg", _mock_ffmpeg(ffmpeg_calls))

        compress_video(src, out, _default_config())
        args = ffmpeg_calls[0]
        bitrate = int(args[args.index("-b:v") + 1])
        assert bitrate * 2400 / 8 / 1024 / 1024 <= 200 * 0.95
        hint = capsys.readouterr().out
        assert "MB" in hint and ("上限" in hint or "cap" in hint)

    def test_long_video_keeps_analysis_bitrate_floor(self, monkeypatch, tmp_path: Path):
        src = tmp_path / "input.mp4"
        src.write_bytes(b"\x00" * 100_000)
        out = tmp_path / "out.mp4"
        monkeypatch.setattr("clio.compress.resolve_binary", lambda *a: "ffmpeg")
        monkeypatch.setattr("clio.compress.get_duration_sec", lambda *a: 600.0)
        ffmpeg_calls: list[list[str]] = []
        monkeypatch.setattr("clio.compress.run_ffmpeg", _mock_ffmpeg(ffmpeg_calls))

        compress_video(src, out, _default_config())

        args = ffmpeg_calls[0]
        bv_idx = args.index("-b:v")
        assert int(args[bv_idx + 1]) == 800_000

    def test_short_video_is_capped_by_max_video_kbps(self, monkeypatch, tmp_path: Path):
        src = tmp_path / "input.mp4"
        src.write_bytes(b"\x00" * 100_000)
        out = tmp_path / "out.mp4"
        monkeypatch.setattr("clio.compress.resolve_binary", lambda *a: "ffmpeg")
        monkeypatch.setattr("clio.compress.get_duration_sec", lambda *a: 1.0)
        ffmpeg_calls: list[list[str]] = []
        monkeypatch.setattr("clio.compress.run_ffmpeg", _mock_ffmpeg(ffmpeg_calls))

        compress_video(src, out, _default_config())

        args = ffmpeg_calls[0]
        bv_idx = args.index("-b:v")
        assert int(args[bv_idx + 1]) == 8_000_000

    def test_custom_bitrate_limits_are_applied(self):
        assert (
            _select_video_bitrate(
                target_size_mb=0.01,
                duration_sec=600.0,
                remove_audio=True,
                min_video_kbps=1200,
                max_video_kbps=2400,
            )
            == 1_200_000
        )
        assert (
            _select_video_bitrate(
                target_size_mb=100.0,
                duration_sec=1.0,
                remove_audio=True,
                min_video_kbps=1200,
                max_video_kbps=2400,
            )
            == 2_400_000
        )

    def test_size_summary_reports_actual_video_bitrate(self, monkeypatch, tmp_path: Path, capsys):
        monkeypatch.setenv("CLIO_LANG", "en")
        _, _, calls = self._run_compress(monkeypatch, tmp_path)
        args = calls[0]
        bitrate = int(args[args.index("-b:v") + 1])

        out = capsys.readouterr().out
        assert f"video target {bitrate // 1000} kbps" in out
        assert "5.0 MB budget" in out

    def test_crf_summary_reports_crf_mode(self, monkeypatch, tmp_path: Path, capsys):
        monkeypatch.setenv("CLIO_LANG", "en")
        self._run_compress(monkeypatch, tmp_path, target_size_mb=0)

        out = capsys.readouterr().out
        assert "CRF 23" in out
        assert "budget" not in out

    def test_cancel_during_compress(self, monkeypatch, tmp_path: Path):
        """cancel_event 被设置时 run_ffmpeg 应抛出 InterruptedError"""
        from threading import Event

        src = tmp_path / "input.mp4"
        src.write_bytes(b"\x00" * 100_000)
        out = tmp_path / "out.mp4"
        monkeypatch.setattr("clio.compress.resolve_binary", lambda *a: "ffmpeg")
        monkeypatch.setattr("clio.compress.get_duration_sec", lambda *a: 60.0)
        cancel_event = Event()
        cancel_event.set()

        def _raise_on_cancel(args, ffmpeg, progress_callback=None, cancel_event=None, **kw):
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("ffmpeg 被用户取消")
            # Should not reach here

        monkeypatch.setattr("clio.compress.run_ffmpeg", _raise_on_cancel)
        with pytest.raises(InterruptedError, match="ffmpeg 被用户取消"):
            compress_video(src, out, _default_config(), cancel_event=cancel_event)

    def test_failed_encode_preserves_existing_target(self, monkeypatch, tmp_path: Path):
        """A failed encode must not destroy the last valid compressed output."""
        src = tmp_path / "input.mp4"
        src.write_bytes(b"\x00" * 100_000)
        out = tmp_path / "out.mp4"
        out.write_bytes(b"previous-good")
        monkeypatch.setattr("clio.compress.resolve_binary", lambda *a: "ffmpeg")
        monkeypatch.setattr("clio.compress.get_duration_sec", lambda *a: 60.0)

        def _boom(args, ffmpeg, progress_callback=None, **kw):
            raise RuntimeError("ffmpeg 超时 fork 失败")

        monkeypatch.setattr("clio.compress.run_ffmpeg", _boom)
        with pytest.raises(RuntimeError, match="超时"):
            compress_video(src, out, _default_config())

        assert out.read_bytes() == b"previous-good"
        leftovers = [p for p in tmp_path.iterdir() if p.name.endswith(".part")]
        assert leftovers == []

    def test_cancel_leaves_no_part_temp(self, monkeypatch, tmp_path: Path):
        """Interrupted encode must clean up its temp file and keep target absent."""
        from threading import Event

        src = tmp_path / "input.mp4"
        src.write_bytes(b"\x00" * 100_000)
        out = tmp_path / "out.mp4"
        monkeypatch.setattr("clio.compress.resolve_binary", lambda *a: "ffmpeg")
        monkeypatch.setattr("clio.compress.get_duration_sec", lambda *a: 60.0)
        cancel_event = Event()
        cancel_event.set()

        def _raise_on_cancel(args, ffmpeg, progress_callback=None, cancel_event=None, **kw):
            raise InterruptedError("cancelled")

        monkeypatch.setattr("clio.compress.run_ffmpeg", _raise_on_cancel)
        with pytest.raises(InterruptedError):
            compress_video(src, out, _default_config(), cancel_event=cancel_event)

        assert not out.exists()
        assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".part")] == []
