"""immich-straighten: straighten photos by any angle, with a live preview.

The browser sends the user's own Immich API key with every request
(header X-Immich-Key); this service never stores it. On save it:
  1. downloads the full-resolution original from Immich,
  2. rotates it by the chosen angle and crops away the empty corners
     (or to the user's own crop, which must stay inside the rotated photo),
  3. uploads the result as a new photo (EXIF kept, orientation reset),
  4. copies albums, shared links, favourite and sidecar from the original,
  5. copies tags,
  6. stacks the original under the new photo.
"""

from __future__ import annotations

import io
import logging
import math
import os
import re
from pathlib import Path

import json

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, Field, model_validator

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
JPEG_QUALITY = int(os.environ.get("JPEG_QUALITY", "95"))
FILENAME_SUFFIX = os.environ.get("FILENAME_SUFFIX", "-straightened")
Image.MAX_IMAGE_PIXELS = int(os.environ.get("MAX_IMAGE_PIXELS", "400000000"))

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
STATIC_DIR = Path(__file__).parent / "static"

ORIENTATION = 0x0112
EXIF_IFD = 0x8769
PIXEL_X = 0xA002
PIXEL_Y = 0xA003

app = FastAPI(title="immich-straighten", docs_url=None, redoc_url=None)
client = httpx.AsyncClient(base_url=f"{IMMICH_URL}/api", timeout=httpx.Timeout(300, connect=10))


# --------------------------------------------------------------------------- Immich helpers


def _check_id(asset_id: str) -> str:
    if not UUID_RE.match(asset_id):
        raise HTTPException(400, "Not a valid photo ID")
    return asset_id


def _headers(key: str | None) -> dict[str, str]:
    if not key:
        raise HTTPException(401, "No Immich API key given")
    return {"x-api-key": key}


async def immich(method: str, path: str, key: str | None, **kwargs) -> httpx.Response:
    try:
        r = await client.request(method, path, headers=_headers(key), **kwargs)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Could not reach Immich at {IMMICH_URL}: {e}") from e
    if r.status_code >= 400:
        status = r.status_code if r.status_code in (400, 401, 403, 404) else 502
        try:
            msg = r.json().get("message", r.text)
        except ValueError:
            msg = r.text
        if isinstance(msg, list):
            msg = "; ".join(map(str, msg))
        raise HTTPException(status, f"Immich {method} {path} failed ({r.status_code}): {str(msg)[:300]}")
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


