"""immich-straighten: straighten photos by any angle, with a live preview.

The browser sends the user's own Immich API key with every request
(header X-Immich-Key); this service never writes it to disk (video playback and
video jobs hold it in memory for a while, see app.jobs.Tokens). On save it:
  1. downloads the full-resolution original from Immich,
  2. rotates it by the chosen angle and crops away the empty corners
     (or to the user's own crop, which must stay inside the rotated photo),
     or, for keystone correction, stretches a chosen quadrilateral to a rectangle,
  3. uploads the result as a new photo (EXIF kept, orientation reset),
  4. copies albums, shared links, favourite and sidecar from the original,
  5. copies tags,
  6. stacks the original under the new photo.
Someone else's photo (partner sharing, shared albums) can be edited too: the copy goes to the
user's own library with its date, place and description, and is added to the albums containing
the original that the user may add to (own albums, shared albums as editor). Steps 4-6 are skipped.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import math
import os
import re
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import json

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, Field, model_validator

from app.jobs import Job, JobManager, Tokens, key_hash
from app.video import Edit, VideoError, encoders, probe, render

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:  # HEIC support is optional
    pass

log = logging.getLogger("immich-straighten")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))

IMMICH_URL = os.environ.get("IMMICH_URL", "http://immich-server:2283").rstrip("/")
IMMICH_PUBLIC_URL = os.environ.get("IMMICH_PUBLIC_URL", IMMICH_URL).rstrip("/")
# Where this app is reached from the browser, e.g. https://straighten.example.com.
# Needed by the hotkey script, which runs inside Immich's pages and opens this address.
STRAIGHTEN_PUBLIC_URL = os.environ.get("STRAIGHTEN_PUBLIC_URL", "").rstrip("/")
HOTKEY = os.environ.get("HOTKEY", "Shift+E")
FILENAME_SUFFIX = os.environ.get("FILENAME_SUFFIX", "-straightened")
WORK_DIR = Path(os.environ.get("WORK_DIR", "/work"))
MAX_VIDEO_SECONDS = float(os.environ.get("MAX_VIDEO_SECONDS", "600"))
VIDEO_FILENAME_SUFFIX = os.environ.get("VIDEO_FILENAME_SUFFIX", "-edited")
VIDEO_IDLE_SECONDS = float(os.environ.get("VIDEO_IDLE_SECONDS", "1800"))
Image.MAX_IMAGE_PIXELS = int(os.environ.get("MAX_IMAGE_PIXELS", "400000000"))

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
STATIC_DIR = Path(__file__).parent / "static"

# The page is served from memory, so the hash in its Content-Security-Policy always matches
# the inline script actually sent. Only that script may run; anything injected is blocked.
INDEX_HTML = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
_inline_script = re.search(r"<script>(.*?)</script>", INDEX_HTML, re.S).group(1)
_script_hash = base64.b64encode(hashlib.sha256(_inline_script.encode("utf-8")).digest()).decode()
PAGE_CSP = "; ".join([
    "default-src 'none'",
    f"script-src 'sha256-{_script_hash}'",   # only the page's own script
    "style-src 'unsafe-inline'",             # its <style> block and style="" attributes
    "img-src 'self' blob:",                  # the preview is shown from a blob: URL
    "media-src 'self' blob:",                # video playback through this server's proxy
    "connect-src 'self'",                    # fetch() to this server only
    "frame-ancestors 'none'",                # can't be framed by other sites (clickjacking)
    "base-uri 'none'",
    "form-action 'none'",
])

# Quality chosen in the editor -> JPEG quality. "auto" instead looks for the quality that makes
# the saved photo about as big as the original, per pixel (see encode_jpeg).
JPEG_QUALITIES = {"max": 98, "high": 95, "medium": 90, "low": 80}
AUTO_JPEG_RANGE = (60, 98)
QualityName = Literal["auto", "max", "high", "medium", "low"]

ORIENTATION = 0x0112
EXIF_IFD = 0x8769
PIXEL_X = 0xA002
PIXEL_Y = 0xA003

jobs: JobManager | None = None
NO_WORK_DIR = "Video editing needs a writable work volume (see the README)"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global jobs
    manager = JobManager(WORK_DIR, idle_seconds=VIDEO_IDLE_SECONDS)
    try:
        await manager.start()
    except OSError as e:  # PermissionError included
        # Photo editing doesn't need the work folder, so keep serving it.
        log.error("Video editing disabled: work folder %s is not writable (%s). "
                  "Mount a writable volume there, see the README.", WORK_DIR, e.strerror or e)
        manager = None
    if manager is not None:
        await asyncio.to_thread(encoders)  # check the GPU once, and log what is used
    jobs = manager
    try:
        yield
    finally:
        if manager is not None:
            await manager.stop()
        jobs = None


app = FastAPI(title="immich-straighten", docs_url=None, redoc_url=None, lifespan=lifespan)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if response.headers.get("content-type", "").startswith("text/html"):
        response.headers["Content-Security-Policy"] = PAGE_CSP
        response.headers["X-Frame-Options"] = "DENY"
    return response

client = httpx.AsyncClient(base_url=f"{IMMICH_URL}/api", timeout=httpx.Timeout(300, connect=10))
tokens = Tokens()


# --------------------------------------------------------------------------- Immich helpers


def _check_id(asset_id: str) -> str:
    if not UUID_RE.match(asset_id):
        raise HTTPException(400, "Not a valid photo ID")
    return asset_id


def _headers(key: str | None) -> dict[str, str]:
    if not key:
        raise HTTPException(401, "No Immich API key given")
    return {"x-api-key": key}


def _unreachable(e: httpx.HTTPError) -> HTTPException:
    # Details (including the internal address) go to the log, not to the browser.
    log.error("Could not reach Immich at %s: %r", IMMICH_URL, e)
    return HTTPException(502, "Could not reach Immich. The server log has the details.")


def _raise_for_status(method: str, path: str, r: httpx.Response) -> None:
    """Turn an Immich error answer into an HTTPException (the body must have been read)."""
    if r.status_code >= 400:
        status = r.status_code if r.status_code in (400, 401, 403, 404) else 502
        try:
            msg = r.json().get("message", r.text)
        except ValueError:
            msg = r.text
        if isinstance(msg, list):
            msg = "; ".join(map(str, msg))
        raise HTTPException(status, f"Immich {method} {path} failed ({r.status_code}): {str(msg)[:300]}")


async def immich(method: str, path: str, key: str | None, **kwargs) -> httpx.Response:
    try:
        r = await client.request(method, path, headers=_headers(key), **kwargs)
    except httpx.HTTPError as e:
        raise _unreachable(e) from e
    _raise_for_status(method, path, r)
    return r


# --------------------------------------------------------------------------- image processing


def crop_scale(w: int, h: int, degrees: float) -> float:
    """How much a w x h frame must shrink to fit inside the image rotated by `degrees`.

    Keeps the original aspect ratio, like Google Photos' straighten tool.
    """
    t = math.radians(abs(degrees))
    c, s = math.cos(t), math.sin(t)
    return max(c + (h / w) * s, c + (w / h) * s)


def split_angle(angle: float) -> tuple[int, float]:
    """Split a clockwise angle into quarter turns (0-3) and a fine angle in [-45, 45]."""
    quarters = round(angle / 90)
    fine = angle - quarters * 90
    return quarters % 4, fine


class CropError(Exception):
    """The requested crop doesn't fit inside the rotated photo."""


