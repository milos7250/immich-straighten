# Video Editing (crop, trim, stabilize) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the editor open Immich videos, trim and crop them live in the browser, stabilize them with a 720p server-rendered preview, and save a full-quality copy to Immich the same way edited photos are saved.

**Architecture:** ffmpeg (with vid.stab, libx264, libx265, zscale) does all processing in a new `app/video.py`; a small in-memory job manager in `app/jobs.py` runs one render at a time in the background with progress; new `/api/video/*` endpoints in `app/main.py` tie them to Immich. The front end stays one page (`app/static/index.html`, one inline CSP-hashed script) and gains a video mode that draws the `<video>` onto the existing canvas, reusing the photo crop code.

**Tech Stack:** Python 3.13, FastAPI, httpx, ffmpeg/ffprobe (Debian package), pytest + pytest-asyncio, vanilla JS.

**Spec:** `docs/superpowers/specs/2026-12-11-video-editing-design.md` (read it before starting any task).

## Global Constraints

- Docker hardening stays: read-only root, `cap_drop: ALL`, `no-new-privileges`, runs as `nobody`, `mem_limit: 3g`.
- Work files live only under `WORK_DIR` (env, default `/work`), a named volume, never in `/tmp` (64 MB tmpfs).
- The API key is never written to disk, cookies or logs; it is held in memory only by media tokens (about an hour) and running jobs.
- A user can only see, fetch or cancel their own jobs and tokens (matched by SHA-256 of the API key).
- One render runs at a time; others queue.
- SDR output: H.264 (libx264), `yuv420p`, MP4, `+faststart`. HDR output (transfer `arib-std-b67` or `smpte2084`): HEVC (libx265), `yuv420p10le`, tag `hvc1`, source colour primaries/transfer/matrix carried over. Preview: always H.264 8-bit SDR, at most 720 px tall (HDR tone-mapped).
- Audio: AAC, trimmed with the video; a video without audio must still render.
- Output is upright (rotation applied, no rotation flag); output dimensions are even.
- Trim times are seconds from the first displayed frame (0 = start of clip).
- Stabilize order: trim → stabilize (full frame) → crop → scale/encode.
- Crop rectangle format is the photo one: offsets from the centre in fractions of the displayed frame, `x0 < x1`, `y0 < y1`, each in `[-0.5, 0.5]`.
- Stabilization strengths: `off`, `gentle`, `normal`, `strong`.
- New env vars and defaults: `WORK_DIR=/work`, `MAX_VIDEO_SECONDS=600`, `VIDEO_PREVIEW_HEIGHT=720`, `VIDEO_CRF=18`, `VIDEO_HDR_CRF=20`, `VIDEO_FILENAME_SUFFIX=-edited`, `VIDEO_IDLE_SECONDS=1800`.
- Preview render is cancelled after 120 s without a poll from its editor session; a started save always runs to the end.
- Before downloading an original, refuse unless `WORK_DIR` has free space ≥ 3 × the original's size.
- Photo editing behaviour must not change.

## Review Focus

1. **Portrait phone video** (stored landscape with a 90° rotation flag): the editor and the crop see it upright, and the output is upright with no rotation flag. Test: `test_probe_rotated_clip_reports_display_size`, `test_render_rotated_clip_is_upright` (Tasks 1, 2).
2. **Video with no audio track** (some camera modes, screen recordings): render succeeds and output has no audio stream. Test: `test_render_without_audio` (Task 2).
3. **Crop that gives odd pixel sizes** (e.g. 1081 px wide): output dimensions are rounded down to even, not an ffmpeg error. Test: `test_crop_filter_even_dimensions` (Task 2).
4. **Trim outside the clip** (end past the duration, start ≥ end, under 0.1 s long): a 400 with a clear message, not a failed job. Test: `test_render_rejects_bad_trim` (Task 5).
5. **Seeking in the live preview**: the `<video>` sends `Range` requests; the proxy must answer 206 with `Content-Range`, or seeking/scrubbing breaks. Test: `test_stream_forwards_range` (Task 4).

---

## File Structure

- Create `app/video.py`: ffprobe parsing (`MediaInfo`), ffmpeg command building, running ffmpeg with progress. No FastAPI, no Immich.
- Create `app/jobs.py`: `JobManager`, `Job`, media tokens, cleanup. No ffmpeg, no Immich.
- Modify `app/main.py`: config, CSP, shared "finish upload" helper (used by photos and videos), the `/api/video/*` endpoints, the job coroutines that glue Immich + video + jobs.
- Modify `app/static/index.html`: video mode (stage, timeline, controls, keys, render/save flow).
- Create `tests/conftest.py` (synthetic clip fixtures, mock Immich), `tests/test_video.py`, `tests/test_jobs.py`, `tests/test_video_api.py`.
- Create `requirements-dev.txt`: `-r requirements.txt`, `pytest`, `pytest-asyncio`.
- Create `pytest.ini`: `asyncio_mode = auto`, `testpaths = tests`.
- Modify `Dockerfile`, `docker-compose.yml`, `README.md`.

