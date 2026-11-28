from __future__ import annotations

import math
import os
import subprocess
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from clio.config import AppConfig
from clio.i18n import t
from clio.log import format_size, timed
from clio.utils import get_duration_sec, probe_media_details, resolve_binary, run_ffmpeg, run_subprocess

ProgressCB = Callable[[float, float], None]  # (current_sec, total_sec)
AUDIO_BITRATE = 64_000
VIDEO_BITRATE_KILO = 1_000
ANALYSIS_WIDTH_MIN = 960
ANALYSIS_WIDTH_MAX = 1280
ANALYSIS_FPS_MIN = 2
ANALYSIS_FPS_MAX = 5
_HDR_COLOR_TRANSFERS = frozenset({"arib-std-b67", "smpte2084"})
_FILTER_CACHE: dict[str, frozenset[str]] = {}
_FILTER_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class AnalysisCompressAdvice:
    field: Literal["max_width", "fps"]
    current: int | float
    recommended_min: int
    recommended_max: int


def _select_video_bitrate(
    *,
    target_size_mb: float,
    duration_sec: float,
    remove_audio: bool,
    min_video_kbps: int,
    max_video_kbps: int,
    upload_max_mb: float = 200.0,
) -> int:
    """Return the target video bitrate for a duration-based size budget.

    ``target_size_mb`` is a best-effort budget for short clips. Very long clips
    keep a useful analysis bitrate floor, while very short clips are clamped so
    they do not spend an unbounded bitrate on a tiny file. Independently, the
    provider's upload cap bounds the bitrate: without it a ~40-minute window
    still exceeds 200 MB even after analysis windowing.
    """
    if duration_sec <= 0:
        raise ValueError(t("compress.duration_unreadable", {"path": ""}))
    target_bits = target_size_mb * 8 * 1024 * 1024
    if not remove_audio:
        target_bits -= int(AUDIO_BITRATE * duration_sec * 1.05)
    budget_bitrate = int(target_bits / duration_sec * 0.95)
    result = min(
        max(budget_bitrate, min_video_kbps * VIDEO_BITRATE_KILO),
        max_video_kbps * VIDEO_BITRATE_KILO,
    )
    upload_cap = int(upload_max_mb * 8 * 1024 * 1024 / duration_sec * 0.95)
    if not remove_audio:
        upload_cap -= int(AUDIO_BITRATE * 1.05)
    if result > upload_cap:
        if upload_cap < 100_000:
            raise ValueError(
                t(
                    "compress.upload_budget_overflow",
                    {"limit": f"{upload_max_mb:g}", "minutes": f"{duration_sec / 60:.1f}"},
                )
            )
        result = upload_cap
    return result


def _resolve_upload_max_mb(config: Any) -> float:
    """Provider upload limit used by the video analyzer (MiB)."""
    ai = getattr(config, "ai", None)
    tasks = getattr(ai, "tasks", {}) if ai is not None else {}
    providers = getattr(ai, "providers", {}) if ai is not None else {}
    provider_name = getattr(tasks.get("video_analyze"), "provider", "") if isinstance(tasks, dict) else ""
    provider = providers.get(provider_name) if isinstance(providers, dict) else None
    if provider is None and isinstance(providers, dict) and providers:
        provider = next(iter(providers.values()))
    value = getattr(provider, "video_upload_max_mb", 200) if provider is not None else 200
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 200.0
    return number if math.isfinite(number) and number > 0 else 200.0


def estimate_analysis_upload_mb(config: Any, duration_sec: float) -> float:
    """Estimate compressed size (MiB) at the configured bitrate floor.

    This deliberately applies the same budget/floor selection as
    :func:`compress_video` (via ``_select_video_bitrate``) but leaves the
    provider upload cap out: callers use the uncapped figure to warn about
    material whose minimum bitrate alone would exceed the cap.
    """
    if duration_sec <= 0 or not math.isfinite(duration_sec):
        return 0.0
    cfg = getattr(config, "compress", config)
    remove_audio = bool(getattr(cfg, "remove_audio", True))
    try:
        min_kbps = int(getattr(cfg, "min_video_kbps", 800))
        max_kbps = int(getattr(cfg, "max_video_kbps", 8000))
    except (TypeError, ValueError):
        return 0.0
    bitrate = _select_video_bitrate(
        target_size_mb=0.0,  # floor only; no size budget applies to this estimate
        duration_sec=duration_sec,
        remove_audio=remove_audio,
        min_video_kbps=min_kbps,
        max_video_kbps=max_kbps,
        upload_max_mb=1e12,  # effectively unlimited, so the cap cannot mask the floor
    )
    total_bits = bitrate * duration_sec
    if not remove_audio:
        total_bits += int(AUDIO_BITRATE * duration_sec * 1.05)
    return total_bits / 8 / 1024 / 1024