Crop = tuple[float, float, float, float]


def custom_crop_box(w: int, h: int, rw: int, rh: int, fine: float, crop: Crop) -> tuple[int, int, int, int]:
    """Pixel box in the rotated image (rw x rh) for a crop given relative to the unrotated frame.

    `crop` is (x0, y0, x1, y1): offsets from the image centre in fractions of the frame's
    width (x) and height (y), the same numbers the editor uses. The preview can have a very
    slightly different aspect ratio than the original, so a crop that touches the photo's edge
    is shrunk towards the centre until it fits instead of being rejected.
    """
    t = math.radians(fine)
    c, s = math.cos(t), math.sin(t)
    x0, y0, x1, y1 = crop[0] * w, crop[1] * h, crop[2] * w, crop[3] * h

    def inside(f: float) -> bool:
        for X in (x0 * f, x1 * f):
            for Y in (y0 * f, y1 * f):
                # undo the clockwise rotation and check against the unrotated photo
                u, v = X * c + Y * s, -X * s + Y * c
                if abs(u) > w / 2 + 0.5 or abs(v) > h / 2 + 0.5:
                    return False
        return True

    f = 1.0
    if not inside(1.0):
        lo, hi = 0.0, 1.0
        for _ in range(40):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if inside(mid) else (lo, mid)
        if lo < 0.9:
            raise CropError("The crop goes outside the photo")
        f = lo

    inset = 1 if abs(fine) > 1e-4 else 0  # keep interpolated edge pixels out
    left = max(0, math.ceil(rw / 2 + x0 * f) + inset)
    top = max(0, math.ceil(rh / 2 + y0 * f) + inset)
    right = min(rw, math.floor(rw / 2 + x1 * f) - inset)
    bottom = min(rh, math.floor(rh / 2 + y1 * f) - inset)
    if right - left < 1 or bottom - top < 1:
        raise CropError("The crop is too small")
    return left, top, right, bottom


Keystone = tuple[list[tuple[float, float]], float]


