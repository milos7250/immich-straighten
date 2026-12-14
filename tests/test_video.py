import asyncio
import json
import subprocess

import pytest
from conftest import ffprobe_stream, luma_average

from app import video
from app.main import parse_duration
from app.video import Edit, MediaInfo, VideoError, crop_filter, probe, render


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
    s = ffprobe_stream(out)
    assert (s["codec_name"], s["pix_fmt"]) == ("h264", "yuv420p")


async def test_render_without_audio(clip_noaudio, tmp_path):
    r = await render(clip_noaudio, probe(clip_noaudio), Edit(0, 1, None, "off"), tmp_path / "o.mp4",
                     preview=False, work=tmp_path, on_progress=lambda *a: None)
    assert r.has_audio is False


async def test_render_rotated_clip_is_upright(clip_rotated, tmp_path):
    out = tmp_path / "o.mp4"
    r = await render(clip_rotated, probe(clip_rotated), Edit(0, 1, None, "off"), out,
                     preview=False, work=tmp_path, on_progress=lambda *a: None)
    assert (r.width, r.height, r.rotation) == (360, 640, 0)


def test_probe_full_range_clip(clip_fullrange, clip_sdr):
    assert probe(clip_fullrange).color_range == "pc"
    assert probe(clip_sdr).color_range != "pc"


async def test_render_full_range_source_is_converted_to_tv_range(clip_fullrange, tmp_path):
    out = tmp_path / "o.mp4"
    await render(clip_fullrange, probe(clip_fullrange), Edit(0, 1, None, "off"), out,
                 preview=False, work=tmp_path, on_progress=lambda *a: None)
    s = ffprobe_stream(out)
    assert s["pix_fmt"] == "yuv420p" and s.get("color_range", "tv") == "tv"
    # full-range black is Y=0; converted (not just relabelled) it becomes Y=16
    assert abs(luma_average(out) - 16) < 2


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
    s = ffprobe_stream(out)
    assert (s["codec_name"], s["codec_tag_string"], s["pix_fmt"]) == ("hevc", "hvc1", "yuv420p10le")


async def test_render_hdr_preview_is_sdr_h264(clip_hdr, tmp_path):
    out = tmp_path / "o.mp4"
    r = await render(clip_hdr, probe(clip_hdr), Edit(0, 1, None, "off"), out,
                     preview=True, work=tmp_path, on_progress=lambda *a: None)
    assert not r.hdr
    s = ffprobe_stream(out)
    assert (s["codec_name"], s["pix_fmt"]) == ("h264", "yuv420p")


async def test_render_cancel(clip_shaky, tmp_path):
    ev = asyncio.Event()
    ev.set()
    with pytest.raises(asyncio.CancelledError):
        await render(clip_shaky, probe(clip_shaky), Edit(0, 3, None, "strong"), tmp_path / "o.mp4",
                     preview=False, work=tmp_path, on_progress=lambda *a: None, cancel=ev)


# --------------------------------------------------------------------------- Immich durations

@pytest.mark.parametrize("value, expected", [
    (None, None),
    (42, None),
    ("", None),
    ("garbage", None),
    ("1:2:3:4", None),
    ("0:00:00.00000", None),
    ("0:00:31.500000", 31.5),
    ("1:00:00", 3600.0),
    ("-0:00:05", None),
    ("0:00:-5", None),
    ("0:00:nan", None),
    ("0:00:inf", None),
])
def test_parse_duration(value, expected):
    assert parse_duration(value) == expected


def _use_encoders(monkeypatch, sdr, hdr):
    monkeypatch.setattr(video, "encoders", lambda: {"sdr": sdr, "hdr": hdr})


SDR = MediaInfo(1920, 1080, 3.0, 30.0, True, False, None, None, None, 0)
HDR = MediaInfo(1920, 1080, 3.0, 30.0, True, True, "bt2020", "arib-std-b67", "bt2020nc", 0)


def test_encoder_cpu_default(monkeypatch):
    _use_encoders(monkeypatch, "libx264", "libx265")
    assert video._encoder(SDR, preview=False)[:2] == ["-c:v", "libx264"]
    assert video._encoder(HDR, preview=False)[:2] == ["-c:v", "libx265"]


