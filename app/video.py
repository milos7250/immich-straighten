"""Video helpers built on ffmpeg/ffprobe. Framework-free."""

import asyncio
import collections
import contextlib
import functools
import json
import logging
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

HDR_TRANSFERS = ("arib-std-b67", "smpte2084")

PREVIEW_HEIGHT = int(os.environ.get("VIDEO_PREVIEW_HEIGHT", "720"))
# "cpu" (x264/x265) or "nvenc" (an NVIDIA GPU, falling back to the CPU for what it can't encode)
ENCODER = os.environ.get("VIDEO_ENCODER", "cpu").strip().lower()

log = logging.getLogger("immich-straighten")

Strength = Literal["off", "gentle", "normal", "strong"]
Quality = Literal["auto", "max", "high", "medium", "low"]

# Quality chosen in the editor -> (x264 CRF, x265 CRF for HDR, NVENC CQ); lower is better and
# bigger. "high" is what saves used before the choice existed. "auto" instead aims for the
# original's bitrate (see target_bitrate), and falls back to "high" when that is unknown.
QUALITIES: dict[str, tuple[int, int, int]] = {
    "max": (15, 17, 18),
    "high": (18, 20, 21),
    "medium": (22, 24, 25),
    "low": (26, 28, 29),
}
MIN_BITRATE = 300_000  # bits/s: the floor for "auto", so a tiny crop of a small video still looks fine

# strength -> (vidstabdetect shakiness, vidstabtransform smoothing in frames).
# Plan's starting values, kept after measuring 720p previews of a 13 s handheld
# Canon EOS 100D clip: high-frequency jitter 0.99 px/frame unstabilized ->
# 0.39 / 0.34 / 0.33, peak motion 15.7 -> 5.1 / 4.1 / 3.2 px/frame, static
# optzoom 1.7 / 2.7 / 4.5 %. Not yet judged by eye.
STRENGTHS: dict[str, tuple[int, int]] = {
    "gentle": (4, 10),
    "normal": (6, 20),
    "strong": (8, 40),
}

TONEMAP = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
           "tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p")
UNSHARP = "unsharp=5:5:0.8:3:3:0.4"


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
    color_range: str | None = None  # "tv" (limited) or "pc" (full)
    video_bitrate: int | None = None  # bits/s of the video stream, if known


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
        video_bitrate=_video_bitrate(data, video, streams, duration),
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
        color_range=video.get("color_range")
        or ("pc" if str(video.get("pix_fmt", "")).startswith("yuvj") else None),
    )


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _video_bitrate(data: dict, video: dict, streams: list[dict], duration: float) -> int | None:
    """The video stream's bitrate; from the whole file less its audio when not stated."""
    rate = _int(video.get("bit_rate"))
    if rate > 0:
        return rate
    fmt = data.get("format", {})
    total = _int(fmt.get("bit_rate"))
    if not total and duration > 0:
        total = int(_int(fmt.get("size")) * 8 / duration)
    audio = sum(_int(s.get("bit_rate")) or 128_000 for s in streams if s.get("codec_type") == "audio")
    return total - audio if total - audio > 0 else None


@dataclass(frozen=True)
class Edit:
    start: float  # seconds from the first displayed frame
    end: float
    crop: tuple[float, float, float, float] | None  # x0, y0, x1, y1 from the centre
    strength: Strength
    quality: Quality = "high"


def _even(value: float) -> int:
    return int(value) // 2 * 2


def crop_box(info: MediaInfo, crop: tuple[float, float, float, float] | None) -> tuple[int, int, int, int]:
    """(width, height, x, y) of the crop in pixels, all even."""
    x0, y0, x1, y1 = (min(max(v, -0.5), 0.5) for v in crop or (-0.5, -0.5, 0.5, 0.5))
    w = max(2, min(_even((x1 - x0) * info.width), _even(info.width)))
    h = max(2, min(_even((y1 - y0) * info.height), _even(info.height)))
    x = min(_even((0.5 + x0) * info.width), _even(info.width - w))
    y = min(_even((0.5 + y0) * info.height), _even(info.height - h))
    return w, h, x, y


def crop_filter(info: MediaInfo, crop: tuple[float, float, float, float]) -> str:
    return "crop={}:{}:{}:{}".format(*crop_box(info, crop))


def target_bitrate(info: MediaInfo, edit: Edit) -> int | None:
    """For "auto" quality: the original's video bitrate, scaled down by the crop.

    Keeping the bitrate keeps the size per second of video, so a trimmed clip is as much smaller
    as it is shorter, and a cropped one as much smaller as it has fewer pixels.
    """
    if edit.quality != "auto" or not info.video_bitrate:
        return None
    w, h, _, _ = crop_box(info, edit.crop)
    return max(MIN_BITRATE, round(info.video_bitrate * w * h / (info.width * info.height)))