def solve_linear(a: list[list[float]], b: list[float]) -> list[float]:
    """Solve a x = b by Gaussian elimination with partial pivoting (small systems only)."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[pivot][col]) < 1e-12:
            raise CropError("The perspective corners don't form a usable shape")
        m[col], m[pivot] = m[pivot], m[col]
        for r in range(n):
            if r != col:
                f = m[r][col] / m[col][col]
                for c in range(col, n + 1):
                    m[r][c] -= f * m[col][c]
    return [m[i][n] / m[i][i] for i in range(n)]


def perspective_coeffs(size: tuple[float, float], quad: list[tuple[float, float]]) -> list[float]:
    """Coefficients for Image.transform(PERSPECTIVE) mapping an output rectangle of `size`
    onto `quad` (TL, TR, BR, BL) in the source image."""
    w, h = size
    rect = [(0, 0), (w, 0), (w, h), (0, h)]
    a, b = [], []
    for (x, y), (sx, sy) in zip(rect, quad):
        a.append([x, y, 1, 0, 0, 0, -x * sx, -y * sx]); b.append(sx)
        a.append([0, 0, 0, x, y, 1, -x * sy, -y * sy]); b.append(sy)
    return solve_linear(a, b)


def keystone_image(img: Image.Image, points: list[tuple[float, float]], aspect: float) -> Image.Image:
    """Stretch the quadrilateral `points` (fractions of the image, TL, TR, BR, BL) to a
    rectangle with width / height = `aspect`, without losing resolution along either side."""
    w, h = img.size
    quad = [(x * w, y * h) for x, y in points]
    d = math.dist
    est_w = max(d(quad[0], quad[1]), d(quad[3], quad[2]))
    est_h = max(d(quad[0], quad[3]), d(quad[1], quad[2]))
    out_w = max(est_w, est_h * aspect)
    out_h = out_w / aspect
    limit = 2 * max(w, h)  # don't blow up a tiny selection into a huge file
    if max(out_w, out_h) > limit:
        k = limit / max(out_w, out_h)
        out_w, out_h = out_w * k, out_h * k
    size = (max(1, round(out_w)), max(1, round(out_h)))
    if img.mode not in ("L", "RGB", "RGBA"):
        img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
    coeffs = perspective_coeffs(size, quad)
    return img.transform(size, Image.Transform.PERSPECTIVE, coeffs, resample=Image.Resampling.BICUBIC)


def _jpeg(img: Image.Image, quality: int, optimize: bool, save_kwargs: dict) -> bytes:
    out = io.BytesIO()
    img.save(out, "JPEG", quality=quality, subsampling=0, optimize=optimize, **save_kwargs)
    return out.getvalue()


def encode_jpeg(img: Image.Image, quality: QualityName, target: int, save_kwargs: dict) -> tuple[bytes, int]:
    """Encode as JPEG; returns (bytes, quality used).

    With "auto", the highest quality whose file is no bigger than `target` bytes is found by
    bisection (on quick, unoptimised encodes), down to the bottom of AUTO_JPEG_RANGE.
    """
    if quality != "auto":
        q = JPEG_QUALITIES.get(quality, JPEG_QUALITIES["high"])
        return _jpeg(img, q, True, save_kwargs), q
    lo, hi = AUTO_JPEG_RANGE
    best = lo
    while lo <= hi:
        q = (lo + hi) // 2
        if len(_jpeg(img, q, False, save_kwargs)) <= target:
            best, lo = q, q + 1
        else:
            hi = q - 1
    return _jpeg(img, best, True, save_kwargs), best


def straighten_image(pixels: bytes, exif_source: bytes | None, angle: float,
                     crop: Crop | None = None, keystone: Keystone | None = None,
                     quality: QualityName = "high",
                     ) -> tuple[bytes, str, str, tuple[int, int], int | None]:
    """Rotate clockwise by `angle` degrees, then crop.

    Without `crop`, crops to the largest same-aspect rectangle; with it, to that rectangle
    (see custom_crop_box). With `keystone`, the photo is only turned by whole quarter turns
    and then the keystone quadrilateral is stretched to a rectangle (see keystone_image).

    `quality` picks the JPEG quality; "auto" matches the size of `pixels` per pixel, so a
    cropped photo is as much smaller as it has fewer pixels.

    Returns (encoded bytes, file extension, mime type, (width, height), JPEG quality used or
    None for PNG).
    """
    img = Image.open(io.BytesIO(pixels))
    src_format = img.format
    icc = img.info.get("icc_profile")

    exif = None
    for source in (exif_source, pixels):
        if not source:
            continue
        try:
            candidate = Image.open(io.BytesIO(source)).getexif()
        except (UnidentifiedImageError, OSError):
            continue
        if len(candidate):
            exif = candidate
            break

    img = ImageOps.exif_transpose(img)  # bake in camera orientation first
    src_pixels = img.width * img.height

    quarters, fine = split_angle(angle)
    # Pillow's ROTATE_90 is counter-clockwise; our angles are clockwise.
    transpose = {1: Image.Transpose.ROTATE_270, 2: Image.Transpose.ROTATE_180, 3: Image.Transpose.ROTATE_90}
    if quarters:
        img = img.transpose(transpose[quarters])

    if keystone is not None:
        img = keystone_image(img, *keystone)
        fine = 0.0
        crop = None

    w, h = img.size
    rotate = abs(fine) > 1e-4
    rotated = img
    if rotate:
        if img.mode not in ("L", "RGB", "RGBA"):
            img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
        rotated = img.rotate(-fine, resample=Image.Resampling.BICUBIC, expand=True)
    rw, rh = rotated.size

    if crop is not None:
        img = rotated.crop(custom_crop_box(w, h, rw, rh, fine if rotate else 0.0, crop))
    elif rotate:
        scale = crop_scale(w, h, fine)
        # 1px inset each side so no interpolated edge pixels sneak in
        cw = max(1, math.floor(w / scale) - 2)
        ch = max(1, math.floor(h / scale) - 2)
        left, top = (rw - cw) // 2, (rh - ch) // 2
        img = rotated.crop((left, top, left + cw, top + ch))

    save_kwargs: dict = {}
    if icc:
        save_kwargs["icc_profile"] = icc
    if exif is not None:
        exif[ORIENTATION] = 1
        exif_ifd = exif.get_ifd(EXIF_IFD)
        if exif_ifd:
            exif_ifd[PIXEL_X] = img.width
            exif_ifd[PIXEL_Y] = img.height
        save_kwargs["exif"] = exif.tobytes()

    if src_format == "PNG":
        out = io.BytesIO()
        img.save(out, "PNG", optimize=False, **save_kwargs)
        return out.getvalue(), ".png", "image/png", img.size, None
    if img.mode not in ("RGB", "L", "CMYK"):
        img = img.convert("RGB")
    target = round(len(pixels) * img.width * img.height / max(1, src_pixels))
    data, used = encode_jpeg(img, quality, target, save_kwargs)
    if quality == "auto":
        log.info("Auto JPEG quality %d: %d bytes for a target of %d", used, len(data), target)
    return data, ".jpg", "image/jpeg", img.size, used


# --------------------------------------------------------------------------- routes


@app.get("/", include_in_schema=False)
async def index():
    return Response(INDEX_HTML, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/healthz", include_in_schema=False)
async def healthz():
    return {"ok": True}


@app.get("/api/config")
async def config():
    return {"immichUrl": IMMICH_PUBLIC_URL, "hotkey": HOTKEY}


# --------------------------------------------------------------------------- hotkey for Immich's own pages

MODIFIERS = {"shift", "ctrl", "alt", "meta"}


def parse_hotkey(spec: str) -> dict:
    """'Shift+E' -> {'key': 'e', 'shift': True, 'ctrl': False, 'alt': False, 'meta': False}."""
    parts = [p.strip() for p in spec.split("+") if p.strip()]
    if not parts:
        raise ValueError("HOTKEY is empty")
    *mods, key = parts
    mods = {m.lower().replace("control", "ctrl").replace("cmd", "meta") for m in mods}
    unknown = mods - MODIFIERS
    if unknown:
        raise ValueError(f"Unknown modifier(s) in HOTKEY: {', '.join(sorted(unknown))}")
    key = key.lower()
    # Match letters and digits by physical key, so Alt/Option combos (Alt+S gives "ß" on a Mac) still work
    code = f"Key{key.upper()}" if len(key) == 1 and "a" <= key <= "z" else f"Digit{key}" if key.isdigit() and len(key) == 1 else None
    return {"key": key, "code": code, **{m: m in mods for m in sorted(MODIFIERS)}}


HOTKEY_JS = """\
// immich-straighten hotkey: added to Immich's pages by a Traefik rewrite.
// Press %(label)s while viewing a photo to open it in the straighten editor.
(() => {
  if (window.__immichStraighten) return;
  window.__immichStraighten = true;
  const TARGET = %(target)s;
  const HOTKEY = %(hotkey)s;
  const PHOTO = /\\/photos\\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/i;
  window.addEventListener('keydown', (e) => {
    if (e.repeat || e.isComposing) return;
    if (HOTKEY.code ? e.code !== HOTKEY.code : (e.key || '').toLowerCase() !== HOTKEY.key) return;
    if (e.shiftKey !== HOTKEY.shift || e.ctrlKey !== HOTKEY.ctrl ||
        e.altKey !== HOTKEY.alt || e.metaKey !== HOTKEY.meta) return;
    const t = e.target;
    if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
    const m = location.pathname.match(PHOTO);
    if (!m) return;
    e.preventDefault();
    e.stopPropagation();
    window.open(TARGET + '/?asset=' + m[1].toLowerCase(), '_blank', 'noopener');
  }, true);
})();
"""


@app.get("/_straighten/hotkey.js", include_in_schema=False)
async def hotkey_js():
    try:
        hotkey = parse_hotkey(HOTKEY)
    except ValueError as e:
        msg = f"immich-straighten: {e}; hotkey disabled"
        body = f"console.warn({json.dumps(msg)});"
        return Response(body, media_type="application/javascript")
    if not STRAIGHTEN_PUBLIC_URL:
        body = "console.warn('immich-straighten: STRAIGHTEN_PUBLIC_URL is not set; hotkey disabled');"
        return Response(body, media_type="application/javascript")
    body = HOTKEY_JS % {
        "label": re.sub(r"[^\w+ -]", "", HOTKEY),
        "target": json.dumps(STRAIGHTEN_PUBLIC_URL),
        "hotkey": json.dumps(hotkey),
    }
    return Response(body, media_type="application/javascript",
                    headers={"Cache-Control": "public, max-age=3600"})


@app.get("/api/me")
async def me(x_immich_key: str | None = Header(None)):
    user = (await immich("GET", "/users/me", x_immich_key)).json()
    return {"id": user["id"], "name": user.get("name"), "email": user.get("email")}


def parse_duration(value) -> float | None:
    """Immich's "H:MM:SS.ffffff" duration string in seconds.

    None if missing, unparseable or zero: Immich reports "0:00:00.00000" until its
    metadata job has read the video, so zero means "not known yet".
    """
    if not isinstance(value, str) or "-" in value:
        return None
    try:
        parts = [float(p) for p in value.strip().split(":")]
    except ValueError:
        return None
    if not 1 <= len(parts) <= 3 or any(not math.isfinite(p) or p < 0 for p in parts):
        return None
    seconds = 0.0
    for p in parts:
        seconds = seconds * 60 + p
    return seconds if seconds > 0 else None


@app.get("/api/asset/{asset_id}")
async def asset_info(asset_id: str, x_immich_key: str | None = Header(None)):
    _check_id(asset_id)
    user = (await immich("GET", "/users/me", x_immich_key)).json()
    info = (await immich("GET", f"/assets/{asset_id}", x_immich_key)).json()
    exif = info.get("exifInfo") or {}
    extra: dict = {}
    if info.get("type") == "VIDEO":
        duration = parse_duration(info.get("duration"))
        extra = {"duration": duration,
                 "tooLong": duration is not None and duration > MAX_VIDEO_SECONDS}
    return {
        **extra,
        "id": info["id"],
        "fileName": info.get("originalFileName"),
        "type": info.get("type"),
        "mine": info.get("ownerId") == user["id"],
        "isEdited": info.get("isEdited", False),
        "livePhoto": bool(info.get("livePhotoVideoId")),
        "width": exif.get("exifImageWidth"),
        "height": exif.get("exifImageHeight"),
    }


@app.get("/api/preview/{asset_id}")
async def preview(asset_id: str, x_immich_key: str | None = Header(None)):
    _check_id(asset_id)
    r = await immich(
        "GET", f"/assets/{asset_id}/thumbnail", x_immich_key, params={"size": "preview", "edited": "true"}
    )
    return Response(r.content, media_type=r.headers.get("content-type", "image/jpeg"),
                    headers={"Cache-Control": "private, max-age=300"})


class CropRect(BaseModel):
    """Offsets from the photo's centre, in fractions of the frame (after 90° turns) width/height."""
    x0: float = Field(ge=-1, le=1)
    y0: float = Field(ge=-1, le=1)
    x1: float = Field(ge=-1, le=1)
    y1: float = Field(ge=-1, le=1)

    @model_validator(mode="after")
    def _ordered(self):
        if self.x1 - self.x0 < 1e-3 or self.y1 - self.y0 < 1e-3:
            raise ValueError("crop must have x0 < x1 and y0 < y1")
        return self

    def as_tuple(self) -> Crop:
        return self.x0, self.y0, self.x1, self.y1


