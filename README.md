# immich-straighten

Straighten Immich photos by any angle, with a live preview, the way Google Photos does it.

The original photo is left untouched. When you save, the service:

1. straightens the **full-resolution** original and crops away the empty corners (same aspect ratio), or to your own crop if you adjusted it,
2. uploads it as a **new photo** (`<name>-straightened.jpg`, EXIF date/camera/GPS kept),
3. puts it in the **same albums** and shared links, with the same favourite status, archive status and tags,
4. copies the original's sidecar, so dates, locations and descriptions you changed in Immich come along,
5. **stacks the original under the new photo**, which becomes the stack's main photo.

Photos shared with you by someone else (partner sharing or a shared album) can be edited too. The copy is saved to **your own** library with the original's date, place and description, and added to the albums the original is in where you're allowed to add photos: your own albums, and shared albums where you're an editor. Their photo and tags are left alone, and nothing is stacked. Albums need the `album.read` and `albumAsset.create` key permissions; without them the copy is still saved, with a warning.

## The editor

- Slider from −45° to +45° in 0.1° steps, plus ±0.1° and ±1° buttons and a typed angle
- **Level by line** (on when a photo opens): drag along something that should be level (a horizon) or upright (a wall), and the angle is set for you. It turns off after one line; press `L` to draw another
- ⟲ / ⟳ 90° buttons for sideways photos
- Grid overlay, and **Show cropped edges** to see what will be cut off (turn it off to see exactly the result)
- **Crop**: drag the corners or edges to change the crop, or drag inside it to move it. Aspect ratio can be Free, Original, Square, 4:3, 3:2, 16:9 or 5:4, in portrait or landscape. The crop can't go past the photo's edges, and it shrinks to fit if you rotate further afterwards. It also works with no rotation, for a plain crop.
- **Perspective** (keystone): for documents, signs, whiteboards and paintings shot at an angle. Drag the four corners onto the document's corners, or pull a side by the bar in its middle to move both its corners together (a magnifier helps you place them, and the arrow keys nudge the last one by 1 px, or 10 px with Shift). The document is stretched into a rectangle. Its true proportions are worked out from the perspective, or pick A4 or US Letter. **Show result** (`P`) previews it. This replaces the angle and crop, since the corners already set both, but the 90° buttons still work.
- Keyboard: ← → (±0.1°), Shift+← → (±1°), `[` `]` (90°), `L` level, `C` crop, `K` perspective, `P` perspective result, `G` grid, `E` edges, `R` reset, Esc to leave level/crop mode

## Deploy

### 1. Edit `docker-compose.yml`

Change the lines marked `CHANGE ME`:

| Setting | What to put |
|---|---|
| `IMMICH_URL` | How this container reaches Immich, e.g. `http://immich_server:2283` (container name + port 2283, no `/api`) |
| `IMMICH_PUBLIC_URL` | The address you open Immich at in your browser |
| `immich` network `name` | The Docker network your Immich stack uses (`docker network ls`) |
| Traefik labels and network | Your hostname, entrypoint, cert resolver and Traefik network |

The page holds no secrets, and without a valid Immich API key it can't do anything. Your default Traefik middlewares (such as fail2ban) apply to it like any other site.

### 2. Build and start

Portainer's web editor can't build from a Dockerfile: a stack pasted into it has no folder holding the `Dockerfile` and `app/`. Instead, build the image on your own machine, stream it to the Docker host over SSH, and have Portainer use it by name.

