# immich-straighten

A small web editor for [Immich](https://immich.app) photos and videos. It can straighten a photo by any angle, crop it, and fix perspective so a document shot at an angle becomes a rectangle, all with a live preview. It can also trim, crop and stabilize videos.

> [!WARNING]
> **Disclaimer:** this project was written almost entirely by Claude, Anthropic's AI coding assistant, under one person's direction. It has been tested only by that one person, on their own Immich server (v3.4). Expect rough edges, read the code before you trust it with your library, and keep backups. Originals are never modified, but the edited copies, album changes and stacks are real changes to your Immich library. Bug reports and fixes are welcome.

![The editor straightening a crooked seascape: the photo is turned by 4°, and a grid and the crop outline show what will be kept](docs/screenshot.jpg)

<sub>Sample photo: “Sea horizon in Corona Del Mar” by Austin Neill, [CC0](https://commons.wikimedia.org/wiki/File:Sea_horizon_in_Corona_Del_Mar_(Unsplash).jpg), tilted for the demo.</sub>

The original photo is never changed. When you save, the service:

1. edits the **full-resolution** original: straightens it and crops away the empty corners (keeping the aspect ratio), or applies your own crop or perspective fix,
2. uploads the result as a **new photo** (`<name>-straightened.jpg`), keeping the EXIF date, camera and GPS,
3. puts it in the **same albums** (unless you untick *Add to albums*) and shared links, with the same favourite status, archive status and tags,
4. copies the original's sidecar, so dates, locations and descriptions you changed in Immich come along,
5. **stacks the original under the new photo**, which becomes the stack's main photo. Edit the same photo again and the newest copy goes on top of that stack, with the earlier copies and the original under it.

The Saved screen then names the albums the copy went into, and the quality it was saved at (the JPEG quality, or the video's encoder and bitrate) with its file size.

You can also edit photos that someone else shared with you, through partner sharing or a shared album. The copy goes to **your own** library with the original's date, place and description. It's also added to the albums the original is in where you may add photos: your own albums, and shared albums where you're an editor. The other person's photo, albums and tags are left alone, and nothing is stacked.

## The editor

- **Angle:** slider from −45° to +45° in 0.1° steps, ±0.1° and ±1° buttons, or type the angle.
- **Level by line** (on when a photo opens): drag along something that should be level (a horizon) or upright (a wall), and the angle is set for you. It turns off after one line; press `L` to draw another.
- **⟲ / ⟳ 90°** for sideways photos.
- **Grid** overlay, and **Show cropped edges** to see what will be cut off. Turn the edges off to see exactly the result.
- **Crop:** drag the corners or edges, or drag inside to move the crop. Aspect ratio can be Free, Original, Square, 4:3, 3:2, 16:9 or 5:4, portrait or landscape. The crop can't go past the photo's edges, and it shrinks to fit if you rotate further. It also works with no rotation, as a plain crop.
- **Perspective** (keystone), for documents, signs, whiteboards and paintings shot at an angle:
  - Drag the four corners onto the document's corners, or pull a side by the bar in its middle.
  - A magnifier helps you place the corners. The arrow keys nudge the last corner by 1 px, or 10 px with Shift.
  - The document's real proportions are worked out from the perspective, or pick A4 or US Letter.
  - **Show result** (`P`) previews the stretched document.
  - This replaces the angle and crop, since the corners already decide both. The 90° buttons still work.
- **Compare with the original:** hold `O` (or `\`) to see the photo as it is in Immich, with no rotation, crop or perspective. Let go to get your edit back.
- **Quality**, next to the Save button: **Auto** (the default) makes the saved JPEG about as big as the original, for each pixel kept, so a cropped photo shrinks with its crop. Maximum, High, Medium and Low are JPEG quality 98, 95, 90 and 80. PNG photos stay lossless PNG. The page remembers your choice.
- **Add to albums**, next to the Save button: on by default. Untick it to keep the copy out of all albums; favourite, shared links, tags and the stack are still copied. The page remembers your choice, for photos and videos alike.
- **Keyboard:** the shortcuts for the current mode are listed under the controls.
- **Videos:** open a video to trim, crop and stabilize it; see Videos below.

## Videos

Open a video the same way as a photo. The original is never changed, and the edited video is saved as a new one.

- **Trim:** pick a start and an end.
- **Crop:** the same crop box and aspect ratios as for photos. Trim and crop show live in the editor.
- **Stabilize:** Off, Gentle, Normal or Strong. Stronger settings smooth more shake, and zoom in a little more to hide the moving edges.
- **Preview:** stabilization is previewed by rendering the clip at 720p on the server. This takes a while, with a progress bar. Preview of an HDR video looks dimmer than the saved file.
- **Save:** renders the full-quality video again and uploads it. This can take a few minutes for 4K or HDR clips. You can close the tab once a save has started.
- **Result:** a new `<name>-edited.mp4`, with the original's date and place, in the same albums, and the original stacked under it. The audio stays in step with the trim.
- **Format:** normal videos become H.264 MP4. HDR videos stay HDR, as 10-bit HEVC.
- **Quality**, next to the Save button: **Auto** (the default) keeps the original's bitrate, so the video is about as big per second and per pixel as the original: a trimmed clip is smaller by as much as it is shorter, a cropped one by as much as it has fewer pixels. Maximum, High, Medium and Low use a fixed quality instead (High is what earlier versions always used). A phone's HEVC video saved as H.264 at the same bitrate loses some quality, so pick High if it matters more than the size. The choice applies to the save only; previews are always quick and small.
- **HDR and stabilization:** the stabilizer works at 8-bit, so a stabilized HDR video can show slight banding. HDR videos that aren't stabilized keep their full 10-bit quality.
- **Length:** videos longer than `MAX_VIDEO_SECONDS` (10 minutes by default) are refused. They are also refused when the work volume is too full.

Videos need the `work` volume from `docker-compose.yml`, where originals and renders are kept while you edit. They are deleted automatically.

Don't need videos? Version v1.1.0 is the simpler photo-only editor (see [Install](#1-get-the-code)).

## Requirements

- **Immich** running in Docker. Developed and tested with Immich **v3.4**; older versions may lack API features this uses.
- **Docker with Compose**, on the same host as Immich, so this container can join Immich's Docker network and reach it directly.
- **An HTTPS address for the editor**, from a reverse proxy such as Traefik, Caddy or nginx. Each request carries the user's Immich API key, so don't serve it over plain HTTP outside a trusted home network.
- **About 1 GB of free RAM per save** of a 50-megapixel photo. The compose file limits the container to 3 GB.
- **Disk space for videos:** a few GB free for the `work` volume. A 30-second 4K clip is about 400 MB, and the service keeps a few copies of it while you edit.
- **A reasonably fast CPU for videos:** stabilizing and encoding run on the CPU. A 4K or HDR save can take several minutes, and a preview of a long clip takes a while too. An NVIDIA GPU can take over the encoding; see [Encoding on an NVIDIA GPU](#encoding-on-an-nvidia-gpu).
- **For RAW files:** Immich's *Generate full-size image* setting must be on (Administration → Settings → Image Settings), because this service edits Immich's full-size JPEG of a RAW photo.
- **For the optional Immich hotkey:** Traefik with the `rewritebody` plugin. Everything else works with any reverse proxy.

## Install

### 1. Get the code

```sh
git clone <this repository's URL> immich-straighten
cd immich-straighten
```

**Photos only?** If you don't need video editing, use version **v1.1.0**: `git clone --branch v1.1.0 <this repository's URL> immich-straighten`. It's the simpler photo-only editor. It has no ffmpeg, so the image is smaller, and it needs no `work` volume and less CPU. In Portainer, set the repository reference to `refs/tags/v1.1.0`.

### 2. Configure `docker-compose.yml`

Change the values marked `CHANGE ME`:

| Setting | What to put |
|---|---|
| `IMMICH_URL` | How this container reaches Immich: the Immich server's container name and port 2283, without `/api`. With Immich's standard compose file, that's `http://immich_server:2283`. |
| `IMMICH_PUBLIC_URL` | The address you open Immich at in your browser, e.g. `https://photos.example.com`. It's used for the links back to Immich. |
| `STRAIGHTEN_PUBLIC_URL` | The address this editor will have, e.g. `https://straighten.example.com`. Only the hotkey needs it. |
| `immich` network `name` | The Docker network your Immich containers are on. With Immich's standard compose file in a folder named `immich`, that's `immich_default`. Check with `docker network ls`. |
| Reverse proxy | **Traefik:** set the router's `Host(...)`, and, if your setup needs them, the entrypoint, certificate resolver and Traefik's network (the commented `proxy` lines). **Another proxy:** delete the labels and point the proxy at port `8080` of the `immich-straighten` container. |

Don't publish port 8080 to the internet. Without a reverse proxy, the commented `ports:` lines make the page available at `http://<host>:8080`, which is only suitable on a trusted network.

### 3. Build and start

```sh
docker compose up -d --build
```

**Portainer:** its web editor can't build from a `Dockerfile`. Use one of these instead:

- **From the repository:** add the stack with *Build method → Repository*, pointing at this repository (or your fork with your changes to `docker-compose.yml`).
- **From a prebuilt image:** build the image elsewhere and copy it to the Docker host, then use the compose file without the `build:` line:

  ```sh
  docker build -t immich-straighten:latest .
  docker save immich-straighten:latest | ssh -C <docker-host> docker load
  ```

  - **Compose file:** replace `build: .` with `pull_policy: never`, so Portainer doesn't try to download the image.
  - **Architecture:** if your machine and the host differ (e.g. x86_64 and ARM), add `--platform linux/arm64` (or the host's platform) to `docker build`.
  - **Docker access:** the SSH user on the host must be able to run `docker` without `sudo`.

### 4. Connect

Open the editor's address. In Immich, go to **Account Settings → API Keys**, create a key with the permissions below, and paste it into the page.

| Permission | Used for |
|---|---|
| `user.read` | knowing whose photo it is |
| `asset.read` | reading the photo's details |
| `asset.view` | the preview |
| `asset.download` | the full-resolution original |
| `asset.upload` | uploading the edited copy |
| `asset.update` | setting date, place and description on copies of shared and RAW photos |
| `asset.copy` | copying albums, shared links, favourite and sidecar (your own photos) |
| `stack.create` | stacking the original under the copy (your own photos) |
| `tag.asset` | copying tags (your own photos) |
| `album.read`, `albumAsset.create` | adding copies of shared photos to albums; `album.read` also lets the Saved screen name the albums of your own photo's copy |

If a permission is missing, the copy is still saved. The page then warns about whichever step failed.

The key is kept only in that browser (localStorage) and is sent with each request; the server never stores it. Each person uses their own key, so each person's edits go to their own library.

### 5. Open photos from Immich

- **Bookmarklet:** on the page's **Settings** screen, drag the **Straighten** button to your bookmarks bar. While viewing a photo in Immich, click it to open that photo in the editor in a new tab.
- **On a phone:** open the editor and paste the photo's Immich link (from the address bar) or its ID.

### 6. Optional: a hotkey inside Immich

This lets you press **Shift+E** while viewing a photo in Immich's web app to open it in the editor. It needs Traefik in front of Immich. Traefik adds a small script to Immich's pages, served from Immich's own address (`/_straighten/hotkey.js`), so Immich's Content-Security-Policy allows it without changes.

> **Security:** the script runs inside your Immich pages. Whoever controls this container (or the image you run) could then act as any user who opens Immich. Only enable the hotkey for an image you built yourself from code you trust.

1. **Traefik static configuration:** add the `rewritebody` plugin (see [`traefik/traefik-static.yml`](traefik/traefik-static.yml)) and restart Traefik.
2. **This stack:**
   - In `docker-compose.yml`, set `STRAIGHTEN_PUBLIC_URL` and the `immich-straighten-hotkey` router's host to Immich's host.
   - `HOTKEY` changes the key, e.g. `Alt+S` or `Ctrl+Shift+X`.
3. **Your Immich stack:** add the labels from [`traefik/immich-labels.yml`](traefik/immich-labels.yml) to the `immich-server` service, adjust the lines marked `CHANGE ME`, and redeploy.

How it works:

- **Only HTML pages are touched.** A second Immich router matches only Immich's HTML pages, not `/api`, `/_app` or media. API calls, thumbnails, originals and videos keep using your existing router, so there's no slowdown there.
- **Compression moves to Traefik for those pages.** Traefik asks Immich for uncompressed HTML so it can add the script tag, then compresses the page itself on the way to the browser.
- **The middlewares are defined on Immich's container, not this one.** If this container is stopped, Immich carries on and only the hotkey does nothing.
- **The hotkey is ignored** while you type in a text box and on pages that aren't a photo. Letter keys are matched by their position on the keyboard, so Alt/Option combinations work on a Mac too.

To remove it, delete the labels from Immich's stack and redeploy.

## Updating

```sh
git pull
docker compose up -d --build
```

With a prebuilt image, build and copy it again as in step 3, then recreate the container. `docker image prune` on the host removes the old, now untagged, image.

**Updating from a photo-only version (v1.x) to one with video editing:** `git pull` doesn't change a compose file you have edited, or a Portainer stack, so add these to it by hand (compare with the current `docker-compose.yml`):

- the `work` volume: `- work:/work` under the service's `volumes:`, and `work: {}` under a top-level `volumes:`;
- `pids_limit: 512` (it was lower), because ffmpeg and the encoders start many threads.

Without a writable `work` volume, photos still work but video editing is turned off, and the log says so. If you use a bind mount (a host folder) instead of a named volume, the container's user `nobody` must be able to write to it, e.g. `chown 65534:65534` on the host folder. If you change `WORK_DIR`, change the volume's mount point to the same path.

## Encoding on an NVIDIA GPU

Encoding is usually the slowest part of a save. An NVIDIA GPU can do it instead of the CPU:

1. On the host, install the NVIDIA driver and the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html). If Immich already transcodes on this GPU, both are installed.
2. In `docker-compose.yml`, uncomment the `deploy:` block and set `VIDEO_ENCODER: nvenc`.
3. Rebuild and restart. The log then says which encoders are used, e.g. `Video encoders: h264_nvenc for SDR, libx265 for HDR`.

What the GPU encodes depends on its generation:

- **All NVENC GPUs**, including Maxwell cards such as the GTX 860M/960M/750 Ti: normal videos (H.264) and all previews.
- **Pascal (GTX 10xx) and newer** also encode HDR videos as 10-bit HEVC. On older GPUs HDR saves stay on the CPU.

Stabilization, cropping and decoding still run on the CPU, so a stabilized save speeds up less than a plain trim. If the GPU can't be used at startup, or an encode on it fails (for example because other programs are using all its encoding sessions), the CPU takes over and the log says so. The image's ffmpeg needs NVIDIA driver 530 or newer, so Kepler GPUs (driver 470 at most) don't work.

GPU encoding makes slightly bigger files than the CPU for the same quality. With Auto quality the size is the same either way, so the GPU's file looks slightly worse.

## Security

- **No keys on disk:** the server writes no API keys or settings anywhere. Every Immich call uses the user's own API key, so Immich enforces what each person may see and change.
- **Videos:** the browser's video player can't send the key with its requests, so while a video is open the server holds the key in memory behind a random link token. The token expires an hour after it was last used (12 hours at most), and is lost when the container restarts. During a render or save the key is also held in memory until the job ends. The video's original and the renders are kept in the `work` volume while you edit, and deleted automatically once unused for `VIDEO_IDLE_SECONDS` (30 minutes by default) and whenever the container starts.
- **Page lockdown:** a Content-Security-Policy lets only the page's own script run, and the page can't be embedded in other sites. Names and messages from Immich are always shown as text.
- **Container limits:** the container runs as an unprivileged user, with a read-only filesystem, no Linux capabilities, a process limit and a memory limit. Video work files go only to the `work` volume. This matters because it decodes photos that other people may have uploaded.
- **Hotkey:** the optional hotkey trusts this container with your Immich pages; see its warning above.

## Limitations

- **Output format:** the result is a new file, not an Immich non-destructive edit, and it's always JPEG (PNG stays PNG).
- **Faces:** Immich detects faces again on the new photo, so named people are usually recognised automatically, but check unusual ones.
- **Already-edited photos:** photos with Immich edits (crop, 90° turns, mirror) are edited from the edited version, so what you see is what you get.
- **Live/motion photos** become still photos. For your own photos, the original with its motion part stays in the stack.
- **RAW files** are edited from Immich's full-size JPEG rendition (see Requirements).
- **Videos:** no rotation, perspective or level-by-line. One video render at a time.
- **Shared albums with downloads turned off:** the full-resolution original can't be fetched, so saving fails. The preview still works.

## Settings

Environment variables for the container:

| Variable | Default | |
|---|---|---|
| `IMMICH_URL` | `http://immich-server:2283` | Immich's address as seen from the container |
| `IMMICH_PUBLIC_URL` | same as `IMMICH_URL` | Immich's address as seen from your browser |
| `STRAIGHTEN_PUBLIC_URL` | (none) | This editor's address in the browser; the hotkey needs it |
| `HOTKEY` | `Shift+E` | Key that opens the current Immich photo in the editor |
| `FILENAME_SUFFIX` | `-straightened` | Added to the original file name |
| `MAX_IMAGE_PIXELS` | `400000000` | Largest photo (in pixels) the service will open |
| `WORK_DIR` | `/work` | Where video work files go (the `work` volume) |
| `MAX_VIDEO_SECONDS` | `600` | Longest video (in seconds) the service will open |
| `VIDEO_PREVIEW_HEIGHT` | `720` | Height of the stabilization preview |
| `VIDEO_ENCODER` | `cpu` | `nvenc` to encode on an NVIDIA GPU (see [Encoding on an NVIDIA GPU](#encoding-on-an-nvidia-gpu)) |
| `VIDEO_FILENAME_SUFFIX` | `-edited` | Added to the original video's file name |
| `VIDEO_IDLE_SECONDS` | `1800` | Video work files are deleted after this many seconds without use |
| `LOG_LEVEL` | `INFO` | Python log level |

Quality is chosen in the editor, next to each Save button. `JPEG_QUALITY`, `VIDEO_CRF`, `VIDEO_HDR_CRF` and `VIDEO_NVENC_CQ` from earlier versions are no longer read.