class KeystoneRequest(BaseModel):
    """Perspective correction: a quadrilateral that becomes a rectangle."""
    points: list[tuple[float, float]] = Field(
        min_length=4, max_length=4,
        description="Corners TL, TR, BR, BL as fractions of the frame (after 90° turns), from its top-left")
    aspect: float = Field(gt=0.05, lt=20, description="Width / height of the result")

    @model_validator(mode="after")
    def _convex(self):
        if any(not (-1e-3 <= v <= 1 + 1e-3) for p in self.points for v in p):
            raise ValueError("keystone corners must be inside the photo")
        p = self.points
        turns = [(p[(i + 1) % 4][0] - p[i][0]) * (p[(i + 2) % 4][1] - p[(i + 1) % 4][1])
                 - (p[(i + 1) % 4][1] - p[i][1]) * (p[(i + 2) % 4][0] - p[(i + 1) % 4][0]) for i in range(4)]
        if not all(t > 0 for t in turns):
            raise ValueError("keystone corners must form a convex shape, in clockwise order from the top-left")
        return self

    def as_tuple(self) -> Keystone:
        return [(min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0)) for x, y in self.points], self.aspect


class StraightenRequest(BaseModel):
    assetId: str
    angle: float = Field(ge=-360, le=360, description="Clockwise rotation in degrees")
    crop: CropRect | None = Field(None, description="Custom crop; omit for the largest same-aspect crop")
    keystone: KeystoneRequest | None = Field(
        None, description="Perspective correction; replaces the fine angle and the crop (only 90° turns apply)")
    quality: QualityName = Field("high", description="JPEG quality; auto matches the original's size per pixel")
    albums: bool = Field(True, description="Add the copy to the original's albums")


