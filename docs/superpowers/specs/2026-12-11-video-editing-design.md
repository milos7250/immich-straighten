# Video editing: crop, trim and stabilize

Status: approved · 2026-12-11

## Intent

The editor opens only photos today; a video stops at "This is a video". The owner shoots
short clips (around 30 seconds) on a Canon EOS 100D (8-bit 1080p H.264), and it should also
work for an OM System OM-5 (4K H.264, optionally OM-Log400) and for Android and iPhone videos
(often HEVC, often HDR, often portrait). The owner wants to fix some of them before they sit in
Immich: **shorten** some, **stabilize** some (handheld shake), some both, and sometimes
**crop the frame**. They want to **see the whole edited video before it is saved** to Immich.

The result is handled like an edited photo already is: a new video in Immich, the
original left untouched and stacked under it, with albums, tags, favourite, archive status,
shared links and sidecar carried over.

## Goals

- Open a video asset in the existing editor (same URL `?asset=<id>`, same Immich hotkey).
- **Trim:** set a start and an end point.
- **Crop:** the same crop box and aspect presets as for photos, drawn over the playing video.
- **Stabilize:** on or off, with a strength setting.
- **Preview:**
  - Trim and crop are previewed **live in the browser**: the video plays inside the crop box,
    looping between the trim points. No server work is needed to see them.
  - Stabilization is previewed by a **server render at reduced resolution** (about 720p) of the
    whole trimmed clip, which the user watches in the editor.
- **Save:** the server renders the full-quality video and uploads it. The preview file is not
  reused; the save always renders again at full resolution.
- Long work (renders, saves) runs in the background with a progress bar, so it is not cut off by
  reverse-proxy timeouts.

## Non-goals

- Rotation (fine angle or 90° turns), perspective, and "level by line" for videos.
- Audio editing beyond keeping the audio in step with the trim.
- Splitting or joining clips, multiple cut segments, speed changes, colour grading.
- Live Photo motion parts (Immich hides these; they are not opened here).
- Previewing full-resolution output before saving (the owner chose the 720p preview).

## Anti-goals (would make this a failure even if it works)

- The saved video looks different from what was previewed, other than resolution and
  encoding quality: different trim, different crop, different amount of stabilization.
- Visible quality loss on a trim-only edit compared to the DSLR original.
- Losing the capture date, so the video lands at the wrong place on the Immich timeline.
- The service holding on to large temporary files indefinitely, or filling the disk.
- Photo editing getting worse or slower.

## Constraints (from the current project)

- **Stack:** FastAPI + httpx backend (`app/main.py`), one static page with an inline script
  (`app/static/index.html`). Processing today is Pillow only; there are no video tools in the image.
- **Docker hardening** in `docker-compose.yml`: read-only root, `/tmp` is a 64 MB tmpfs, `pids_limit: 100`,
  `mem_limit: 3g`, all capabilities dropped, runs as `nobody`. Video needs:
  - a writable work directory big enough for a DSLR original plus outputs (a 30 s 4K clip at
    ~100 Mbit/s is ~400 MB). A tmpfs would count against the memory limit, so use a **named volume**.
  - a higher `pids_limit`: the pids limit counts threads, and ffmpeg/x264 start many.
- **Content-Security-Policy** in `main.py` is `default-src 'none'` with no `media-src`, so a
  `<video>` element is blocked today. Add `media-src 'self' blob:`.
- The browser sends the user's Immich API key on every request; the service never stores it.
  Background jobs must not outlive the need for the key, and one user must not be able to see
  or fetch another user's job or files.
- Developed against Immich v3.4.

## Approaches considered

- **A. Render once at full quality, watch it, save that file.** What you see is exactly what is
  uploaded, one wait per version. Every look at stabilization costs a full-quality render.
- **B. Low-resolution preview render, full render on save.** Faster to try settings; two waits,
  and the full-quality result is first seen in Immich. **← chosen**
- **C. Live preview for trim/crop, server only for stabilization.** A shortcut, not a full approach.
  **← chosen, combined with B**

**Picked: B with the C shortcut.** The owner preferred faster previews over seeing the exact
final file. With stabilization off, the live browser preview is already faithful, so no preview
render is needed: Save goes straight to the full render and upload.

## The design

### Processing: ffmpeg in the container

- Install Debian's `ffmpeg` in the image; it is built with **libvidstab** (`vidstabdetect` /
  `vidstabtransform`), **libx264**, **libx265** and **zimg** (`zscale`, for tone-mapping the HDR
  preview). The builder confirms each is present in the image actually built.
