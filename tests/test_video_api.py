import pytest

from tests.conftest import GOOD_KEY, IMAGE_ID, LONG_VIDEO_ID, USER_ID as GOOD_USER, VIDEO_ID

H = {"X-Immich-Key": GOOD_KEY}

pytestmark = pytest.mark.asyncio


async def test_asset_info_video_duration(api):
    r = await api.get(f"/api/asset/{VIDEO_ID}", headers=H)
    assert r.status_code == 200
    assert r.json()["duration"] == 31.5
    assert r.json()["tooLong"] is False
    r = await api.get(f"/api/asset/{LONG_VIDEO_ID}", headers=H)
    assert r.json()["duration"] == 700.0
    assert r.json()["tooLong"] is True


async def test_token_requires_video(api):
    r = await api.post("/api/video/token", json={"assetId": IMAGE_ID}, headers=H)
    assert r.status_code == 400


async def test_token_wrong_key(api, immich_mock):
    immich_mock.bad_keys["bad"] = 404
    r = await api.post("/api/video/token", json={"assetId": VIDEO_ID}, headers={"X-Immich-Key": "bad"})
    assert r.status_code == 404
    assert "token" not in r.json()
    immich_mock.bad_keys["bad2"] = 403
    r = await api.post("/api/video/token", json={"assetId": VIDEO_ID}, headers={"X-Immich-Key": "bad2"})
    assert r.status_code == 403


async def test_stream_forwards_range(api, immich_mock):
    token = (await api.post("/api/video/token", json={"assetId": VIDEO_ID}, headers=H)).json()["token"]
    r = await api.get(f"/api/video/media/{token}/source", headers={"Range": "bytes=0-99"})
    assert r.status_code == 206
    assert r.headers["content-range"] == f"bytes 0-99/{len(immich_mock.clip)}"
    assert len(r.content) == 100


async def test_stream_full(api, immich_mock):
    token = (await api.post("/api/video/token", json={"assetId": VIDEO_ID}, headers=H)).json()["token"]
    r = await api.get(f"/api/video/media/{token}/source")
    assert r.status_code == 200
    assert r.content == immich_mock.clip


async def test_stream_unknown_token(api):
    r = await api.get("/api/video/media/nope/source")
    assert r.status_code == 404


async def test_csp_allows_media(api):
    r = await api.get("/")
    assert "media-src 'self' blob:" in r.headers["content-security-policy"]


# --------------------------------------------------------------------------- render and save jobs

import asyncio
import io
from collections import namedtuple

from PIL import Image

from app.jobs import JobManager
from tests.conftest import ffprobe_stream

S = {**H, "X-Editor-Session": "session-1"}
FINAL = ("done", "failed", "cancelled")


@pytest.fixture
async def video_jobs(api, tmp_path, monkeypatch):
    from app import main

    manager = JobManager(tmp_path, idle_seconds=1800)
    monkeypatch.setattr(main, "jobs", manager)
    await manager.start()
    yield manager
    await manager.stop()


def use_clip(mock, path):
    mock.clip = path.read_bytes()
    for asset in mock.assets.values():
        asset["exifInfo"]["fileSizeInByte"] = len(mock.clip)


async def wait_job(api, job_id, headers=S, timeout=60):
    async def poll():
        while True:
            r = await api.get(f"/api/video/job/{job_id}", headers=headers)
            assert r.status_code == 200, r.text
            if r.json()["state"] in FINAL:
                return r.json()
            await asyncio.sleep(0.1)
    return await asyncio.wait_for(poll(), timeout)


async def test_render_rejects_bad_trim(api, video_jobs):
    r = await api.post("/api/video/render", json={"assetId": VIDEO_ID, "start": 0, "end": 40}, headers=S)
    assert r.status_code == 400
    assert "outside" in r.json()["detail"]
    r = await api.post("/api/video/render", json={"assetId": VIDEO_ID, "start": 5, "end": 5}, headers=S)
    assert r.status_code == 400
    r = await api.post("/api/video/render", json={"assetId": VIDEO_ID, "start": 1.0, "end": 1.05}, headers=S)
    assert r.status_code == 400
    assert "too short" in r.json()["detail"]


