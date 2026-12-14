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


# --------------------------------------------------------------------------- mock Immich

import re as _re

import httpx

VIDEO_ID = "11111111-1111-4111-8111-111111111111"
LONG_VIDEO_ID = "22222222-2222-4222-8222-222222222222"
IMAGE_ID = "33333333-3333-4333-8333-333333333333"
USER_ID = "99999999-9999-4999-8999-999999999999"
GOOD_KEY = "good-key"


class _Stream(httpx.AsyncByteStream):
    """Like a real network body: read once, in chunks (what client.send(stream=True) gives)."""

    def __init__(self, data: bytes, on_close=None):
        self.data = data
        self.on_close = on_close

    async def __aiter__(self):
        for i in range(0, len(self.data), 4096):
            yield self.data[i:i + 4096]

    async def aclose(self):
        if self.on_close:
            self.on_close()


class ImmichMock:
    def __init__(self, clip: bytes):
        self.clip = clip
        self.assets: dict[str, dict] = {}
        self.uploads: list[dict] = []
        self.calls: list[tuple[str, str]] = []
        self.requests: list[tuple[str, str, object]] = []  # (method, path, JSON body or None)
        self.bad_keys: dict[str, int] = {}  # key -> status to answer with
        self.headers: dict[str, httpx.Headers] = {}  # path -> headers of the last request to it
        self.closed: list[str] = []  # paths whose streamed bodies were closed
        self.send_length = True  # Content-Length on downloads, like Immich
        self.albums: list[dict] = []  # what GET /albums answers
        self.albums_status = 200  # e.g. 403 for a key without album.read
        self.add_asset(VIDEO_ID, "VIDEO", duration="0:00:31.500000", name="MVI_0001.MOV")
        self.add_asset(LONG_VIDEO_ID, "VIDEO", duration="0:11:40.000000", name="long.mp4")
        self.add_asset(IMAGE_ID, "IMAGE", duration="0:00:00.00000", name="IMG_0001.JPG")

    def add_asset(self, asset_id, type_, *, duration="0:00:01.000000", name="a.mov", owner=USER_ID):
        self.assets[asset_id] = {
            "id": asset_id, "type": type_, "ownerId": owner, "originalFileName": name,
            "duration": duration, "fileCreatedAt": "2024-01-01T00:00:00.000Z",
            "fileModifiedAt": "2024-01-01T00:00:00.000Z",
            "exifInfo": {"fileSizeInByte": len(self.clip)},
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api")
        self.calls.append((request.method, path))
        try:
            body = json.loads(request.content) if request.content else None
        except ValueError:
            body = None
        self.requests.append((request.method, path, body))
        self.headers[path] = request.headers
        key = request.headers.get("x-api-key")
        if key in self.bad_keys:
            return httpx.Response(self.bad_keys[key], json={"message": "nope"})
        if request.method == "POST" and path == "/assets":
            self.uploads.append({"body": request.content, "headers": dict(request.headers)})
            return httpx.Response(201, json={"id": f"new-{len(self.uploads)}", "status": "created"})
        if path == "/users/me":
            return httpx.Response(200, json={"id": USER_ID, "name": "T", "email": "t@example.com"})
        m = _re.fullmatch(r"/assets/([^/]+)(?:/(original|video/playback))?", path)
        if m and request.method == "GET":
            asset = self.assets.get(m[1])
            if asset is None:
                return httpx.Response(404, json={"message": "Not found"})
            if m[2] is None:
                return httpx.Response(200, json=asset)
            data = self.clip
            close = lambda: self.closed.append(path)  # noqa: E731
            rng = _re.fullmatch(r"bytes=(\d+)-(\d*)", request.headers.get("range", ""))
            if m[2] == "video/playback" and rng:
                a = int(rng[1])
                b = min(int(rng[2]) if rng[2] else len(data) - 1, len(data) - 1)
                return httpx.Response(206, stream=_Stream(data[a:b + 1], close), headers={
                    "Content-Type": "video/mp4", "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes {a}-{b}/{len(data)}"})
            headers = {"Content-Type": "video/mp4", "Accept-Ranges": "bytes"}
            if self.send_length:
                headers["Content-Length"] = str(len(data))
            return httpx.Response(200, stream=_Stream(data, close), headers=headers)
        if path == "/albums":
            if self.albums_status != 200:
                return httpx.Response(self.albums_status, json={"message": "Missing permission"})
            return httpx.Response(200, json=self.albums)
        return httpx.Response(200, json={})  # copy, tags, stacks, album adds: recorded in .calls


@pytest.fixture
def immich_mock(monkeypatch, clip_sdr):
    from app import main

    mock = ImmichMock(clip_sdr.read_bytes())
    monkeypatch.setattr(main, "client", httpx.AsyncClient(
        transport=httpx.MockTransport(mock.handle), base_url="http://immich.test/api"))
    return mock


@pytest.fixture
def api(immich_mock, tmp_path, monkeypatch):
    from app import main

    monkeypatch.setattr(main, "WORK_DIR", tmp_path)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t")
