import json
import subprocess
from pathlib import Path

import pytest


def _ffmpeg(*args: str) -> None:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", *args],
        check=True,
        capture_output=True,
    )


def ffprobe_stream(path: Path) -> dict:
    """The first video stream of `path` as ffprobe reports it."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams",
         "-print_format", "json", str(path)],
        check=True, capture_output=True, text=True,
    )
    return json.loads(result.stdout)["streams"][0]


def luma_average(path: Path) -> float:
    """Average luma (0-255) of the first frame of `path`."""
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(path), "-frames:v", "1",
         "-vf", "signalstats,metadata=print:key=lavfi.signalstats.YAVG", "-f", "null", "-"],
        check=True, capture_output=True, text=True,
    )
    return float(result.stderr.split("lavfi.signalstats.YAVG=")[1].split()[0])


@pytest.fixture(scope="session")
def clip_sdr(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("clips") / "sdr.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=3",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
        str(out),
    )
    return out


@pytest.fixture(scope="session")
def clip_noaudio(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("clips") / "noaudio.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=3",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        str(out),
    )
    return out


@pytest.fixture(scope="session")
def clip_rotated(tmp_path_factory, clip_sdr) -> Path:
    out = tmp_path_factory.mktemp("clips") / "rotated.mp4"
    _ffmpeg("-display_rotation", "90", "-i", str(clip_sdr), "-c", "copy", str(out))
    return out


@pytest.fixture(scope="session")
def clip_hdr(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("clips") / "hdr.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=2",
        # Recent ffmpeg takes primaries/transfer from frame properties, so tag them
        # with setparams as well as the encoder flags.
        "-vf", "format=yuv420p10le,setparams=color_primaries=bt2020"
               ":color_trc=arib-std-b67:colorspace=bt2020nc",
        "-c:v", "libx265",
        "-color_primaries", "bt2020", "-color_trc", "arib-std-b67",
        "-colorspace", "bt2020nc",
        str(out),
    )
    return out


@pytest.fixture(scope="session")
def clip_shaky(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("clips") / "shaky.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=720x440:rate=30:duration=3",
        "-vf", "crop=640:360:'40+sin(t*13)*8':'40+sin(t*17)*8'",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        str(out),
    )
    return out


@pytest.fixture(scope="session")
def clip_fullrange(tmp_path_factory) -> Path:
    """Black frames in full-range (yuvj420p) H.264, like the Canon EOS 100D records."""
    out = tmp_path_factory.mktemp("clips") / "fullrange.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "color=c=black:size=320x180:rate=30:duration=1",
        "-c:v", "libx264", "-pix_fmt", "yuvj420p",
        str(out),
    )
    return out
