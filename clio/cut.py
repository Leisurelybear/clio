from __future__ import annotations

import math
import threading
from pathlib import Path

from clio.i18n import t
from clio.log import format_duration, timed
from clio.utils import probe_media_details, run_ffmpeg

_HDR_COLOR_TRANSFERS = frozenset({"arib-std-b67", "smpte2084"})
_SDR_COLOR_TAGS = ("-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709")
_REC709_TONEMAP = (
    "zscale=t=linear:npl=100,format=gbrpf32le,"
    "zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
    "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
)


def _tone_maps_to_rec709(video_path: Path, ffprobe: str) -> bool:
    """Return whether an HDR-tagged source must be tone-mapped for 8-bit output.

    A common capture bug writes PQ/HLG transfer tags onto 8-bit footage. Cutting
    it with a plain re-encode keeps those tags on an 8-bit Rec.709 stream, which
    players render washed out. Probing the color transfer lets us tone map and
    write consistent Rec.709 tags whenever the output is forced to yuv420p.
    """
    if not ffprobe or not video_path.is_file():
        return False
    try:
        details = probe_media_details(video_path, ffprobe)
    except Exception:  # noqa: BLE001 - color probing must never block a cut
        return False
    transfer = str(details.get("color_transfer") or "").strip().lower()
    return transfer in _HDR_COLOR_TRANSFERS


def parse_time_range(range_str: str) -> tuple[float, float]:
    """将 '00:00-00:20' 格式解析为 (start_sec, end_sec)。"""
    parts = range_str.split("-", 1)
    if len(parts) != 2:
        raise ValueError(t("cut.parse.range_format", {"range": range_str}))
    start = _to_seconds(parts[0].strip())
    end = _to_seconds(parts[1].strip())
    if end <= start:
        raise ValueError(t("cut.parse.end_before_start", {"end": parts[1].strip(), "start": parts[0].strip()}))
    return start, end


def _to_seconds(s: str) -> float:
    """将 'HH:MM:SS' 或 'MM:SS' 或秒数转为 float 秒。"""
    s = s.strip()
    if not s:
        return 0.0
    chunks = s.split(":")
    if len(chunks) > 3:
        raise ValueError(t("cut.parse.too_many_parts", {"value": s}))
    try:
        values = [float(chunk) for chunk in chunks]
    except ValueError as e:
        raise ValueError(t("cut.parse.invalid_number", {"value": s, "detail": e})) from e
    if any(not math.isfinite(value) or value < 0 for value in values):
        raise ValueError(t("cut.parse.negative", {"value": s}))
    if len(values) == 3:
        hours, minutes, seconds = values
        if minutes >= 60 or seconds >= 60:
            raise ValueError(t("cut.parse.minute_second_range", {"value": s}))
        return hours * 3600 + minutes * 60 + seconds
    if len(values) == 2:
        minutes, seconds = values
        if seconds >= 60:
            raise ValueError(t("cut.parse.second_range", {"value": s}))
        return minutes * 60 + seconds
    return values[0]


def cut_one(
    video_path: Path,
    output_path: Path,
    start_sec: float,
    end_sec: float,
    ffmpeg: str,
    reencode: bool = True,
    cancel_event: threading.Event | None = None,
    *,
    ffprobe: str = "",
    video_preset: str = "medium",
    video_crf: int = 18,
    audio_bitrate_kbps: int = 192,
    fade_sec: float = 0.02,
) -> Path:
    """用 ffmpeg 从 video_path 中裁剪 [start_sec, end_sec] 区间到 output_path。

    默认重编码以保证裁剪点精确；传入 ``reencode=False`` 才使用快速流复制。
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    duration_sec = end_sec - start_sec
    if duration_sec <= 0:
        raise ValueError(t("cut.invalid_range", {"start": start_sec, "end": end_sec}))
    label = t(
        "cut.timed_label",
        {"name": video_path.name, "start": format_duration(start_sec), "end": format_duration(end_sec)},
    )

    args = [
        "-ss",
        str(start_sec),
        "-i",
        str(video_path),
        "-t",
        str(duration_sec),
    ]
    if reencode:
        # Force an 8-bit 4:2:0 output: 10-bit/HDR sources otherwise produce
        # High 10 H.264 that many editors and hardware decoders cannot open.
        preset = str(video_preset or "medium")
        try:
            crf = max(0, min(51, int(video_crf)))
        except (TypeError, ValueError):
            crf = 18
        args.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                preset,
                "-crf",
                str(crf),
                "-pix_fmt",
                "yuv420p",
            ]
        )
        if _tone_maps_to_rec709(video_path, ffprobe):
            args.extend(["-vf", _REC709_TONEMAP])
            # Overwrite the HDR tags so the 8-bit stream is not played as HDR.
            args.extend(_SDR_COLOR_TAGS)
        # 192k AAC avoids low-bitrate artifacts; the short afade ramps remove
        # the clicks caused by abrupt silence at the head and tail of a cut.
        try:
            audio_kbps = max(32, int(audio_bitrate_kbps))
        except (TypeError, ValueError):
            audio_kbps = 192
        args.extend(["-c:a", "aac", "-b:a", f"{audio_kbps}k"])
        try:
            fade = max(0.0, float(fade_sec))
        except (TypeError, ValueError):
            fade = 0.02
        if fade > 0:
            fade = min(fade, duration_sec / 4)
            if fade > 0:
                args.extend(
                    [
                        "-af",
                        f"afade=t=in:st=0:d={fade:.3f},afade=t=out:st={duration_sec - fade:.3f}:d={fade:.3f}",
                    ]
                )
    else:
        args.extend(["-c", "copy"])
    args.extend(["-y", str(output_path)])

    with timed(label):
        run_ffmpeg(args, ffmpeg, cancel_event=cancel_event)
    return output_path