def analysis_compress_advice(
    *,
    media_resolution: str,
    max_width: int,
    fps: float,
) -> tuple[AnalysisCompressAdvice, ...]:
    """Return non-mutating compression advice for the requested analysis detail."""
    resolution = media_resolution.strip().lower()
    advice: list[AnalysisCompressAdvice] = []
    if resolution == "high" and max_width < ANALYSIS_WIDTH_MAX:
        advice.append(AnalysisCompressAdvice("max_width", max_width, ANALYSIS_WIDTH_MIN, ANALYSIS_WIDTH_MAX))
    if resolution != "low" and fps < ANALYSIS_FPS_MIN:
        advice.append(AnalysisCompressAdvice("fps", fps, ANALYSIS_FPS_MIN, ANALYSIS_FPS_MAX))
    return tuple(advice)


def _advice_number(value: Any, default: float = 0.0) -> float:
    """Coerce hand-edited YAML numbers before comparing them to thresholds."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def format_analysis_compress_advice(
    *,
    media_resolution: str,
    max_width: Any,
    fps: Any,
) -> list[str]:
    """Turn compression advice into the same warnings used at save and preview.

    The advice rules live in :func:`analysis_compress_advice` and are never
    changed here; this only renders them for surfaces outside the analyze task.
    """
    coerced_fps = _advice_number(fps)
    items = analysis_compress_advice(
        media_resolution=str(media_resolution or "medium"),
        max_width=int(_advice_number(max_width)),
        fps=coerced_fps,
    )
    # Keep the caller's numeric shape in messages (config.fps is an int); only
    # the comparison above needs the coerced float.
    display_fps = fps if isinstance(fps, (int, float)) and not isinstance(fps, bool) else coerced_fps
    warnings: list[str] = []
    for advice in items:
        if advice.field == "max_width":
            warnings.append(
                t(
                    "task.analyze.high_resolution_low_compress_width",
                    {
                        "width": advice.current,
                        "recommended_min": advice.recommended_min,
                        "recommended_max": advice.recommended_max,
                    },
                )
            )
        else:
            warnings.append(t("task.analyze.low_compress_fps", {"fps": display_fps}))
    return warnings


def analysis_compress_warnings(config: AppConfig) -> list[str]:
    """Compression quality warnings for the currently effective config."""
    return format_analysis_compress_advice(
        media_resolution=str(getattr(config.analyze, "media_resolution", "medium") or "medium"),
        max_width=getattr(config.compress, "max_width", 0),
        fps=getattr(config.compress, "fps", 0),
    )


def _is_hdr_source(input_path: Path, ffprobe: str) -> bool:
    """Return whether the source carries a PQ or HLG transfer function."""
    try:
        details = probe_media_details(input_path, ffprobe)
    except Exception:  # noqa: BLE001 - color probing must not block compression
        return False
    transfer = str(details.get("color_transfer") or "").strip().lower()
    return transfer in _HDR_COLOR_TRANSFERS


def _available_filters(ffmpeg: str) -> frozenset[str] | None:
    """Parse ``ffmpeg -filters`` once per binary; None when it cannot be probed."""
    with _FILTER_CACHE_LOCK:
        cached = _FILTER_CACHE.get(ffmpeg)
        if cached is not None:
            return cached
    try:
        result = run_subprocess(
            [str(ffmpeg), "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        # No usable probe: stay optimistic and let the encode report a missing
        # filter, which is the old behavior before this capability check.
        return None
    names: set[str] = set()
    for line in (result.stdout or "").splitlines():
        parts = line.split()
        # ffmpeg renders each filter as " T.C. name ..."; header/blank lines
        # have no flag column and are skipped.
        if len(parts) >= 2 and len(parts[0]) == 4:
            names.add(parts[1].lower())
    filters = frozenset(names)
    with _FILTER_CACHE_LOCK:
        _FILTER_CACHE[str(ffmpeg)] = filters
    return filters


def has_filter(ffmpeg: str, name: str) -> bool:
    """True when *ffmpeg* advertises the named filter (O-14)."""
    available = _available_filters(ffmpeg)
    if available is None:
        return True
    return name.lower() in available


def compress_video(
    input_path: Path,
    output_path: Path,
    config: AppConfig,
    progress_callback: ProgressCB | None = None,
    cancel_event: threading.Event | None = None,
) -> Path:
    """压缩视频：去声音、降分辨率，尽量接近目标大小。"""
    ffmpeg = resolve_binary(config.paths.ffmpeg, "ffmpeg")
    ffprobe = resolve_binary(config.paths.ffprobe, "ffprobe")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    duration = get_duration_sec(input_path, ffprobe)
    _cb = progress_callback

    def _on_ffmpeg_progress(sec: float) -> None:
        if _cb:
            _cb(sec, duration)

    if duration <= 0:
        raise ValueError(t("compress.duration_unreadable", {"path": input_path}))

    cfg = config.compress
    scale_and_fps = f"scale=min({cfg.max_width}\\,iw):-2,fps={cfg.fps}"
    if _is_hdr_source(input_path, ffprobe):
        # zscale converts PQ/HLG into linear light before Hable tone mapping,
        # then establishes standard BT.709 metadata for the SDR output. Builds
        # without those filters fall back to the same plain draw path as SDR.
        if has_filter(ffmpeg, "zscale") and has_filter(ffmpeg, "tonemap"):
            vf = (
                "zscale=t=linear:npl=100,format=gbrpf32le,"
                "zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
                f"zscale=t=bt709:m=bt709:r=tv,{scale_and_fps},format=yuv420p"
            )
            print(t("compress.hdr_tonemap", {"src": input_path.name}))
        else:
            vf = f"{scale_and_fps},format=yuv420p"
            print(t("compress.hdr_tonemap_unavailable", {"src": input_path.name}))
    else:
        vf = f"{scale_and_fps},format=yuv420p"

    args = [
        "-i",
        str(input_path),
        "-vf",
        vf,
        "-pix_fmt",
        "yuv420p",
        "-c:v",
        cfg.codec,
        "-movflags",
        "+faststart",
    ]

    if cfg.remove_audio:
        args.append("-an")
    else:
        args.extend(["-ac", "1", "-c:a", "aac", "-b:a", f"{AUDIO_BITRATE // 1000}k"])

    upload_max_mb = _resolve_upload_max_mb(config)
    upload_cap_bps = int(upload_max_mb * 8 * 1024 * 1024 * 0.95)
    budget_limited = False
    if cfg.target_size_mb > 0 or int(cfg.min_video_kbps) * VIDEO_BITRATE_KILO * duration > upload_cap_bps:
        if cfg.target_size_mb <= 0:
            # CRF mode cannot guarantee the provider upload cap. Long material
            # switches to the capped budget with an explicit hint.
            print(
                t(
                    "compress.upload_budget_hint",
                    {"limit": f"{upload_max_mb:g}", "minutes": f"{duration / 60:.1f}"},
                )
            )
            budget_limited = True
        video_bitrate = _select_video_bitrate(
            target_size_mb=cfg.target_size_mb if cfg.target_size_mb > 0 else upload_max_mb,
            duration_sec=duration,
            remove_audio=cfg.remove_audio,
            min_video_kbps=cfg.min_video_kbps,
            max_video_kbps=cfg.max_video_kbps,
            upload_max_mb=upload_max_mb,
        )
        video_kbps = video_bitrate / VIDEO_BITRATE_KILO
        args.extend(
            [
                "-b:v",
                str(video_bitrate),
                "-maxrate",
                str(video_bitrate),
                "-bufsize",
                str(video_bitrate * 2),
            ]
        )
    else:
        args.extend(["-crf", str(cfg.crf)])

    # Write to an exclusive temp file in the same directory, then atomically
    # replace the target only after the encode succeeds (GAP-P1-07). A failed
    # or cancelled encode must never destroy the last valid compressed output.
    fd, tmp_name = tempfile.mkstemp(prefix=f".{output_path.name}.", suffix=".part", dir=str(output_path.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    # The temp file ends in ".part", so ffmpeg cannot infer the container from
    # the extension; name the muxer explicitly (compress targets the
    # faststart-capable mp4/mov family, see -movflags above).
    muxer = "mov" if output_path.suffix.lower() == ".mov" else "mp4"
    args.extend(["-f", muxer, "-y", str(tmp)])
    orig_size = input_path.stat().st_size
    cmd_preview = f"ffmpeg {' '.join(args)}"
    print(f"  ffmpeg: {cmd_preview}")
    try:
        with timed(t("compress.timed_label", {"src": input_path.name, "dst": output_path.name})):
            run_ffmpeg(args, ffmpeg, progress_callback=_on_ffmpeg_progress, cancel_event=cancel_event)
        if get_duration_sec(tmp, ffprobe) <= 0:
            raise ValueError(t("compress.output_duration_unreadable", {"name": output_path.name}))
        os.replace(tmp, output_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    new_size = output_path.stat().st_size
    ratio = (1 - new_size / orig_size) * 100 if orig_size > 0 else 0
    if cfg.target_size_mb > 0 or budget_limited:
        print(
            t(
                "compress.size_summary",
                {
                    "before": format_size(orig_size),
                    "after": format_size(new_size),
                    "ratio": f"{ratio:.0f}",
                    "bitrate": f"{video_kbps:.0f}",
                    "budget": f"{upload_max_mb:.1f}" if budget_limited else f"{cfg.target_size_mb:.1f}",
                },
            )
        )
    else:
        print(
            t(
                "compress.size_summary_crf",
                {
                    "before": format_size(orig_size),
                    "after": format_size(new_size),
                    "ratio": f"{ratio:.0f}",
                    "crf": cfg.crf,
                },
            )
        )
    return output_path