- One pipeline, used for both preview and save, differing only in output size and encoder speed:
  1. **Trim** to `[start, end]`, frame-accurate (decode and re-encode, not a stream copy).
  2. **Stabilize** (if on): two passes. Pass 1 `vidstabdetect` writes motion data for the trimmed
     range; pass 2 `vidstabtransform` smooths it, zooming in just enough to hide moving edges.
  3. **Crop** to the user's box (if any). The crop box is given in fractions of the frame, so it
     means the same at 720p and at full resolution.
  4. **Encode** in MP4 with `+faststart`; audio re-encoded to AAC, trimmed to the same range
     (DSLR audio is often PCM, which MP4 can't hold). The video format follows the source:
     - **SDR sources** (Canon 100D, OM-5 including OM-Log400, most Android): H.264 (libx264), 8-bit yuv420p.
       Log footage is kept as recorded; no colour conversion.
     - **HDR sources** (HLG or PQ transfer, e.g. iPhone's default HEVC, Android HDR10/HDR10+):
       **HEVC (libx265), 10-bit, with the colour primaries, transfer and matrix tags of the source
       carried over**, tagged `hvc1` so Apple devices and Immich play it. Dolby Vision metadata is
       dropped; iPhone Dolby Vision is HLG-compatible, so the result is plain HLG and looks the same.
       *Decided by the owner: keep HDR, accepting slower saves.*
     - **Preview:** always H.264 8-bit SDR, scaled to ~720p tall, fast preset, moderate quality, because
       desktop browsers (Linux especially) often can't play HDR HEVC. HDR sources are tone-mapped for
       the preview, so it is dimmer and flatter than the saved file; the editor says so in a line
       under the preview. Trim, crop and stabilization still match the saved file.
     - **Save:** original resolution (after crop), quality high enough that a trim-only edit shows no
       visible loss against the original.
  5. **Metadata:** carry over the container metadata from the original: creation time, and phone
     tags such as Apple's QuickTime location, make and model (`-movflags use_metadata_tags`),
     so Immich keeps the date and place. Whatever doesn't survive is set through the Immich API
     afterwards, as is done for photos today.
  6. **Phone quirks:**
     - **Rotation:** phones store portrait video as landscape with a rotation flag. The editor's
       crop and the output work on the frame as displayed (upright); the output is written upright
       with no rotation flag.
     - **Variable frame rate:** phone clips often change frame rate mid-clip. Trim points are times,
       not frame numbers, and the output keeps the source's timing (no forced constant frame rate),
       so audio stays in sync.
- **Stabilization strength** is three levels (Gentle / Normal / Strong), mapped to `vidstab`
  smoothing and shakiness values. The same level gives the same smoothing at 720p and full size.

### Background jobs

- New endpoints, all requiring the API key header:
  - `POST /api/video/render`: settings (asset, trim, crop, stabilize + strength) → job id.
    Starts a preview render.
  - `POST /api/video/save`: the same settings → job id. Full render, then upload and the
    album/tag/stack steps.
  - `GET /api/video/job/{id}`: state (queued / running / done / failed), phase
    ("downloading", "analysing motion", "encoding", "uploading"), percent, error, and the save result
    (the same shape `/api/straighten` returns today).
  - `GET /api/video/job/{id}/file`: the rendered preview, with HTTP Range support so the
    `<video>` element can seek.
  - `DELETE /api/video/job/{id}`: cancel and clean up.
- Jobs live in memory, keyed to a hash of the API key, so only the user who started a job can
  see or fetch it.
- **One render runs at a time;** others queue. Video encoding uses every core, and two 4K
  renders would compete for the 3 GB limit.
- Progress comes from ffmpeg's `-progress` output against the trimmed duration.
- **Cleanup:** the work files of a job are deleted when it is cancelled, when a newer render from
  the same editor replaces it, after a save finishes, after an idle timeout (about 30 minutes), and
  on startup.
- The original is downloaded once per job from Immich (`/assets/{id}/original`) into the work
  volume. A follow-up job on the same asset may reuse the download while it's there.

### The editor for a video

```
┌──────────────────────────────────────────────────────────┐
│                                                          │
│        [ video, playing inside the crop box ]            │
│                                                          │
├──────────────────────────────────────────────────────────┤
│  ▶  0:04.2 ├──[████████████████████]──────┤  0:31.0      │
│            start ▲                  ▲ end                │
│  [Set start (I)] [Set end (O)]  Length 0:21.3            │
│  [Crop]  Aspect [Free ▾]  [Stabilize: Off|Gentle|Normal|Strong] │
│  [Render preview]   [Save as new video]                  │
└──────────────────────────────────────────────────────────┘
```

- **Source for the live preview:** Immich's playback stream (`/assets/{id}/video/playback`),
  proxied through this service with Range support. Immich already transcodes it to something
  browsers can play, which matters for HEVC DSLR files.
- **Timeline:** a bar the length of the clip with draggable start and end handles, a playhead,
  click to seek, and buttons/keys to set start or end at the playhead. Playback loops between the
  two. Length shown.
- **Crop:** the photo crop box and aspect presets, drawn on a canvas over the `<video>`, with the
  same drag behaviour as for photos.
- **Stabilize:** a four-way choice (Off, Gentle, Normal, Strong).
- **Render preview:** shown only when stabilization is on. It runs the preview job with a progress bar,
  then plays the result in place of the live view, with a toggle back to "Edit". Changing any
  setting marks the preview out of date.
- **Save as new video:** runs the save job with a progress bar, then shows the existing "done"
  screen.
- **Keyboard:** Space play/pause, ←/→ step a frame (Shift: 1 s), I and O set start and end at the
  playhead, C crop, S cycle stabilization, Enter render preview. The photo "hold O for original"
  key would clash with O; for videos, **hold `\`** shows the uncropped, untrimmed source.
  The shortcut list under the controls shows the video set.

### Saving to Immich

The same as for photos (`/api/straighten`), reusing that code rather than copying it:
upload as a new asset with the original's `fileCreatedAt` / `fileModifiedAt`; for your own video
copy albums, shared links, favourite, sidecar and tags, then stack the original under the new video;
for someone else's video, add it to the albums you may add to and set date, location and
description. File name `<name>-edited.mp4`, with the suffix configurable like the photo one.

### Configuration and docs

- Compose: a named volume for the work directory, a higher `pids_limit`, and a comment on
  memory and CPU for 4K video. Optional env vars for the preview height and the save quality.
- README: a "Videos" section (what can be edited, the preview, how long a render takes) and the
  new requirements (disk space for the work volume).

## My calls (the owner can overrule)

- **Save is enabled only after a preview has been rendered for the current settings, when
  stabilization is on.** The owner wants to see the whole video before saving. With stabilization
  off, Save is always enabled.
- **Order: stabilize, then crop.** Stabilizing the full frame lets the stabilizer use pixels outside
  the crop box, so the crop loses less to the stabilizer's zoom. The crop box drawn in the live
  view is on the unstabilized video, so with stabilization on the framing can move slightly; the
  rendered preview shows the real result.
- SDR output is H.264 MP4, whatever the original codec (an SDR HEVC phone clip becomes H.264).
  It plays everywhere, Immich included. Only HDR sources get HEVC.
- Three strength levels instead of numeric sliders.
- One render at a time.
- A video suffix of `-edited` instead of `-straightened`.
- **How the `<video>` element authenticates.** A `<video src>` can't send the key header. The
  editor asks for a **media token**: a POST with the key header returns a random token that the
  server maps, in memory only, to the key hash and one asset or job, valid for about an hour. The
  playback proxy and the preview file URLs carry that token in the path. Nothing is written to disk
  or to cookies. The key is held in memory for the token's lifetime, as it already is for a running job.
- **Closing the tab.** A **save** that has started runs to the end on its own (upload, albums,
  tags, stack), so you never get a half-finished video in Immich. A **preview render** stops and
  is cleaned up when the editor stops polling for about 2 minutes. "The same editor" means the
  same browser tab: each editor gets a random session id that it sends with every job.
- **Size limits.** Videos longer than `MAX_VIDEO_SECONDS` (default 600) are refused with a clear
  message. Before downloading, the server checks that the work volume has room for about 3× the
  original's size, and refuses if it doesn't.

## Left to the builder

- Exact ffmpeg filter values (vidstab settings per strength, CRF and presets), checked against
  a real shaky DSLR clip.
- Whether the preview pass's motion analysis can be reused for the save (it only can if the
  result matches the full-resolution analysis); otherwise analyse again at full size.
- Polling interval, the progress UI, and how the timeline is drawn.
- Mapping trim points chosen on Immich's transcoded stream onto the original's timeline, and what
  to show when Immich has no playable version of a video.
- How the editor page is split between photo and video modes inside `index.html`.