async def test_render_rejects_photo_and_long_video(api, video_jobs):
    r = await api.post("/api/video/render", json={"assetId": IMAGE_ID, "start": 0, "end": 1}, headers=S)
    assert r.status_code == 400
    r = await api.post("/api/video/render", json={"assetId": LONG_VIDEO_ID, "start": 0, "end": 1}, headers=S)
    assert r.status_code == 400


async def test_render_requires_session_header(api, video_jobs):
    r = await api.post("/api/video/render", json={"assetId": VIDEO_ID, "start": 0, "end": 2}, headers=H)
    assert r.status_code == 400


async def test_render_preview_then_fetch(api, video_jobs, immich_mock, clip_shaky, tmp_path):
    use_clip(immich_mock, clip_shaky)
    r = await api.post("/api/video/render", headers=S, json={
        "assetId": VIDEO_ID, "start": 0, "end": 2, "stabilize": "gentle"})
    assert r.status_code == 200, r.text
    job_id = r.json()["jobId"]
    job = await wait_job(api, job_id)
    assert job["state"] == "done", job
    assert job["result"] == {"hdr": False}

    token = (await api.post("/api/video/token", json={"assetId": VIDEO_ID}, headers=H)).json()["token"]
    r = await api.get(f"/api/video/media/{token}/preview/{job_id}", headers={"Range": "bytes=0-99"})
    assert r.status_code == 206
    assert len(r.content) == 100
    r = await api.get(f"/api/video/media/{token}/preview/{job_id}")
    assert r.status_code == 200
    out = tmp_path / "fetched.mp4"
    out.write_bytes(r.content)
    stream = ffprobe_stream(out)
    assert stream["codec_name"] == "h264"
    assert stream["height"] <= 720

    # a token for another key, or for another asset, doesn't reach the preview
    other = (await api.post("/api/video/token", json={"assetId": VIDEO_ID},
                            headers={"X-Immich-Key": "other-key"})).json()["token"]
    assert (await api.get(f"/api/video/media/{other}/preview/{job_id}")).status_code == 404
    immich_mock.add_asset("44444444-4444-4444-8444-444444444444", "VIDEO")
    wrong = (await api.post("/api/video/token", json={"assetId": "44444444-4444-4444-8444-444444444444"},
                            headers=H)).json()["token"]
    assert (await api.get(f"/api/video/media/{wrong}/preview/{job_id}")).status_code == 404


async def test_job_owned_by_key(api, video_jobs):
    r = await api.post("/api/video/render", json={"assetId": VIDEO_ID, "start": 0, "end": 1}, headers=S)
    job_id = r.json()["jobId"]
    other = {"X-Immich-Key": "other-key", "X-Editor-Session": "session-1"}
    assert (await api.get(f"/api/video/job/{job_id}", headers=other)).status_code == 404
    assert (await api.delete(f"/api/video/job/{job_id}", headers=other)).status_code == 404
    assert (await api.get("/api/video/job/nope", headers=S)).status_code == 404
    r = await api.delete(f"/api/video/job/{job_id}", headers=S)
    assert r.status_code == 204
    job = await wait_job(api, job_id)
    assert job["state"] in ("cancelled", "done")  # a quick render can finish first
    assert not (video_jobs.jobs_dir / job_id).exists()


async def test_save_uploads_and_stacks(api, video_jobs, immich_mock):
    r = await api.post("/api/video/save", headers=S, json={"assetId": VIDEO_ID, "start": 0.5, "end": 2.0})
    assert r.status_code == 200, r.text
    job_id = r.json()["jobId"]
    job = await wait_job(api, job_id)
    assert job["state"] == "done", job
    assert len(immich_mock.uploads) == 1
    assert b'filename="MVI_0001-edited.mp4"' in immich_mock.uploads[0]["body"]
    assert b"Content-Type: video/mp4" in immich_mock.uploads[0]["body"]
    new_id = job["result"]["newId"]
    assert ("PUT", "/assets/copy") in immich_mock.calls
    assert ("POST", "/stacks") in immich_mock.calls
    stack = [c for c in immich_mock.requests if c[1] == "/stacks"][0]
    assert stack[2] == {"assetIds": [new_id, VIDEO_ID]}
    assert "url" in job["result"]
    assert job["result"]["mine"] is True
    assert job["result"]["warnings"] == []
    assert not (video_jobs.jobs_dir / job_id).exists()