@app.post("/api/straighten")
async def straighten(req: StraightenRequest, x_immich_key: str | None = Header(None)):
    asset_id = _check_id(req.assetId)
    if abs(req.angle) < 1e-4 and req.crop is None and req.keystone is None:
        raise HTTPException(400, "The angle is 0 and there is no crop, so there is nothing to change")
    crop = req.crop.as_tuple() if req.crop else None
    keystone = req.keystone.as_tuple() if req.keystone else None
    key = x_immich_key

    user = (await immich("GET", "/users/me", key)).json()
    info = (await immich("GET", f"/assets/{asset_id}", key)).json()
    if info.get("type") != "IMAGE":
        raise HTTPException(400, "Only photos can be straightened, not videos")
    # Someone else's photo (partner sharing, shared album): the edited copy goes to your own
    # library as an independent photo. Their albums, tags, favourite and stack aren't yours to
    # change, so only the photo and its date, place and description are copied.
    mine = info.get("ownerId") == user["id"]

    # Full-resolution pixels. If the photo already has Immich edits (crop, 90° turns, mirror),
    # start from the edited version so the result matches the preview.
    original = (await immich("GET", f"/assets/{asset_id}/original", key)).content
    pixels = original
    if info.get("isEdited"):
        pixels = (await immich("GET", f"/assets/{asset_id}/original", key, params={"edited": "true"})).content

    used_fallback = False
    try:
        try:
            data, ext, mime, size, jpeg_q = await run_in_threadpool(
                straighten_image, pixels, original, req.angle, crop, keystone, req.quality)
            source_bytes = len(pixels)
        except UnidentifiedImageError:
            # e.g. RAW files: fall back to Immich's full-size JPEG rendition, if one exists
            try:
                fullsize = (await immich("GET", f"/assets/{asset_id}/thumbnail", key,
                                         params={"size": "fullsize", "edited": "true"})).content
                data, ext, mime, size, jpeg_q = await run_in_threadpool(
                    straighten_image, fullsize, None, req.angle, crop, keystone, req.quality)
                source_bytes = len(fullsize)
                used_fallback = True
            except (HTTPException, UnidentifiedImageError) as e:
                raise HTTPException(415, "Can't read this file format (RAW?), and Immich has no full-size "
                                         "rendition of it to use instead") from e
    except CropError as e:
        raise HTTPException(400, str(e)) from e

    stem = Path(info.get("originalFileName") or asset_id).stem
    filename = f"{stem}{FILENAME_SUFFIX}{ext}"
    upload = await immich(
        "POST", "/assets", key,
        files={"assetData": (filename, data, mime)},
        data=_upload_fields(info, filename, mine),
    )
    result = upload.json()
    new_id = result["id"]
    if result.get("status") == "duplicate":
        raise HTTPException(409, f"Immich says this exact file already exists ({new_id})")
    log.info("Uploaded %s as %s (%dx%d, %.2f°, crop %s, keystone %s, quality %s%s%s)", asset_id, new_id,
             size[0], size[1], req.angle, "custom" if crop else "auto", "yes" if keystone else "no", req.quality,
             f" = {jpeg_q}" if jpeg_q else "", "" if mine else ", not owner")

    warnings, albums_added = await finish_copy(key, user, info, new_id, mine=mine, exif_fallback=used_fallback,
                                               add_albums=req.albums)
    quality = {"preset": req.quality, "format": "png"} if jpeg_q is None else \
              {"preset": req.quality, "format": "jpeg", "jpegQuality": jpeg_q}
    quality.update(bytes=len(data), originalBytes=source_bytes)
    return _saved(mine, albums_added, new_id, size, warnings, quality, req.albums)