def test_encoder_nvenc_h264_only(monkeypatch):
    # a Maxwell GPU such as the GTX 860M: H.264 on the GPU, 10-bit HEVC on the CPU
    _use_encoders(monkeypatch, "h264_nvenc", "libx265")
    assert video._encoder(SDR, preview=False)[:2] == ["-c:v", "h264_nvenc"]
    assert video._encoder(HDR, preview=True)[:2] == ["-c:v", "h264_nvenc"]
    assert video._encoder(HDR, preview=False)[:2] == ["-c:v", "libx265"]
    assert video._encoder(SDR, preview=False, gpu=False)[:2] == ["-c:v", "libx264"]


def test_encoder_nvenc_hevc_keeps_hdr_tags(monkeypatch):
    _use_encoders(monkeypatch, "h264_nvenc", "hevc_nvenc")
    args = video._encoder(HDR, preview=False)
    assert args[:2] == ["-c:v", "hevc_nvenc"] and "p010le" in args
    assert args[args.index("-color_trc") + 1] == "arib-std-b67"


def test_encoders_fall_back_to_cpu_without_gpu(monkeypatch):
    video.encoders.cache_clear()
    monkeypatch.setattr(video, "ENCODER", "nvenc")
    monkeypatch.setattr(video, "_nvenc_works", lambda codec, pix_fmt: codec == "h264_nvenc")
    try:
        assert video.encoders() == {"sdr": "h264_nvenc", "hdr": "libx265"}
    finally:
        video.encoders.cache_clear()


async def test_render_falls_back_to_cpu_when_gpu_encode_fails(monkeypatch, clip_sdr, tmp_path):
    # this machine has no NVIDIA GPU, so h264_nvenc fails and the CPU must take over
    _use_encoders(monkeypatch, "h264_nvenc", "libx265")
    out = tmp_path / "o.mp4"
    r = await render(clip_sdr, probe(clip_sdr), Edit(0, 1, None, "off"), out,
                     preview=False, work=tmp_path, on_progress=lambda *a: None)
    assert ffprobe_stream(out)["codec_name"] == "h264" and abs(r.duration - 1) < 0.1


def test_nvenc_check_fails_cleanly_without_gpu():
    assert video._nvenc_works("h264_nvenc", "yuv420p") is False


def test_probe_reports_video_bitrate(clip_sdr):
    assert probe(clip_sdr).video_bitrate > 0


def test_encoder_quality_presets(monkeypatch):
    _use_encoders(monkeypatch, "libx264", "libx265")
    crf = lambda args: args[args.index("-crf") + 1]
    assert crf(video._encoder(SDR, preview=False, quality="high")) == "18"
    assert crf(video._encoder(SDR, preview=False, quality="low")) == "26"
    assert crf(video._encoder(HDR, preview=False, quality="max")) == "17"
    # the preview stays quick whatever is chosen for saving
    assert crf(video._encoder(SDR, preview=True, quality="max")) == "26"
    _use_encoders(monkeypatch, "h264_nvenc", "hevc_nvenc")
    args = video._encoder(SDR, preview=False, quality="medium")
    assert args[args.index("-cq") + 1] == "25"


def test_encoder_auto_uses_bitrate(monkeypatch):
    _use_encoders(monkeypatch, "h264_nvenc", "libx265")
    args = video._encoder(SDR, preview=False, quality="auto", bitrate=4_000_000)
    assert args[args.index("-b:v") + 1] == "4000000" and "-cq" not in args
    args = video._encoder(HDR, preview=False, quality="auto", bitrate=4_000_000)
    assert args[args.index("-b:v") + 1] == "4000000" and "-crf" not in args


def test_target_bitrate_scales_with_crop():
    info = video.replace(SDR, video_bitrate=10_000_000)
    assert video.target_bitrate(info, Edit(0, 1, None, "off", "auto")) == 10_000_000
    quarter = video.target_bitrate(info, Edit(0, 1, (-0.25, -0.25, 0.25, 0.25), "off", "auto"))
    assert abs(quarter - 2_500_000) < 50_000
    assert video.target_bitrate(info, Edit(0, 1, None, "off", "high")) is None
    assert video.target_bitrate(SDR, Edit(0, 1, None, "off", "auto")) is None  # bitrate unknown
    tiny = video.replace(SDR, video_bitrate=100_000)
    assert video.target_bitrate(tiny, Edit(0, 1, None, "off", "auto")) == video.MIN_BITRATE


async def test_render_auto_matches_original_bitrate(clip_sdr, tmp_path):
    info = probe(clip_sdr)
    out = tmp_path / "o.mp4"
    r = await render(clip_sdr, info, Edit(0, 3, None, "off", "auto"), out,
                     preview=False, work=tmp_path, on_progress=lambda *a: None)
    assert 0.6 < r.video_bitrate / info.video_bitrate < 1.5