Test setup (once, before Task 1): `python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt`. Run tests with `.venv/bin/pytest`. The host needs `ffmpeg`/`ffprobe` with vid.stab, libx264, libx265 and zscale.

---

### Task 1: Probing videos

**Files:**
- Create: `app/video.py`, `tests/conftest.py`, `tests/test_video.py`, `requirements-dev.txt`, `pytest.ini`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class MediaInfo: width: int; height: int; duration: float; fps: float; has_audio: bool; hdr: bool; color_primaries: str | None; color_transfer: str | None; color_space: str | None; rotation: int`. `width`/`height` are the **displayed** size (swapped when `rotation` is ±90); `rotation` is normalised to 0/90/180/270.
  - `def probe(path: Path) -> MediaInfo`: runs `ffprobe -v error -print_format json -show_streams -show_format`; raises `VideoError` if there is no video stream or ffprobe fails.
  - `class VideoError(Exception)`: message is safe to show to the user.
  - Fixtures in `tests/conftest.py` (session-scoped, generated with ffmpeg `lavfi` into `tmp_path_factory`): `clip_sdr` (640×360, 3 s, 30 fps, `testsrc2` + `sine` audio, H.264/AAC MP4), `clip_noaudio` (same, no audio), `clip_rotated` (`clip_sdr` remuxed with `-display_rotation 90`), `clip_hdr` (640×360, 2 s, libx265 10-bit with `-color_primaries bt2020 -color_trc arib-std-b67 -colorspace bt2020nc`), `clip_shaky` (3 s `testsrc2` with `crop` whose x/y follow `sin(t*13)*8`, giving visible shake).

- [ ] **Step 1: Write the failing tests** in `tests/test_video.py`

```python
def test_probe_sdr_clip(clip_sdr):
    i = probe(clip_sdr)
    assert (i.width, i.height, i.rotation, i.hdr, i.has_audio) == (640, 360, 0, False, True)
    assert abs(i.duration - 3.0) < 0.1 and abs(i.fps - 30) < 0.01

def test_probe_rotated_clip_reports_display_size(clip_rotated):
    i = probe(clip_rotated)
    assert (i.width, i.height) == (360, 640) and i.rotation in (90, 270)

def test_probe_hdr_clip(clip_hdr):
    i = probe(clip_hdr)
    assert i.hdr and i.color_transfer == "arib-std-b67" and i.color_primaries == "bt2020"

def test_probe_noaudio(clip_noaudio):
    assert probe(clip_noaudio).has_audio is False

def test_probe_not_a_video(tmp_path):
    p = tmp_path / "x.mp4"; p.write_bytes(b"nope")
    with pytest.raises(VideoError):
        probe(p)
```

- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_video.py -v`. Expected: FAIL (`ModuleNotFoundError: app.video`).
- [ ] **Step 3: Implement `probe` and `MediaInfo` in `app/video.py`.** Rotation comes from the video stream's `side_data_list` entry with `rotation` (or the `rotate` tag); `hdr` is `color_transfer in ("arib-std-b67", "smpte2084")`; fps from `avg_frame_rate` (fallback `r_frame_rate`); duration from `format.duration`.
- [ ] **Step 4: Run** the same command. Expected: 5 passed.
- [ ] **Step 5: Commit** `git add app/video.py tests requirements-dev.txt pytest.ini && git commit -m "feat(video): probe video files with ffprobe"`

---

### Task 2: The render pipeline

**Files:**
- Modify: `app/video.py`
- Test: `tests/test_video.py`

**Interfaces:**
- Consumes: `MediaInfo`, `probe`, `VideoError` (Task 1).
- Produces:
  - `Strength = Literal["off", "gentle", "normal", "strong"]`
  - `STRENGTHS: dict[str, tuple[int, int]]`: strength → `(shakiness, smoothing)`. Starting values `gentle (4, 10)`, `normal (6, 20)`, `strong (8, 40)`; tune them on a real handheld clip in Step 7.
  - `@dataclass(frozen=True) class Edit: start: float; end: float; crop: tuple[float, float, float, float] | None; strength: Strength`
  - `def crop_filter(info: MediaInfo, crop: tuple[float, float, float, float]) -> str`: returns `crop=w:h:x:y` in displayed-frame pixels, `w`, `h`, `x`, `y` rounded down to even and clamped inside the frame.
  - `async def render(src: Path, info: MediaInfo, edit: Edit, out: Path, *, preview: bool, work: Path, on_progress: Callable[[str, float], None], cancel: asyncio.Event | None = None) -> MediaInfo`: writes `out`, returns `probe(out)`. `on_progress(phase, fraction)` with phase `"analysing motion"` or `"encoding"`, fraction 0–1 within the phase. When `cancel` is set, kills ffmpeg and raises `asyncio.CancelledError`. Raises `VideoError` with the last ffmpeg stderr line on failure.