def _upload_fields(info: dict, filename: str, mine: bool) -> dict:
    return {
        "fileCreatedAt": info["fileCreatedAt"],
        "fileModifiedAt": info["fileModifiedAt"],
        "filename": filename,
        "isFavorite": str(bool(mine and info.get("isFavorite"))).lower(),
        "visibility": info.get("visibility", "timeline") if mine else "timeline",
    }


def _saved(mine: bool, albums_added: list[str] | None, new_id: str, size: tuple[int, int],
           warnings: list[str], quality: dict, albums: bool = True) -> dict:
    return {
        "mine": mine,
        "albums": albums,  # whether adding to albums was asked for
        "albumsAdded": albums_added,  # names; None when they couldn't be listed
        "quality": quality,
        "newId": new_id,
        "url": f"{IMMICH_PUBLIC_URL}/photos/{new_id}",
        "width": size[0],
        "height": size[1],
        "warnings": warnings,
    }


async def finish_copy(key: str, user: dict, info: dict, new_id: str, *, mine: bool,
                      exif_fallback: bool, add_albums: bool = True) -> tuple[list[str], list[str] | None]:
    """Copy albums, shared links, favourite, sidecar, tags and stacking from the original
    `info` to the uploaded copy `new_id`; for someone else's asset, add the copy to their
    albums you may add to. With `exif_fallback` (or not `mine`), set date, location and
    description through the API. With `add_albums` off, the copy is added to no albums.
    Returns (warnings, names of the albums the copy was added to, or None if they couldn't
    be listed)."""
    asset_id = info["id"]
    # Everything below is best effort: the new asset exists now, so report problems instead of failing.
    warnings: list[str] = []

    async def step(label: str, coro):
        try:
            await coro
            return True
        except HTTPException as e:
            log.warning("%s failed: %s", label, e.detail)
            warnings.append(f"{label}: {e.detail}")
            return False

    copied = False
    if mine:
        copied = await step("Copying albums, shared links, favourite and sidecar", immich(
            "PUT", "/assets/copy", key,
            json={"sourceId": asset_id, "targetId": new_id, "albums": add_albums, "sharedLinks": True,
                  "favorite": True, "sidecar": True, "stack": False},
        ))

        tag_ids = [t["id"] for t in info.get("tags") or []]
        if tag_ids:
            await step("Copying tags", immich("PUT", "/tags/assets", key,
                                              json={"tagIds": tag_ids, "assetIds": [new_id]}))

    albums_added: list[str] | None = []
    if mine and add_albums and copied:
        # Immich copied the album memberships; ask which albums those are, to tell the user.
        try:
            albums = (await immich("GET", "/albums", key, params={"assetId": new_id})).json()
            albums_added = sorted(a.get("albumName") or a["id"] for a in albums)
        except HTTPException as e:
            log.info("Listing the copy's albums failed: %s", e.detail)
            albums_added = None
    elif mine and add_albums:
        albums_added = None
    if not mine and add_albums:
        # Add the copy to the albums you can see the original in and are allowed to add to
        # (your own albums, and shared albums where you're an editor).
        try:
            albums = (await immich("GET", "/albums", key, params={"assetId": asset_id})).json()
        except HTTPException as e:
            log.warning("Listing albums failed: %s", e.detail)
            warnings.append(f"Adding to albums: couldn't list albums ({e.detail}). "
                            "The API key needs album.read and albumAsset.create for this.")
            albums = []
        for album in albums:
            editor = album.get("ownerId") == user["id"] or any(
                (au.get("user") or {}).get("id") == user["id"] and au.get("role") == "editor"
                for au in album.get("albumUsers") or [])
            if not editor:
                continue
            name = album.get("albumName") or album["id"]
            try:
                res = (await immich("PUT", f"/albums/{album['id']}/assets", key, json={"ids": [new_id]})).json()
                failed = [r for r in res if not r.get("success") and r.get("error") != "duplicate"]
                if failed:
                    warnings.append(f"Adding to album “{name}”: {failed[0].get('error', 'failed')}")
                else:
                    albums_added.append(name)
            except HTTPException as e:
                log.warning("Adding to album %s failed: %s", album["id"], e.detail)
                warnings.append(f"Adding to album “{name}”: {e.detail}")

    if exif_fallback or not mine:
        # The full-size rendition has no EXIF, and someone else's sidecar can't be copied,
        # so set date, location and description explicitly (they may have been changed in Immich).
        exif = info.get("exifInfo") or {}
        update = {k: v for k, v in {
            "dateTimeOriginal": exif.get("dateTimeOriginal"),
            "latitude": exif.get("latitude"),
            "longitude": exif.get("longitude"),
            "description": None if mine else (exif.get("description") or None),
        }.items() if v is not None}
        if update:
            await step("Copying date, location and description", immich("PUT", f"/assets/{new_id}", key, json=update))

    if mine:
        # Immich only merges existing stacks whose main asset is listed. When the original is
        # already under an earlier copy, list that copy too, or it would be left behind alone.
        stack_ids = [new_id, asset_id]
        primary = (info.get("stack") or {}).get("primaryAssetId")
        if primary and primary not in stack_ids:
            stack_ids.append(primary)
        await step("Stacking the original under the new copy", immich(
            "POST", "/stacks", key, json={"assetIds": stack_ids},
        ))

    return warnings, albums_added