async def test_save_reports_quality(api, video_jobs, immich_mock):
    r = await api.post("/api/video/save", headers=S,
                       json={"assetId": VIDEO_ID, "start": 0.5, "end": 2.0, "quality": "medium"})
    q = (await wait_job(api, r.json()["jobId"]))["result"]["quality"]
    assert q["preset"] == "medium" and q["encoder"] == "libx264" and q["crf"] == 22
    assert q["bitrate"] > 0 and q["originalBitrate"] > 0 and q["bytes"] > 0
    r = await api.post("/api/video/save", headers=S,
                       json={"assetId": VIDEO_ID, "start": 0.5, "end": 2.0, "quality": "auto"})
    q = (await wait_job(api, r.json()["jobId"]))["result"]["quality"]
    assert q["preset"] == "auto" and q["targetBitrate"] > 0 and "crf" not in q


async def test_save_nothing_to_change(api, video_jobs):
    r = await api.post("/api/video/save", headers=S, json={"assetId": VIDEO_ID, "start": 0, "end": 31.5})
    assert r.status_code == 400
    assert r.json()["detail"] == "Nothing to change"


async def test_not_enough_space(api, video_jobs, monkeypatch):
    import shutil
    Usage = namedtuple("Usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda path: Usage(1, 1, 0))
    r = await api.post("/api/video/render", headers=S, json={"assetId": VIDEO_ID, "start": 0, "end": 1})
    job = await wait_job(api, r.json()["jobId"])
    assert job["state"] == "failed"
    assert job["error"] == "Not enough free space in the work folder for this video"
    assert not any(video_jobs.originals_dir.iterdir())


async def test_photo_straighten_still_works(api, immich_mock):
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (200, 100, 50)).save(buf, "JPEG")
    immich_mock.clip = buf.getvalue()
    r = await api.post("/api/straighten", json={"assetId": IMAGE_ID, "angle": 5}, headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mine"] is True and body["warnings"] == []
    assert b'filename="IMG_0001-straightened.jpg"' in immich_mock.uploads[0]["body"]
    assert ("PUT", "/assets/copy") in immich_mock.calls
    stack = [c for c in immich_mock.requests if c[1] == "/stacks"][0]
    assert stack[2] == {"assetIds": [body["newId"], IMAGE_ID]}


async def test_photo_save_reports_quality_and_albums(api, immich_mock):
    immich_mock.clip = _photo()
    immich_mock.albums = [{"id": "a2", "albumName": "Trip"}, {"id": "a1", "albumName": "Best"}]
    r = await api.post("/api/straighten", json={"assetId": IMAGE_ID, "angle": 5, "quality": "auto"}, headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["albumsAdded"] == ["Best", "Trip"]
    # the albums are asked for the new copy, after Immich copied them
    assert ("GET", "/albums") in immich_mock.calls
    q = body["quality"]
    assert q["preset"] == "auto" and q["format"] == "jpeg" and 60 <= q["jpegQuality"] <= 98
    assert q["bytes"] <= q["originalBytes"]


async def test_photo_albums_unknown_without_album_read(api, immich_mock):
    immich_mock.clip = _photo((200, 150))
    immich_mock.albums_status = 403
    r = await api.post("/api/straighten", json={"assetId": IMAGE_ID, "angle": 5}, headers=H)
    body = r.json()
    assert body["albumsAdded"] is None and body["warnings"] == []
    assert body["quality"] == {"preset": "high", "format": "jpeg", "jpegQuality": 95,
                               "bytes": body["quality"]["bytes"], "originalBytes": len(immich_mock.clip)}


async def test_second_edit_joins_the_existing_stack(api, immich_mock):
    # the first edit made "copy-1" the main asset, with the original under it
    immich_mock.clip = _photo((200, 150))
    immich_mock.assets[IMAGE_ID]["stack"] = {"id": "s1", "primaryAssetId": "copy-1", "assetCount": 2}
    r = await api.post("/api/straighten", json={"assetId": IMAGE_ID, "angle": 5}, headers=H)
    stack = [c for c in immich_mock.requests if c[1] == "/stacks"][0]
    assert stack[2] == {"assetIds": [r.json()["newId"], IMAGE_ID, "copy-1"]}


async def test_editing_the_main_copy_stacks_once(api, immich_mock):
    immich_mock.clip = _photo((200, 150))
    immich_mock.assets[IMAGE_ID]["stack"] = {"id": "s1", "primaryAssetId": IMAGE_ID, "assetCount": 2}
    r = await api.post("/api/straighten", json={"assetId": IMAGE_ID, "angle": 5}, headers=H)
    stack = [c for c in immich_mock.requests if c[1] == "/stacks"][0]
    assert stack[2] == {"assetIds": [r.json()["newId"], IMAGE_ID]}


async def test_albums_off_for_own_photo(api, immich_mock):
    immich_mock.clip = _photo((200, 150))
    immich_mock.albums = [{"id": "a1", "albumName": "Best"}]
    r = await api.post("/api/straighten", json={"assetId": IMAGE_ID, "angle": 5, "albums": False}, headers=H)
    body = r.json()
    assert body["albums"] is False and body["albumsAdded"] == []
    copy = [c for c in immich_mock.requests if c[1] == "/assets/copy"][0]
    assert copy[2]["albums"] is False and copy[2]["sharedLinks"] is True and copy[2]["favorite"] is True
    assert ("GET", "/albums") not in immich_mock.calls
    assert ("POST", "/stacks") in immich_mock.calls


async def test_albums_off_for_someone_elses_video(api, video_jobs, immich_mock):
    immich_mock.assets[VIDEO_ID]["ownerId"] = "someone-else"
    immich_mock.albums = [{"id": "a1", "albumName": "Shared", "ownerId": GOOD_USER}]
    r = await api.post("/api/video/save", headers=S,
                       json={"assetId": VIDEO_ID, "start": 0.5, "end": 2.0, "albums": False})
    result = (await wait_job(api, r.json()["jobId"]))["result"]
    assert result["albums"] is False and result["albumsAdded"] == []
    assert not any(m == "PUT" and p.startswith("/albums/") for m, p in immich_mock.calls)


async def test_albums_on_by_default_for_someone_elses_video(api, video_jobs, immich_mock):
    immich_mock.assets[VIDEO_ID]["ownerId"] = "someone-else"
    immich_mock.albums = [{"id": "a1", "albumName": "Shared", "ownerId": GOOD_USER}]
    r = await api.post("/api/video/save", headers=S, json={"assetId": VIDEO_ID, "start": 0.5, "end": 2.0})
    result = (await wait_job(api, r.json()["jobId"]))["result"]
    assert result["albums"] is True and ("PUT", "/albums/a1/assets") in immich_mock.calls


async def test_straighten_refuses_video(api):
    r = await api.post("/api/straighten", json={"assetId": VIDEO_ID, "angle": 5}, headers=H)
    assert r.status_code == 400
    assert "videos" in r.json()["detail"]


# --------------------------------------------------------------------------- durations Immich doesn't know yet

ZERO_ID = "55555555-5555-4555-8555-555555555555"


async def test_unknown_duration_still_renders(api, video_jobs, immich_mock):
    # Immich says 0 until its metadata job has run; the probed file decides instead
    immich_mock.add_asset(ZERO_ID, "VIDEO", duration="0:00:00.00000")
    r = await api.get(f"/api/asset/{ZERO_ID}", headers=H)
    assert r.json()["duration"] is None and r.json()["tooLong"] is False
    r = await api.post("/api/video/render", headers=S, json={"assetId": ZERO_ID, "start": 0, "end": 2})
    assert r.status_code == 200, r.text
    job = await wait_job(api, r.json()["jobId"])
    assert job["state"] == "done", job


async def test_end_just_past_file_is_clamped(api, video_jobs, immich_mock):
    # Immich says 31.5 s but the 3 s file decides; an end within a second of it means "to the end"
    r = await api.post("/api/video/save", headers=S, json={"assetId": VIDEO_ID, "start": 1.0, "end": 3.6})
    assert r.status_code == 200, r.text
    job = await wait_job(api, r.json()["jobId"])
    assert job["state"] == "done", job
    # far past the file's end is still an error
    immich_mock.add_asset(ZERO_ID, "VIDEO", duration="0:00:00.00000")
    r = await api.post("/api/video/render", headers=S, json={"assetId": ZERO_ID, "start": 0, "end": 10})
    job = await wait_job(api, r.json()["jobId"])
    assert job["state"] == "failed"
    assert "outside" in job["error"]


# --------------------------------------------------------------------------- playback proxy

async def test_stream_closes_upstream_and_asks_for_identity(api, immich_mock):
    token = (await api.post("/api/video/token", json={"assetId": VIDEO_ID}, headers=H)).json()["token"]
    r = await api.get(f"/api/video/media/{token}/source")
    assert r.status_code == 200
    path = f"/assets/{VIDEO_ID}/video/playback"
    assert immich_mock.headers[path]["accept-encoding"] == "identity"
    assert immich_mock.closed.count(path) == 1


# --------------------------------------------------------------------------- free-space check without a size

async def test_space_check_falls_back_to_content_length(api, video_jobs, immich_mock, monkeypatch):
    import shutil
    Usage = namedtuple("Usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda path: Usage(1, 1, 0))
    immich_mock.assets[VIDEO_ID]["exifInfo"] = {}
    r = await api.post("/api/video/render", headers=S, json={"assetId": VIDEO_ID, "start": 0, "end": 1})
    job = await wait_job(api, r.json()["jobId"])
    assert job["state"] == "failed"
    assert job["error"] == "Not enough free space in the work folder for this video"
    assert not any(video_jobs.originals_dir.iterdir())


async def test_unknown_size_downloads_anyway(api, video_jobs, immich_mock):
    immich_mock.assets[VIDEO_ID]["exifInfo"] = {"fileSizeInByte": 0}
    immich_mock.send_length = False
    r = await api.post("/api/video/render", headers=S, json={"assetId": VIDEO_ID, "start": 0, "end": 1})
    job = await wait_job(api, r.json()["jobId"])
    assert job["state"] == "done", job


# --------------------------------------------------------------------------- no writable work folder

async def test_unwritable_work_dir_keeps_photos_working(api, immich_mock, tmp_path, monkeypatch, caplog):
    from app import main

    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setattr(main, "WORK_DIR", blocker / "work")
    async with main.lifespan(main.app):
        assert main.jobs is None
        assert "Video editing disabled" in caplog.text
        assert (await api.get("/healthz")).status_code == 200
        assert (await api.get(f"/api/asset/{IMAGE_ID}", headers=H)).status_code == 200
        r = await api.post("/api/video/render", headers=S, json={"assetId": VIDEO_ID, "start": 0, "end": 1})
        assert r.status_code == 503
        assert r.json()["detail"] == "Video editing needs a writable work volume (see the README)"
        assert (await api.get("/api/video/job/x", headers=S)).status_code == 503
        buf = io.BytesIO()
        Image.new("RGB", (64, 48), (200, 100, 50)).save(buf, "JPEG")
        immich_mock.clip = buf.getvalue()
        r = await api.post("/api/straighten", json={"assetId": IMAGE_ID, "angle": 5}, headers=H)
        assert r.status_code == 200, r.text
    assert main.jobs is None


def _photo(size=(1200, 800)) -> bytes:
    import io
    from PIL import Image, ImageDraw
    img = Image.effect_noise(size, 40).convert("RGB")
    ImageDraw.Draw(img).rectangle((100, 100, 600, 500), fill=(200, 60, 30))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=75)
    return out.getvalue()


async def test_auto_jpeg_quality_matches_original_size():
    from app.main import straighten_image
    original = _photo()
    data, ext, _, _, q = straighten_image(original, None, 0.0, (-0.5, -0.5, 0.5, 0.5), None, "auto")
    assert ext == ".jpg" and 0.8 < len(data) / len(original) <= 1.0
    high, _, _, _, hq = straighten_image(original, None, 0.0, (-0.5, -0.5, 0.5, 0.5), None, "high")
    assert len(high) > len(data) and hq == 95 and 60 <= q < 95
    # a crop to a quarter of the pixels aims at a quarter of the size
    quarter, _, _, size, _ = straighten_image(original, None, 0.0, (-0.25, -0.25, 0.25, 0.25), None, "auto")
    assert size == (600, 400) and len(quarter) <= len(original) / 4 * 1.05