def _preview_size(info: MediaInfo) -> MediaInfo:
    """`info` with the displayed size the preview is scaled to."""
    height = _even(min(info.height, PREVIEW_HEIGHT))
    width = max(2, round(info.width * height / info.height / 2) * 2)
    return replace(info, width=width, height=height)


def _filters(info: MediaInfo, edit: Edit, preview: bool, detect: bool) -> str:
    """The video filter chain for the motion-analysis pass or the encoding pass."""
    chain = []
    if info.color_range == "pc" and not detect:
        chain.append("scale=in_range=full:out_range=tv")
    stabilize = edit.strength != "off"
    if preview and stabilize:
        # scale first so the motion data is in the pixel units it is applied to
        info = _preview_size(info)
        chain.append(f"scale={info.width}:{info.height}")
    if stabilize:
        shakiness, smoothing = STRENGTHS[edit.strength]
        if detect:
            chain.append(f"vidstabdetect=shakiness={shakiness}:accuracy=15:result=motion.trf")
            return ",".join(chain)
        if preview and info.hdr:
            chain.append(TONEMAP)  # vidstab is 8-bit only; tone-map before it
        chain.append(f"vidstabtransform=input=motion.trf:smoothing={smoothing}"
                     f":optzoom=1:interpol=bicubic,{UNSHARP}")
    chain.append(crop_filter(info, edit.crop or (-0.5, -0.5, 0.5, 0.5)))
    if preview:
        if not stabilize:
            chain.append(f"scale=-2:'min(ih,{PREVIEW_HEIGHT})'")
            if info.hdr:
                chain.append(TONEMAP)
        chain.append("format=yuv420p")
    else:
        chain.append("format=yuv420p10le" if info.hdr else "format=yuv420p")
    return ",".join(chain)


def _nvenc_works(codec: str, pix_fmt: str) -> bool:
    """Whether ffmpeg can encode a few frames with `codec` here (needs the GPU and its driver)."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
             "-i", "color=c=gray:s=256x256:r=30:d=0.2", "-pix_fmt", pix_fmt,
             "-c:v", codec, "-f", "null", "-"],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("Could not test %s: %s", codec, exc)
        return False
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines()  # the first line says why, e.g. no libcuda
        log.warning("%s is not usable: %s", codec, lines[0] if lines else result.returncode)
    return result.returncode == 0


@functools.cache
def encoders() -> dict[str, str]:
    """The encoder for SDR video ("sdr") and for HDR video ("hdr"), checked once."""
    chosen = {"sdr": "libx264", "hdr": "libx265"}
    if ENCODER == "nvenc":
        if _nvenc_works("h264_nvenc", "yuv420p"):
            chosen["sdr"] = "h264_nvenc"
        # 10-bit HEVC needs a Pascal (GTX 10xx) or newer GPU
        if _nvenc_works("hevc_nvenc", "p010le"):
            chosen["hdr"] = "hevc_nvenc"
    elif ENCODER != "cpu":
        log.warning("Unknown VIDEO_ENCODER %r, using the CPU", ENCODER)
    log.info("Video encoders: %s for SDR, %s for HDR", chosen["sdr"], chosen["hdr"])
    return chosen


def _color_args(info: MediaInfo) -> list[str]:
    args = []
    for flag, value in (("-color_primaries", info.color_primaries),
                        ("-color_trc", info.color_transfer),
                        ("-colorspace", info.color_space)):
        if value:
            args += [flag, value]
    return args


def _rate_args(codec: str, quality: Quality, bitrate: int | None) -> list[str]:
    """Rate control: an average bitrate for "auto", otherwise the preset's constant quality."""
    if bitrate:
        rate = ["-b:v", str(bitrate), "-maxrate", str(2 * bitrate), "-bufsize", str(2 * bitrate)]
        return ["-rc", "vbr", *rate] if codec.endswith("_nvenc") else rate
    x264, x265, cq = QUALITIES.get(quality, QUALITIES["high"])
    if codec == "libx264":
        return ["-crf", str(x264)]
    if codec == "libx265":
        return ["-crf", str(x265)]
    return ["-rc", "vbr", "-cq", str(cq), "-b:v", "0"]