class VideoTokenRequest(BaseModel):
    assetId: str


@app.post("/api/video/token")
async def video_token(req: VideoTokenRequest, x_immich_key: str | None = Header(None)):
    asset_id = _check_id(req.assetId)
    info = (await immich("GET", f"/assets/{asset_id}", x_immich_key)).json()
    if info.get("type") != "VIDEO":
        raise HTTPException(400, "This is not a video")
    return {"token": tokens.issue(x_immich_key, asset_id)}


PROXY_HEADERS = ("content-type", "content-length", "content-range", "accept-ranges")


@app.get("/api/video/media/{token}/source", include_in_schema=False)
async def video_source(token: str, request: Request):
    try:
        key, asset_id = tokens.resolve(token)
    except KeyError:
        raise HTTPException(404, "Unknown or expired video link") from None
    headers = _headers(key)
    # The bytes are passed through untouched, so they must not be compressed on the way.
    headers["accept-encoding"] = "identity"
    if "range" in request.headers:
        headers["range"] = request.headers["range"]
    try:
        upstream = await client.send(
            client.build_request("GET", f"/assets/{asset_id}/video/playback", headers=headers),
            stream=True)
    except httpx.HTTPError as e:
        log.error("Could not reach Immich at %s: %r", IMMICH_URL, e)
        raise HTTPException(502, "Could not reach Immich. The server log has the details.") from e
    if upstream.status_code not in (200, 206):
        await upstream.aclose()
        status = upstream.status_code if upstream.status_code in (400, 401, 403, 404, 416) else 502
        raise HTTPException(status, "Immich could not provide the video")

    async def body():
        # Closed however the response ends, including the browser hanging up mid-stream.
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()

    return StreamingResponse(
        body(), status_code=upstream.status_code,
        headers={h: upstream.headers[h] for h in PROXY_HEADERS if h in upstream.headers})


# --------------------------------------------------------------------------- video render and save jobs

DOWNLOAD_CHUNK = 1 << 20


async def download_original(key: str, asset_id: str, info: dict, dest: Path, *,
                            on_progress=None) -> None:
    """Download the asset's original file to `dest` (re-using it if already there).

    Written to `dest.part` first and renamed, so a failed or cancelled download never
    leaves a truncated file behind for a later job to pick up.
    """
    if dest.exists():
        dest.touch()
        return
    size = int((info.get("exifInfo") or {}).get("fileSizeInByte") or 0)
    path = f"/assets/{asset_id}/original"
    part = dest.with_name(dest.name + ".part")
    try:
        async with client.stream("GET", path, headers=_headers(key)) as r:
            if r.status_code >= 400:
                await r.aread()
                _raise_for_status("GET", path, r)
            if not size:
                try:
                    size = int(r.headers.get("content-length") or 0)
                except ValueError:
                    size = 0
            if not size:
                log.info("Size of %s unknown; downloading without a free-space check", asset_id)
            # The original, the render and ffmpeg's scratch files all need room.
            if shutil.disk_usage(WORK_DIR).free < 3 * size:
                raise HTTPException(507, "Not enough free space in the work folder for this video")
            done = 0
            with open(part, "wb") as f:
                async for chunk in r.aiter_bytes(DOWNLOAD_CHUNK):
                    f.write(chunk)
                    done += len(chunk)
                    if on_progress and size:
                        on_progress(min(done / size, 1.0))
        part.rename(dest)
    except httpx.HTTPError as e:
        raise _unreachable(e) from e
    finally:
        part.unlink(missing_ok=True)


class VideoEditRequest(BaseModel):
    assetId: str
    start: float = Field(ge=0, description="Seconds from the first displayed frame")
    end: float
    crop: CropRect | None = None
    stabilize: Literal["off", "gentle", "normal", "strong"] = "off"
    quality: QualityName = Field("high", description="Quality of a save; auto keeps the original's bitrate")
    albums: bool = Field(True, description="Add the copy to the original's albums")


TRIM_SLACK = 1.0  # seconds an end point may overshoot the duration and still be clamped


def _check_trim(req: VideoEditRequest, duration: float) -> float:
    """Validate the trim against `duration` and return the end point clamped to it.

    The browser plays Immich's transcode, which can be a little shorter or longer than the
    original, so an end point slightly past the duration means "to the end".
    """
    if duration > MAX_VIDEO_SECONDS:
        raise HTTPException(400, f"Videos longer than {MAX_VIDEO_SECONDS / 60:g} minutes can't be edited")
    if req.end > duration + TRIM_SLACK or req.start >= duration:
        raise HTTPException(400, "The trim points are outside the video")
    end = min(req.end, duration)
    if end - req.start < 0.1:
        raise HTTPException(400, "The trimmed video is too short")
    return end


def _session(value: str | None) -> str:
    if not value or len(value) > 200:
        raise HTTPException(400, "Missing X-Editor-Session header")
    return value


def _jobs() -> JobManager:
    if jobs is None:
        raise HTTPException(503, NO_WORK_DIR)
    return jobs