Pipeline per the Global Constraints. Points the tests don't pin:
- Seek with input `-ss start -t (end-start)` for both passes so they see the same frames.
- Stabilize: pass 1 `vidstabdetect=shakiness=S:accuracy=15:result=<work>/motion.trf -f null -`; pass 2 starts its chain with `vidstabtransform=input=<trf>:smoothing=N:optzoom=1:interpol=bicubic,unsharp=5:5:0.8:3:3:0.4`. In preview mode, scale to the preview height **before** `vidstabdetect` and before `vidstabtransform`, so the motion data is in the same pixel units as the frames it's applied to.
- Preview HDR source: tone-map with `zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p`.
- Encoders: save SDR `libx264 -preset medium -crf $VIDEO_CRF -pix_fmt yuv420p`; save HDR `libx265 -preset medium -crf $VIDEO_HDR_CRF -pix_fmt yuv420p10le -tag:v hvc1` with `-color_primaries/-color_trc/-colorspace` from `info` and matching `x265-params colorprim=…:transfer=…:colormatrix=…`; preview `libx264 -preset veryfast -crf 26 -pix_fmt yuv420p`, scale `-2:min(ih,$VIDEO_PREVIEW_HEIGHT)`.
- Always: `-map 0:v:0 -map 0:a:0?`, `-c:a aac -b:a 192k`, `-map_metadata 0 -movflags +faststart+use_metadata_tags`, `-progress pipe:1 -nostats`; progress fraction = `out_time_us / 1e6 / (end - start)`.

- [ ] **Step 1: Write the failing tests**

```python
def test_crop_filter_even_dimensions():
    info = MediaInfo(1921, 1081, 3.0, 30.0, True, False, None, None, None, 0)
    assert crop_filter(info, (-0.5, -0.5, 0.5, 0.5)) == "crop=1920:1080:0:0"
    w, h, x, y = map(int, crop_filter(info, (-0.25, -0.1, 0.3, 0.2))[5:].split(":"))
    assert w % 2 == h % 2 == x % 2 == y % 2 == 0 and x + w <= 1921 and y + h <= 1081

async def test_render_trim_and_crop(clip_sdr, tmp_path):
    out = tmp_path / "o.mp4"
    r = await render(clip_sdr, probe(clip_sdr), Edit(0.5, 2.0, (-0.25, -0.25, 0.25, 0.25), "off"),
                     out, preview=False, work=tmp_path, on_progress=lambda *a: None)
    assert abs(r.duration - 1.5) < 0.1 and (r.width, r.height) == (320, 180) and r.has_audio

async def test_render_without_audio(clip_noaudio, tmp_path):
    r = await render(clip_noaudio, probe(clip_noaudio), Edit(0, 1, None, "off"), tmp_path / "o.mp4",
                     preview=False, work=tmp_path, on_progress=lambda *a: None)
    assert r.has_audio is False

async def test_render_rotated_clip_is_upright(clip_rotated, tmp_path):
    out = tmp_path / "o.mp4"
    r = await render(clip_rotated, probe(clip_rotated), Edit(0, 1, None, "off"), out,
                     preview=False, work=tmp_path, on_progress=lambda *a: None)
    assert (r.width, r.height, r.rotation) == (360, 640, 0)

async def test_render_stabilized_reports_both_phases(clip_shaky, tmp_path):
    phases = []
    await render(clip_shaky, probe(clip_shaky), Edit(0, 2, None, "normal"), tmp_path / "o.mp4",
                 preview=True, work=tmp_path, on_progress=lambda p, f: phases.append(p))
    assert "analysing motion" in phases and "encoding" in phases

async def test_render_hdr_save_keeps_hdr(clip_hdr, tmp_path):
    out = tmp_path / "o.mp4"
    r = await render(clip_hdr, probe(clip_hdr), Edit(0, 1, None, "off"), out,
                     preview=False, work=tmp_path, on_progress=lambda *a: None)
    assert r.hdr and r.color_transfer == "arib-std-b67"
    # and the codec is HEVC tagged hvc1: check with ffprobe codec_name == "hevc", codec_tag_string == "hvc1"

async def test_render_hdr_preview_is_sdr_h264(clip_hdr, tmp_path):
    r = await render(clip_hdr, probe(clip_hdr), Edit(0, 1, None, "off"), tmp_path / "o.mp4",
                     preview=True, work=tmp_path, on_progress=lambda *a: None)
    assert not r.hdr   # and ffprobe codec_name == "h264", pix_fmt == "yuv420p"

async def test_render_cancel(clip_shaky, tmp_path):
    ev = asyncio.Event(); ev.set()
    with pytest.raises(asyncio.CancelledError):
        await render(clip_shaky, probe(clip_shaky), Edit(0, 3, None, "strong"), tmp_path / "o.mp4",
                     preview=False, work=tmp_path, on_progress=lambda *a: None, cancel=ev)
```

