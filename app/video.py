"""Video helpers built on ffmpeg/ffprobe. Framework-free."""

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

HDR_TRANSFERS = ("arib-std-b67", "smpte2084")


class VideoError(Exception):
    """Raised for video problems; the message is safe to show to the user."""


@dataclass(frozen=True)
class MediaInfo:
    width: int  # displayed size (swapped when rotated by 90/270)
    height: int
    duration: float
    fps: float
    has_audio: bool
    hdr: bool
    color_primaries: str | None
    color_transfer: str | None
    color_space: str | None
    rotation: int  # 0, 90, 180 or 270


def _parse_rate(value: str | None) -> float:
    try:
        num, _, den = (value or "").partition("/")
        return float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0


def _rotation(stream: dict) -> int:
    angle = None
    for side in stream.get("side_data_list", []):
        if "rotation" in side:
            angle = side["rotation"]
            break
    if angle is None:
        angle = stream.get("tags", {}).get("rotate", 0)
    try:
        # ffprobe reports display rotation counter-clockwise; normalise to 0/90/180/270
        return int(float(angle)) % 360
    except (TypeError, ValueError):
        return 0


def probe(path: Path) -> MediaInfo:
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_streams", "-show_format", str(path)],
            capture_output=True, text=True, check=True,
        )
        data = json.loads(result.stdout)
    except (subprocess.CalledProcessError, json.JSONDecodeError, OSError) as exc:
        raise VideoError("Could not read this file as a video") from exc

    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise VideoError("No video stream found")

    rotation = _rotation(video)
    try:
        width, height = int(video["width"]), int(video["height"])
    except (KeyError, TypeError, ValueError) as exc:
        raise VideoError("Video has no usable dimensions") from exc
    if rotation in (90, 270):
        width, height = height, width

    fps = _parse_rate(video.get("avg_frame_rate")) or _parse_rate(video.get("r_frame_rate"))
    try:
        duration = float(data.get("format", {}).get("duration") or video.get("duration"))
    except (TypeError, ValueError) as exc:
        raise VideoError("Video has no usable duration") from exc
    transfer = video.get("color_transfer")

    return MediaInfo(
        width=width,
        height=height,
        duration=duration,
        fps=fps,
        has_audio=any(s.get("codec_type") == "audio" for s in streams),
        hdr=transfer in HDR_TRANSFERS,
        color_primaries=video.get("color_primaries"),
        color_transfer=transfer,
        color_space=video.get("color_space"),
        rotation=rotation,
    )
