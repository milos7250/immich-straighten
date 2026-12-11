import json
import subprocess

import pytest

from app import video
from app.video import VideoError, probe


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
    p = tmp_path / "x.mp4"
    p.write_bytes(b"nope")
    with pytest.raises(VideoError):
        probe(p)


@pytest.mark.parametrize("fmt", [{}, {"duration": "N/A"}])
def test_probe_unusable_duration_is_video_error(monkeypatch, tmp_path, fmt):
    payload = {"streams": [{"codec_type": "video", "width": 640, "height": 360}], "format": fmt}
    monkeypatch.setattr(
        video.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(payload), ""),
    )
    with pytest.raises(VideoError):
        probe(tmp_path / "x.mp4")