async def _video_job(req: VideoEditRequest, kind: str, key: str | None, session: str | None) -> dict:
    asset_id = _check_id(req.assetId)
    session = _session(session)
    manager = _jobs()
    user = (await immich("GET", "/users/me", key)).json()
    info = (await immich("GET", f"/assets/{asset_id}", key)).json()
    if info.get("type") != "VIDEO":
        raise HTTPException(400, "This is not a video")
    duration = parse_duration(info.get("duration"))
    if duration is not None:
        end = _check_trim(req, duration)
        if (kind == "save" and req.start < 0.05 and end >= duration - 0.05
                and req.crop is None and req.stabilize == "off"):
            raise HTTPException(400, "Nothing to change")
    elif req.end - req.start < 0.1:
        raise HTTPException(400, "The trimmed video is too short")
    mine = info.get("ownerId") == user["id"]
    owner = key_hash(key)
    crop = req.crop.as_tuple() if req.crop else None

    async def work(job: Job) -> None:
        def progress(phase: str, value: float) -> None:
            job.phase, job.progress = phase, value

        progress("downloading", 0.0)
        src = manager.original_path(owner, asset_id)
        await download_original(key, asset_id, info, src,
                                on_progress=lambda v: progress("downloading", v))
        media = await asyncio.to_thread(probe, src)
        # Immich's duration can be missing or differ slightly from the file's own: the
        # trim is checked again against the file, and an end just past it is clamped.
        end = _check_trim(req, media.duration)
        edit = Edit(req.start, end, crop, req.stabilize, req.quality)
        out = job.dir / f"{kind}.mp4"
        used: dict = {}
        result = await render(src, media, edit, out, preview=kind == "preview", work=job.dir,
                              on_progress=progress, cancel=job.cancel, used=used)
        job.output = out
        if kind == "preview":
            # HDR is only known once the original is probed; the page shows a note for it
            job.result = {"hdr": media.hdr}
            return

        progress("uploading", 0.0)
        stem = Path(info.get("originalFileName") or asset_id).stem
        filename = f"{stem}{VIDEO_FILENAME_SUFFIX}.mp4"
        with open(out, "rb") as f:
            upload = await immich("POST", "/assets", key, files={"assetData": (filename, f, "video/mp4")},
                                  data=_upload_fields(info, filename, mine))
        uploaded = upload.json()
        new_id = uploaded["id"]
        if uploaded.get("status") == "duplicate":
            raise HTTPException(409, f"Immich says this exact file already exists ({new_id})")
        log.info("Uploaded video %s as %s (%dx%d, %.2f-%.2f s, crop %s, stabilize %s, quality %s%s)", asset_id, new_id,
                 result.width, result.height, edit.start, edit.end, "yes" if crop else "no", req.stabilize,
                 req.quality,
                 "" if mine else ", not owner")
        progress("finishing", 1.0)
        # Container metadata is carried over by ffmpeg; only someone else's video needs Immich's values.
        warnings, albums_added = await finish_copy(key, user, info, new_id, mine=mine, exif_fallback=not mine,
                                                       add_albums=req.albums)
        quality = {"preset": req.quality, **used, "bitrate": result.video_bitrate,
                   "originalBitrate": media.video_bitrate, "bytes": out.stat().st_size}
        job.result = _saved(mine, albums_added, new_id, (result.width, result.height), warnings, quality,
                            req.albums)
        job.output = None
        shutil.rmtree(job.dir, ignore_errors=True)

    job = manager.submit(owner, session, kind, asset_id, work)
    return {"jobId": job.id}


@app.post("/api/video/render")
async def video_render(req: VideoEditRequest, x_immich_key: str | None = Header(None),
                       x_editor_session: str | None = Header(None)):
    return await _video_job(req, "preview", x_immich_key, x_editor_session)


@app.post("/api/video/save")
async def video_save(req: VideoEditRequest, x_immich_key: str | None = Header(None),
                     x_editor_session: str | None = Header(None)):
    return await _video_job(req, "save", x_immich_key, x_editor_session)


def _owner(key: str | None, session: str | None) -> tuple[JobManager, str]:
    _session(session)
    _headers(key)
    return _jobs(), key_hash(key)


@app.get("/api/video/job/{job_id}")
async def video_job(job_id: str, x_immich_key: str | None = Header(None),
                    x_editor_session: str | None = Header(None)):
    manager, owner = _owner(x_immich_key, x_editor_session)
    try:
        return manager.get(owner, job_id).public()
    except KeyError:
        raise HTTPException(404, "Unknown job") from None


@app.delete("/api/video/job/{job_id}", status_code=204)
async def video_job_cancel(job_id: str, x_immich_key: str | None = Header(None),
                           x_editor_session: str | None = Header(None)):
    manager, owner = _owner(x_immich_key, x_editor_session)
    try:
        manager.cancel(owner, job_id)
    except KeyError:
        raise HTTPException(404, "Unknown job") from None
    return Response(status_code=204)


@app.get("/api/video/media/{token}/preview/{job_id}", include_in_schema=False)
async def video_preview(token: str, job_id: str):
    try:
        key, asset_id = tokens.resolve(token)
        job = _jobs().get(key_hash(key), job_id)
    except KeyError:
        raise HTTPException(404, "Unknown or expired preview") from None
    output = job.output
    if (job.kind != "preview" or job.state != "done" or job.asset_id != asset_id
            or output is None or not output.is_file()):
        raise HTTPException(404, "Unknown or expired preview")
    return FileResponse(output, media_type="video/mp4", headers={"Cache-Control": "no-store"})


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
