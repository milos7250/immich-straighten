import pytest

from tests.conftest import GOOD_KEY, IMAGE_ID, LONG_VIDEO_ID, VIDEO_ID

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