Write the two commented ffprobe checks as real assertions with a small `ffprobe_stream(path) -> dict` helper in `tests/conftest.py`.

- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_video.py -v`. Expected: the new tests FAIL (names not defined).
- [ ] **Step 3: Implement** `STRENGTHS`, `Edit`, `crop_filter`, `render` in `app/video.py` as specified above. Run ffmpeg with `asyncio.create_subprocess_exec` (no shell); read `-progress` lines from stdout; keep the last 20 stderr lines for the error.
- [ ] **Step 4: Run** the same command. Expected: all pass.
- [ ] **Step 5: Tune strengths.** Render a real handheld clip (the owner's Canon 100D or OM-5 footage, or any shaky phone clip) at each strength with `preview=True`, watch them, and adjust `STRENGTHS` so `gentle` only takes out jitter and `strong` looks close to a tripod pan. Note the chosen values in a comment.
- [ ] **Step 6: Commit** `git commit -am "feat(video): trim, crop, stabilize and encode with ffmpeg"`

---

### Task 3: Jobs and media tokens

**Files:**
- Create: `app/jobs.py`, `tests/test_jobs.py`

**Interfaces:**
- Produces:
  - `def key_hash(key: str) -> str`: SHA-256 hex.
  - `@dataclass class Job: id: str; owner: str; session: str; kind: Literal["preview", "save"]; asset_id: str; dir: Path; state: Literal["queued", "running", "done", "failed", "cancelled"] = "queued"; phase: str = "queued"; progress: float = 0.0; error: str | None = None; result: dict | None = None; output: Path | None = None; last_seen: float; cancel: asyncio.Event`
  - `def Job.public() -> dict`: `{"id", "kind", "state", "phase", "progress", "error", "result"}` (no paths, no owner).
  - `class JobManager(work_dir: Path, *, idle_seconds: float, preview_timeout: float = 120)`:
    - `submit(owner: str, session: str, kind, asset_id: str, work: Callable[[Job], Awaitable[None]]) -> Job`: creates `work_dir/jobs/<id>/`; a new **preview** from the same `owner`+`session` cancels that session's earlier preview job. Runs `work(job)` on a single worker task (one at a time, FIFO). `work` sets `job.output`/`job.result`; `JobManager` sets state, catches exceptions into `error` (`VideoError`/`HTTPException` detail as is, anything else "Rendering failed. The server log has the details." and logged).
    - `get(owner: str, job_id: str) -> Job`: raises `KeyError` if missing **or owned by someone else**; updates `last_seen`.
    - `cancel(owner: str, job_id: str) -> None`: preview → sets `cancel`, deletes its dir; save that is running → ignored (saves always finish); queued save → removed.
    - `sweep(now: float) -> None`: cancels previews with `now - last_seen > preview_timeout`; deletes dirs of finished jobs idle longer than `idle_seconds`, and cached originals (`work_dir/originals/`) not used for `idle_seconds`.
    - `start() / stop()`: start/stop the worker and a sweep loop (every 30 s). `start()` first deletes everything under `work_dir`.
    - `original_path(owner: str, asset_id: str) -> Path`: `work_dir/originals/<owner[:16]>-<asset_id>`; callers touch it on use (mtime drives the sweep).
  - `class Tokens(ttl: float = 3600)`: `issue(key: str, asset_id: str) -> str` (`secrets.token_urlsafe(32)`), `resolve(token: str) -> tuple[str, str]` returning `(key, asset_id)` or raising `KeyError` when unknown or expired. Expired entries are dropped on `issue`.

- [ ] **Step 1: Write the failing tests** in `tests/test_jobs.py` (use `tmp_path`, small `idle_seconds`, and `work` coroutines that sleep or wait on an `asyncio.Event`):
  - `test_jobs_run_one_at_a_time`: two submitted jobs whose `work` records start/end; second starts after first ends.
  - `test_get_other_owner_is_keyerror`: `get("b", job_by_a.id)` raises `KeyError`.
  - `test_new_preview_cancels_previous_in_same_session`: first job state becomes `"cancelled"`, a preview from another session is untouched.
  - `test_cancel_running_save_is_ignored`: save keeps running and ends `"done"`.
  - `test_sweep_cancels_unpolled_preview`: `sweep(now = last_seen + 121)` → `"cancelled"`, dir deleted.
  - `test_sweep_deletes_idle_finished_job_dir`.
  - `test_failure_message`: `work` raising `VideoError("bad")` → `error == "bad"`; raising `RuntimeError` → generic message.
  - `test_start_clears_work_dir`.
  - `test_tokens_resolve_and_expire`: `resolve` returns `(key, asset)`; with `ttl=0` (or patched clock) raises `KeyError`; unknown token raises `KeyError`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_jobs.py -v`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** `app/jobs.py` per the interface. `time.monotonic()` for `last_seen`, injected as `clock` param (default `time.monotonic`) so tests can drive it.