def _encoder(info: MediaInfo, preview: bool, gpu: bool = True,
             quality: Quality = "high", bitrate: int | None = None) -> list[str]:
    chosen = encoders() if gpu else {"sdr": "libx264", "hdr": "libx265"}
    if preview:  # quick and small, whatever the quality chosen for saving
        if chosen["sdr"] == "h264_nvenc":
            return ["-c:v", "h264_nvenc", "-preset", "p1", "-cq", "28", "-rc", "vbr", "-b:v", "0",
                    "-profile:v", "high", "-pix_fmt", "yuv420p", "-color_range", "tv"]
        return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
                "-pix_fmt", "yuv420p", "-color_range", "tv"]
    codec = chosen["hdr" if info.hdr else "sdr"]
    rate = _rate_args(codec, quality, bitrate)
    if codec == "h264_nvenc":
        return ["-c:v", codec, "-preset", "p6", "-tune", "hq", *rate,
                "-profile:v", "high", "-pix_fmt", "yuv420p", "-color_range", "tv"]
    if codec == "libx264":
        return ["-c:v", codec, "-preset", "medium", *rate, "-pix_fmt", "yuv420p", "-color_range", "tv"]
    if codec == "hevc_nvenc":
        return ["-c:v", codec, "-preset", "p6", "-tune", "hq", *rate, "-profile:v", "main10",
                "-pix_fmt", "p010le", "-color_range", "tv", "-tag:v", "hvc1", *_color_args(info)]
    args = ["-c:v", codec, "-preset", "medium", *rate,
            "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1", *_color_args(info)]
    params = ["log-level=error"]
    for param, value in (("colorprim", info.color_primaries),
                         ("transfer", info.color_transfer),
                         ("colormatrix", info.color_space)):
        if value:
            params.append(f"{param}={value}")
    return args + ["-x265-params", ":".join(params)]


async def _run_ffmpeg(args: list[str], cwd: Path, duration: float, phase: str,
                      on_progress: Callable[[str, float], None],
                      cancel: asyncio.Event | None) -> None:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args,
        "-progress", "pipe:1", "-nostats",
        cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stderr: collections.deque[str] = collections.deque(maxlen=20)

    async def read_stderr() -> None:
        async for line in proc.stderr:
            stderr.append(line.decode(errors="replace").rstrip())

    async def kill_on_cancel() -> None:
        await cancel.wait()
        with contextlib.suppress(ProcessLookupError):
            proc.kill()

    tasks = [asyncio.create_task(read_stderr())]
    if cancel is not None:
        tasks.append(asyncio.create_task(kill_on_cancel()))
    try:
        on_progress(phase, 0.0)
        async for raw in proc.stdout:
            key, _, value = raw.decode(errors="replace").strip().partition("=")
            if key == "out_time_us" and value.isdigit() and duration > 0:
                on_progress(phase, min(int(value) / 1e6 / duration, 1.0))
            elif key == "progress" and value == "end":
                on_progress(phase, 1.0)
        await proc.wait()
        await tasks[0]
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
        for task in tasks:
            task.cancel()
    if cancel is not None and cancel.is_set():
        raise asyncio.CancelledError
    if proc.returncode != 0:
        raise VideoError(stderr[-1] if stderr else f"ffmpeg failed ({proc.returncode})")


async def render(src: Path, info: MediaInfo, edit: Edit, out: Path, *, preview: bool,
                 work: Path, on_progress: Callable[[str, float], None],
                 cancel: asyncio.Event | None = None, used: dict | None = None) -> MediaInfo:
    """Trim, stabilize, crop and encode `src` into `out`; returns `probe(out)`.

    `used`, if given, is filled with the encoder and its rate setting: "crf", "cq" or
    "targetBitrate" (bits/s).
    """
    src, out, work = src.resolve(), out.resolve(), work.resolve()
    duration = edit.end - edit.start
    # ffmpeg runs in `work`, so the motion file needs no escaping inside the filter
    seek = ["-ss", f"{edit.start:.6f}", "-t", f"{duration:.6f}", "-i", str(src)]
    try:
        if edit.strength != "off":
            await _run_ffmpeg(
                [*seek, "-map", "0:v:0", "-vf", _filters(info, edit, preview, detect=True),
                 "-f", "null", "-"],
                work, duration, "analysing motion", on_progress, cancel)

        bitrate = None if preview else target_bitrate(info, edit)

        def encoder(gpu: bool) -> list[str]:
            return _encoder(info, preview, gpu, edit.quality, bitrate)

        async def encode(gpu: bool) -> None:
            args = encoder(gpu)
            if used is not None:
                used.clear()
                used["encoder"] = args[1]
                for flag, name in (("-crf", "crf"), ("-cq", "cq")):
                    if flag in args:
                        used[name] = int(args[args.index(flag) + 1])
                if bitrate:
                    used["targetBitrate"] = bitrate
            await _run_ffmpeg(
                [*seek, "-map", "0:v:0", "-map", "0:a:0?",
                 "-vf", _filters(info, edit, preview, detect=False),
                 *args, "-c:a", "aac", "-b:a", "192k",
                 "-map_metadata", "0", "-movflags", "+faststart+use_metadata_tags",
                 "-f", "mp4", str(out)],
                work, duration, "encoding", on_progress, cancel)

        try:
            await encode(gpu=True)
        except VideoError as exc:
            if encoder(gpu=True) == encoder(gpu=False):
                raise
            # e.g. the GPU is busy with other encodes, or its driver was updated under us
            log.warning("GPU encoding failed (%s), encoding on the CPU instead", exc)
            await encode(gpu=False)
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    return await asyncio.to_thread(probe, out)