def straighten_image(pixels: bytes, exif_source: bytes | None, angle: float,
                     crop: Crop | None = None) -> tuple[bytes, str, str, tuple[int, int]]:
    """Rotate clockwise by `angle` degrees, then crop.

    Without `crop`, crops to the largest same-aspect rectangle; with it, to that rectangle
    (see custom_crop_box).

    Returns (encoded bytes, file extension, mime type, (width, height)).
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

    quarters, fine = split_angle(angle)
    # Pillow's ROTATE_90 is counter-clockwise; our angles are clockwise.
    transpose = {1: Image.Transpose.ROTATE_270, 2: Image.Transpose.ROTATE_180, 3: Image.Transpose.ROTATE_90}
    if quarters:
        img = img.transpose(transpose[quarters])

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

    out = io.BytesIO()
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
        img.save(out, "PNG", optimize=False, **save_kwargs)
        ext, mime = ".png", "image/png"
    else:
        if img.mode not in ("RGB", "L", "CMYK"):
            img = img.convert("RGB")
        img.save(out, "JPEG", quality=JPEG_QUALITY, subsampling=0, optimize=True, **save_kwargs)
        ext, mime = ".jpg", "image/jpeg"
    return out.getvalue(), ext, mime, img.size


# --------------------------------------------------------------------------- routes


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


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


@app.get("/api/asset/{asset_id}")
async def asset_info(asset_id: str, x_immich_key: str | None = Header(None)):
    _check_id(asset_id)
    user = (await immich("GET", "/users/me", x_immich_key)).json()
    info = (await immich("GET", f"/assets/{asset_id}", x_immich_key)).json()
    exif = info.get("exifInfo") or {}
    return {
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


class StraightenRequest(BaseModel):
    assetId: str
    angle: float = Field(ge=-360, le=360, description="Clockwise rotation in degrees")
    crop: CropRect | None = Field(None, description="Custom crop; omit for the largest same-aspect crop")


@app.post("/api/straighten")
async def straighten(req: StraightenRequest, x_immich_key: str | None = Header(None)):
    asset_id = _check_id(req.assetId)
    if abs(req.angle) < 1e-4 and req.crop is None:
        raise HTTPException(400, "The angle is 0 and there is no crop, so there is nothing to change")
    crop = req.crop.as_tuple() if req.crop else None
    key = x_immich_key

    user = (await immich("GET", "/users/me", key)).json()
    info = (await immich("GET", f"/assets/{asset_id}", key)).json()
    if info.get("type") != "IMAGE":
        raise HTTPException(400, "Only photos can be straightened, not videos")
    if info.get("ownerId") != user["id"]:
        raise HTTPException(403, "This photo belongs to someone else. You can only straighten your own photos.")

    # Full-resolution pixels. If the photo already has Immich edits (crop, 90° turns, mirror),
    # start from the edited version so the result matches the preview.
    original = (await immich("GET", f"/assets/{asset_id}/original", key)).content
    pixels = original
    if info.get("isEdited"):
        pixels = (await immich("GET", f"/assets/{asset_id}/original", key, params={"edited": "true"})).content

    used_fallback = False
    try:
        try:
            data, ext, mime, size = await run_in_threadpool(straighten_image, pixels, original, req.angle, crop)
        except UnidentifiedImageError:
            # e.g. RAW files: fall back to Immich's full-size JPEG rendition, if one exists
            try:
                fullsize = (await immich("GET", f"/assets/{asset_id}/thumbnail", key,
                                         params={"size": "fullsize", "edited": "true"})).content
                data, ext, mime, size = await run_in_threadpool(straighten_image, fullsize, None, req.angle, crop)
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
        data={
            "fileCreatedAt": info["fileCreatedAt"],
            "fileModifiedAt": info["fileModifiedAt"],
            "filename": filename,
            "isFavorite": str(bool(info.get("isFavorite"))).lower(),
            "visibility": info.get("visibility", "timeline"),
        },
    )
    result = upload.json()
    new_id = result["id"]
    if result.get("status") == "duplicate":
        raise HTTPException(409, f"Immich says this exact file already exists ({new_id})")
    log.info("Uploaded %s as %s (%dx%d, %.2f°, crop %s)", asset_id, new_id, size[0], size[1], req.angle,
             "custom" if crop else "auto")

    # Everything below is best effort: the new photo exists now, so report problems instead of failing.
    warnings: list[str] = []

    async def step(label: str, coro):
        try:
            await coro
        except HTTPException as e:
            log.warning("%s failed: %s", label, e.detail)
            warnings.append(f"{label}: {e.detail}")

    await step("Copying albums, shared links, favourite and sidecar", immich(
        "PUT", "/assets/copy", key,
        json={"sourceId": asset_id, "targetId": new_id, "albums": True, "sharedLinks": True,
              "favorite": True, "sidecar": True, "stack": False},
    ))

    tag_ids = [t["id"] for t in info.get("tags") or []]
    if tag_ids:
        await step("Copying tags", immich("PUT", "/tags/assets", key,
                                          json={"tagIds": tag_ids, "assetIds": [new_id]}))

    if used_fallback:
        # The full-size rendition has no EXIF, so set date and location explicitly.
        exif = info.get("exifInfo") or {}
        update = {k: v for k, v in {
            "dateTimeOriginal": exif.get("dateTimeOriginal"),
            "latitude": exif.get("latitude"),
            "longitude": exif.get("longitude"),
        }.items() if v is not None}
        if update:
            await step("Copying date and location", immich("PUT", f"/assets/{new_id}", key, json=update))

    await step("Stacking the original under the new photo", immich(
        "POST", "/stacks", key, json={"assetIds": [new_id, asset_id]},
    ))

    return {
        "newId": new_id,
        "url": f"{IMMICH_PUBLIC_URL}/photos/{new_id}",
        "width": size[0],
        "height": size[1],
        "warnings": warnings,
    }


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