1. **Build and copy the image.** In this folder on your machine (replace `docker-host` with the host's SSH name):

   ```sh
   docker build -t immich-straighten:latest .
   docker save immich-straighten:latest | ssh -C docker-host docker load
   ```

   No temporary file is written on either side. Your machine and the host must have the same CPU architecture (e.g. both x86_64). If they differ, add `--platform linux/arm64` (or whatever the host uses) to `docker build`. The SSH user on the host must be allowed to run `docker` without `sudo`.

2. **Prepare the service.** In `docker-compose.yml`, replace the `build: .` line with `pull_policy: never`, so Portainer uses the image you loaded and doesn't try to download it from a registry. Don't give it a Watchtower label: there's nothing to pull.

3. **Add it to your Immich stack.** In Portainer, open *Stacks → (your Immich stack) → Editor*. Paste the `immich-straighten:` service block under `services:`, at the same indent as `immich-server:`. It joins that stack's `public` network, so it can reach `immich_server:2283` and Traefik can reach it. If Traefik reaches Immich through a named network, add the same `traefik.docker.network=<stack>_public` label that `immich-server` has. If you're also setting up the hotkey (step 5), add the `immich-server` labels in the same edit. Click **Update the stack**.

**To update later**, run the two commands from step 1 again. Then, in Portainer, recreate the `immich-straighten` container (*Containers → immich-straighten → Recreate*, leaving "Re-pull image" off) or update the stack. Afterwards, `docker image prune` on the host removes the old, now untagged, image.

### 3. Connect

Open the page (e.g. `https://straighten.example.com`). In Immich go to **Account Settings → API Keys**, create a key with these permissions and paste it into the page:

`user.read`, `asset.read`, `asset.view`, `asset.download`, `asset.upload`, `asset.update`, `asset.copy`, `stack.create`, `tag.asset`, `album.read`, `albumAsset.create`

The key is kept only in that browser (localStorage) and is sent to Immich with each request. Each person uses their own key, so each person's edits are saved to their own library.

### 4. Bookmarklet

On the page's **Settings** screen, drag the **Straighten** button to your bookmarks bar. While viewing a photo in Immich, click it to open that photo in the editor in a new tab.

On a phone, open the page and paste the photo's Immich link (from the browser's address bar) or its ID instead.

### 5. Optional: a hotkey inside Immich

Press **Shift+E** while viewing a photo in Immich's web app to open it in the editor. Traefik adds a small script to Immich's pages, and the script is served from Immich's own address (`/_straighten/hotkey.js`), so Immich's Content-Security-Policy allows it without any changes.

1. **Traefik static config:** add the `rewritebody` plugin (see `traefik/traefik-static.yml`) and restart Traefik.
2. **This stack:** set `STRAIGHTEN_PUBLIC_URL` and the `straighten-hotkey` router's host to your Immich address in `docker-compose.yml`. `HOTKEY` changes the key, e.g. `Alt+S` or `Ctrl+Shift+X`.
3. **Your Immich stack:** add the labels from `traefik/immich-labels.yml` to the `immich-server` service and redeploy.

How it's set up:

- **Only HTML pages are touched.** A second Immich router matches only Immich's HTML pages, not `/api`, `/_app` or media. API calls, thumbnails, originals and videos keep using your existing router unchanged, so there's no slowdown there.
- **Compression moves to Traefik for those pages.** Traefik asks Immich for uncompressed HTML so it can add the script tag, then compresses the page itself on the way to the browser.
- **The middlewares are defined on Immich's container, not this one.** If this container is stopped, Immich carries on and only the hotkey does nothing.
- **The hotkey is ignored** while you type in a text box and on pages that aren't a photo. Letter keys are matched by their position on the keyboard, so Alt/Option combinations work on a Mac too.

To remove it, delete the labels from Immich's stack and redeploy.

## Limitations

- The result is a new file, not an Immich non-destructive edit, and it's always JPEG (PNG stays PNG). Immich detects faces again on the new photo, so named people are usually recognised automatically, but check unusual ones.
- Photos that already have Immich edits (crop, 90° turns, mirror) are straightened from the edited version, so what you see is what you get.
- Live/motion photos become still photos. The original with its motion part stays in the stack.
- RAW files are straightened from Immich's full-size JPEG rendition. That only works if Immich is set to generate full-size previews (an image setting in the admin panel).
- Videos aren't supported. Photos a partner shares with you can be previewed but not saved, because only the owner can stack them.

## Settings

| Variable | Default | |
|---|---|---|
| `IMMICH_URL` | `http://immich-server:2283` | Immich address as seen from the container |
| `IMMICH_PUBLIC_URL` | same as `IMMICH_URL` | Immich address as seen from your browser |
| `JPEG_QUALITY` | `95` | Quality of the saved JPEG |
| `FILENAME_SUFFIX` | `-straightened` | Added to the original file name |
| `STRAIGHTEN_PUBLIC_URL` | (none) | This app's address in the browser; the hotkey needs it |
| `HOTKEY` | `Shift+E` | Key that opens the current Immich photo in the editor |