- [ ] **Step 4: Run.** Expected: all pass.
- [ ] **Step 5: Commit** `git add app/jobs.py tests/test_jobs.py && git commit -m "feat(video): background job queue and media tokens"`

---

### Task 4: Opening a video: asset info, media token, playback proxy, CSP

**Files:**
- Modify: `app/main.py` (config block near line 48, `PAGE_CSP`, `asset_info` at line 427, new endpoints)
- Modify: `tests/conftest.py` (mock Immich)
- Create: `tests/test_video_api.py`

**Interfaces:**
- Consumes: `Tokens`, `key_hash` (Task 3).
- Produces:
  - Config constants in `main.py`: `WORK_DIR: Path`, `MAX_VIDEO_SECONDS: float`, `VIDEO_PREVIEW_HEIGHT: int`, `VIDEO_CRF: int`, `VIDEO_HDR_CRF: int`, `VIDEO_FILENAME_SUFFIX: str`, `VIDEO_IDLE_SECONDS: float`. `app/video.py` reads `VIDEO_PREVIEW_HEIGHT`, `VIDEO_CRF`, `VIDEO_HDR_CRF` from the environment itself (same defaults) so it doesn't import `main`.
  - `tokens = Tokens()` module global.
  - `GET /api/asset/{id}` additionally returns `"duration": float | None` (seconds, parsed from Immich's `"H:MM:SS.ffffff"` `duration`) and `"tooLong": bool` (`duration > MAX_VIDEO_SECONDS`) for videos.
  - `POST /api/video/token` body `{"assetId": str}` → `{"token": str}`. Checks the asset exists, is a `VIDEO`, and is visible to the key (via `GET /assets/{id}`).
  - `GET /api/video/media/{token}/source`: proxies Immich `GET /assets/{id}/video/playback`, forwarding the request's `Range` header; responds with Immich's status (200/206) and `Content-Type`, `Content-Length`, `Content-Range`, `Accept-Ranges`, streamed (`client.send(..., stream=True)` + `StreamingResponse`, closing the upstream response when done). Unknown/expired token → 404.
  - `PAGE_CSP` gains `"media-src 'self' blob:"`.
  - Test fixture `immich_mock` in `conftest.py`: an `httpx.MockTransport` handler with a dict of assets (`{"id", "type", "ownerId", "originalFileName", "duration", "fileCreatedAt", "fileModifiedAt", "exifInfo": {"fileSizeInByte": …}}`), serving `/users/me`, `/assets/{id}`, `/assets/{id}/original` (bytes of a fixture clip), `/assets/{id}/video/playback` (honours `Range: bytes=a-b` with 206), `POST /assets` (records uploads, returns new id), and the copy/tags/stacks/albums endpoints (record calls, return `{}`/`[]`). It monkeypatches `main.client` to an `httpx.AsyncClient(transport=…, base_url=".../api")`. A `api` fixture returns `httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t")` with `WORK_DIR` set to `tmp_path`.

- [ ] **Step 1: Write the failing tests** in `tests/test_video_api.py`:
  - `test_asset_info_video_duration`: a 31.5 s video → `duration == 31.5`, `tooLong is False`; a 700 s one → `tooLong is True`.
  - `test_token_requires_video`: token for an `IMAGE` asset → 400.
  - `test_token_wrong_key`: Immich answers 404/403 for the key → the same status, no token.
  - `test_stream_forwards_range`: request `/source` with `Range: bytes=0-99` → 206, `Content-Range: bytes 0-99/<size>`, body length 100.
  - `test_stream_unknown_token` → 404.
  - `test_csp_allows_media`: `GET /` → `Content-Security-Policy` contains `media-src 'self' blob:`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_video_api.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the config, `asset_info` additions, `tokens`, the two endpoints and the CSP line in `app/main.py`.
- [ ] **Step 4: Run** `.venv/bin/pytest -v`. Expected: all pass (earlier tasks too).
- [ ] **Step 5: Commit** `git commit -am "feat(video): asset info, media tokens and playback proxy"`

---

### Task 5: Render and save jobs over HTTP

**Files:**
- Modify: `app/main.py` (extract the post-upload steps of `straighten()` at lines 564–641; add endpoints; app startup/shutdown)
- Test: `tests/test_video_api.py`

**Interfaces:**
- Consumes: `probe`, `render`, `Edit`, `VideoError` (Tasks 1–2); `JobManager`, `Job`, `key_hash`, `Tokens` (Task 3); config and `immich_mock` (Task 4).
- Produces:
  - `async def finish_copy(key: str, user: dict, info: dict, new_id: str, *, mine: bool, exif_fallback: bool) -> tuple[list[str], list[str]]` in `main.py`: the existing albums/shared links/favourite/sidecar copy, tags, other-user album adding, date/location/description update and stacking, moved verbatim from `straighten()`; returns `(warnings, albums_added)`. `straighten()` now calls it (`exif_fallback=used_fallback`). For videos, `exif_fallback=not mine` (container metadata is carried over by ffmpeg; Immich's API values are only needed for someone else's video).
  - `async def download_original(key: str, asset_id: str, info: dict, dest: Path) -> None`: if `dest` exists, touch it and return; otherwise check `shutil.disk_usage(WORK_DIR).free >= 3 * info["exifInfo"]["fileSizeInByte"]` (raise `HTTPException(507, "Not enough free space in the work folder for this video")`), then stream `/assets/{id}/original` into `dest.part` and rename.
  - `class VideoEditRequest(BaseModel)`: `assetId: str; start: float = Field(ge=0); end: float; crop: CropRect | None = None; stabilize: Literal["off","gentle","normal","strong"] = "off"`. The endpoint checks against the asset's duration: `end <= duration + 0.05`, `end - start >= 0.1`, else 400 `"The trim points are outside the video"` / `"The trimmed video is too short"`. Also 400 if the asset isn't a video or is longer than `MAX_VIDEO_SECONDS`, and 400 `"Nothing to change"` for a save with full length, no crop and `off`.
  - Header `X-Editor-Session` (required on render/save/job endpoints; 400 if missing).
  - `POST /api/video/render` → `{"jobId"}`: preview job. `POST /api/video/save` → `{"jobId"}`: save job. Both download the original inside the job (phase `"downloading"`), then `render(...)` with `preview=True/False`, phases forwarded to `job.phase/progress`. Save then uploads `job.output` (phase `"uploading"`; file name `<stem>{VIDEO_FILENAME_SUFFIX}.mp4`, MIME `video/mp4`, `fileCreatedAt`/`fileModifiedAt`/`isFavorite`/`visibility` as for photos), calls `finish_copy`, sets `job.result` to the same dict shape `straighten()` returns, then deletes the job dir.
  - `GET /api/video/job/{id}` → `Job.public()`; 404 for unknown or someone else's job.
  - `DELETE /api/video/job/{id}` → 204.
  - `GET /api/video/media/{token}/preview/{job_id}` → `FileResponse(job.output, media_type="video/mp4")` (Starlette's FileResponse answers `Range`); the token's key hash must own the job and the job must be a finished preview, else 404.
  - FastAPI lifespan starts/stops `jobs = JobManager(WORK_DIR, idle_seconds=VIDEO_IDLE_SECONDS)`.

- [ ] **Step 1: Write the failing tests** (tests poll the job endpoint until `state` is final, with a 60 s limit):
  - `test_render_rejects_bad_trim`: `end` past duration → 400 with "outside"; `start >= end` → 400; `end - start == 0.05` → 400 "too short".
  - `test_render_requires_session_header` → 400.
  - `test_render_preview_then_fetch`: render `stabilize="gentle"` on the shaky fixture → job `done`; `GET .../media/{token}/preview/{jobId}` with `Range: bytes=0-99` → 206; the file probes as H.264, height ≤ 720.
  - `test_job_owned_by_key`: polling with another key → 404.
  - `test_save_uploads_and_stacks`: save with a trim → upload recorded with filename ending `-edited.mp4`, `/assets/copy` and `POST /stacks` called with `[new_id, asset_id]`, result has `"url"` and `"mine": True`, job dir gone.
  - `test_save_nothing_to_change` → 400.
  - `test_not_enough_space`: monkeypatch `shutil.disk_usage` to report 0 free → job `failed` with the 507 message.
  - `test_photo_straighten_still_works`: existing photo save path (use a small JPEG fixture) still uploads and stacks; guards the `finish_copy` refactor.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_video_api.py -v`. Expected: new tests FAIL.
- [ ] **Step 3: Implement** in `app/main.py` per the interface; keep `/api/straighten`'s behaviour and its error for videos.
- [ ] **Step 4: Run** `.venv/bin/pytest -v`. Expected: all pass.
- [ ] **Step 5: Commit** `git commit -am "feat(video): render and save jobs, shared Immich copy steps"`

---

### Task 6: Container, compose and README

**Files:**
- Modify: `Dockerfile`, `docker-compose.yml`, `README.md`

- [ ] **Step 1:** `Dockerfile`: `RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*` before `pip install`; `RUN mkdir /work && chown nobody:nogroup /work` (a new named volume copies this ownership, so `nobody` can write); `ENV WORK_DIR=/work`.
- [ ] **Step 2:** `docker-compose.yml`: `volumes: [work:/work]` on the service and a top-level `volumes: {work: {}}` with a comment (work files for video, cleaned automatically, needs a few GB free); `pids_limit: 512` with a comment that ffmpeg starts many threads; extend the memory comment to 4K video; add the new env vars commented out with their defaults.
- [ ] **Step 3: Build and check the image:**

Run: `docker build -t immich-straighten:test . && docker run --rm --entrypoint sh immich-straighten:test -c 'ffmpeg -hide_banner -filters | grep -cE "vidstabdetect|vidstabtransform|zscale|tonemap"; ffmpeg -hide_banner -encoders | grep -cE "libx264 |libx265"; ls -ld /work'`
Expected: `4`, `2`, and `/work` owned by `nobody`.

- [ ] **Step 4: Check it runs hardened:** `docker compose up -d --build`, then open a video in the editor and render a preview; `docker compose logs` shows no permission or pids errors.
- [ ] **Step 5:** `README.md`: intro and "The editor" mention videos; a **Videos** section (trim, crop, stabilization strengths, the 720p preview and that HDR previews look dimmer than the saved file, saving renders at full quality and can take a few minutes for 4K/HDR, `-edited.mp4`, original stacked, `MAX_VIDEO_SECONDS`); Requirements gain disk space for the work volume and the CPU note; the env var table gains the new variables.
- [ ] **Step 6: Commit** `git commit -am "build: ffmpeg in the image, work volume, video docs"`

---

### Task 7: Video mode in the editor: live trim and crop

**Files:**
- Modify: `app/static/index.html`

**Interfaces:**
- Consumes: `GET /api/asset/{id}` (`type`, `duration`, `tooLong`), `POST /api/video/token`, `/api/video/media/{token}/source` (Task 4).
- Produces (used by Task 8):
  - `state.video`: `null` for photos, else `{ el: HTMLVideoElement, token: string, duration: number, fps: number, start: number, end: number, stabilize: 'off'|'gentle'|'normal'|'strong', preview: null | { jobId, url }, previewStale: boolean, showPreview: boolean }`. `fps` is a fixed 30 for frame stepping (the browser doesn't expose it).
  - `function videoEdit() -> {assetId, start, end, crop, stabilize}`: the request body for render/save (`crop` is `state.crop` or omitted).
  - `function markVideoChanged()`: sets `previewStale = true`, `showPreview = false`, and refreshes the buttons; called on every trim, crop or stabilization change.
  - `const editorSession`: `crypto.randomUUID()` once per page load, sent as `X-Editor-Session`.

Behaviour (spec, "The editor for a video"):
- `openAsset`: for `type === 'VIDEO'`, refuse with the message if `tooLong`; otherwise get a token, create a `<video>` with sound on (`playsInline`, `preload="auto"`, `src` = source URL), and wait for `loadedmetadata`. Photo-only controls (angle dial, 90° turns, level, perspective, grid stays) are hidden; the video controls bar is shown. A video that fails to load (`error` event) shows "Your browser can't play this video, or Immich has no playable version of it yet."
- Generalise the photo media size: `frameDims()` and `draw()` use `mediaSize()` → `[naturalWidth, naturalHeight]` for photos, `[videoWidth, videoHeight]` for videos (browsers already apply the rotation flag, so these are the displayed size). With `fine = 0` and `quarter = 0`, the crop box, aspect presets, handles and "Show cropped edges" work unchanged.
- Redraw with `requestVideoFrameCallback` (fallback `requestAnimationFrame`) while playing, and on `seeked`.
- Loop: when `currentTime >= end`, seek to `start`.
- Timeline bar under the stage: clip-length track, shaded trimmed-out parts, draggable start/end handles (min gap 0.1 s), playhead, click/drag to seek; start/end/length shown as `m:ss.t`.
- Keys in video mode (handled before the photo switch; photo keys unchanged): Space play/pause; ←/→ ±1/30 s, Shift ±1 s (pauses); `I` start = playhead; `O` end = playhead; `C` crop; `S` cycle stabilization; `Enter` render preview (Task 8); `E` edges; `G` grid; `R` reset (full length, no crop, `off`); hold `\` shows the source uncropped (reuse `state.original`; in video mode `O` is not an original key). `renderKeys()` lists this set for videos.

- [ ] **Step 1:** Add the markup (timeline, video controls bar with Play, Set start, Set end, length, Crop, Aspect, Stabilize four-way, Render preview, Save as new video) and CSS; hide/show per mode in `syncControls()`.
- [ ] **Step 2:** Implement the behaviour above.
- [ ] **Step 3: Syntax check:** extract the inline script and run `node --check` (as done for the photo "hold O" change). Expected: no output, exit 0.
- [ ] **Step 4: Check in a browser** against a real Immich with `docker compose up -d --build`, for each of: the Canon 100D MOV, an OM-5 4K clip, a portrait phone video, an HDR iPhone clip:
  - it opens, plays, and portrait shows upright;
  - dragging start/end loops only that part; `I`/`O` set them at the playhead;
  - the crop box and aspect presets work over the playing video; edges off shows the cropped result filling the stage;
  - scrubbing and seeking past the first few seconds works (Range proxy);
  - photos still open and edit exactly as before, including hold `O` for the original.
- [ ] **Step 5: Commit** `git commit -am "feat(video): editor video mode with live trim and crop"`

---

### Task 8: Preview render, save and progress in the editor

**Files:**
- Modify: `app/static/index.html`

**Interfaces:**
- Consumes: `state.video`, `videoEdit()`, `markVideoChanged()`, `editorSession` (Task 7); `POST /api/video/render`, `POST /api/video/save`, `GET/DELETE /api/video/job/{id}`, `/api/video/media/{token}/preview/{jobId}` (Task 5).

Behaviour:
- `async function runJob(kind: 'render'|'save') -> object`: POSTs `videoEdit()` with `X-Editor-Session`, polls `GET /api/video/job/{id}` every 1 s while showing the progress overlay (reuse `#busy`, with the phase text and a percent bar; the busy text is per action, so photos keep "Straightening the full-resolution photo…"), resolves with the final job, throws with `job.error` if `failed`. A Cancel button on the overlay sends `DELETE` (preview only; for a save the button is hidden).
- **Render preview** button: visible only when `stabilize !== 'off'`, enabled when `previewStale`. On done: `preview = {jobId, url}`, `previewStale = false`, `showPreview = true`; the stage plays the preview file (no crop overlay, timeline spans the preview's length) with an "Edit" / "Preview" toggle. Whether the source is HDR is only known after the server probes the original, so the render job's `result` is `{"hdr": bool}`; when true, show "HDR video: the preview is shown in standard range; the saved video keeps HDR" under the stage.
- **Save as new video**: enabled when `stabilize === 'off'` (and something changed), or when a non-stale preview exists. Shows the save progress, then the existing `#done` view using `res` like the photo save; "Adjust again" returns to the editor with the settings kept.
- Leaving the editor or opening another asset sends `DELETE` for a running preview job.
- Any error 401 → `showSetup(...)` as for photos.

- [ ] **Step 1:** Make the render job's `result` `{"hdr": bool}` in `app/main.py` and add `assert job["result"] == {"hdr": False}` to `test_render_preview_then_fetch`; run `.venv/bin/pytest -v`, expected all pass.
- [ ] **Step 2:** Implement `runJob`, the buttons' enabling rules, the preview playback toggle, the HDR note, cancel, and cleanup on leave.
- [ ] **Step 3: Syntax check** as in Task 7. Expected: exit 0.
- [ ] **Step 4: Check in a browser** with the same four clips:
  - stabilize `normal` → Render preview shows phases and progress, then plays the stabilized 720p clip; changing trim/crop/strength greys out Save until re-rendered;
  - closing the tab during a preview render: after ~2 min `docker compose logs` shows the job cancelled and its folder is gone;
  - Save with stabilization off works without a preview; with it on, after the preview; the new video is in Immich, plays, has the right date (and GPS for the phone clip), is in the same albums, the original stacked under it;
  - the HDR iPhone clip shows the HDR note, and the saved file is HEVC 10-bit HLG (`ffprobe` the downloaded file);
  - a 4K OM-5 save completes within the 3 GB limit (`docker stats` during the save).
- [ ] **Step 5: Commit** `git commit -am "feat(video): render preview, save with progress"`
