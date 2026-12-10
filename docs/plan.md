# Design

## Goal

An easy-to-host website. Friends open it in a browser. The host sends it videos
(YouTube etc. URLs, or files on the server) and everyone watches the same stream,
in sync.

Non-goals: adaptive bitrate, accounts per friend, HTTPS termination (use a reverse
proxy), large audiences. Chat is in scope: see `docs/chat.md`. Admin-editable video
settings: see `docs/settings.md`.

### Layout

`pyproject.toml` + `uv.lock` at the repo root, Python >= 3.12. Package `theater/`,
tests in `tests/`. Runtime dependencies: `starlette`, `uvicorn`. `yt-dlp[default]`
is invoked as a subprocess.

| Module | Job |
|---|---|
| `config.py` | Settings from environment variables |
| `sources.py` | Validate files and URLs; download web videos |
| `encoder.py` | Build and run the ffmpeg process for one item |
| `player.py` | Queue, history, skip: prefetch thread and playback thread |
| `playlist.py` | The live HLS playlist, assembled from per-item segments |
| `procs.py` | Start processes and kill whole process trees |
| `web.py` | The app: viewer page, HLS, `/api/status`, chat routes |
| `manage.py` | `/manage` page and REST API behind `ADMIN_PASSWORD` |
| `chat.py`, `httpguard.py`, `video_settings.py` | Chat room, shared request checks, admin-editable settings |
| `static/` | Viewer page, `manage/` page and a vendored copy of hls.js (>= 1.5) |

### One encode per item

Every item plays from a local file (web videos are downloaded first). Each runs
one ffmpeg in its own working directory `<work>/<boot-id>-<n>/`:

- video: `-map 0:v:0`; convert to square pixels first (anamorphic sources such as
  DVD rips are otherwise squashed), then fit and pad:
  `scale=w='iw*sar':h=ih,setsar=1,scale=1280:720:force_original_aspect_ratio=decrease:force_divisible_by=2,pad=1280:720:-1:-1,setsar=1`;
  then 30 fps, yuv420p, libx264 `-preset veryfast -crf 21 -maxrate 3500k
  -bufsize 7000k`
- keyframe every 2 s (`-force_key_frames expr:gte(t,n_forced*2)`)
- audio: AAC 160k 48 kHz stereo. `ffprobe -select_streams a` decides: if the file
  has audio, `-map 0:a:0` (required once any `-map` is given); if it has none, add
  `-f lavfi -i anullsrc=r=48000:cl=stereo -map 1:a -shortest`
  (without `-shortest` it never ends), so every item has the same stream layout.
- paced with `-readrate 1`. Only when the stream was idle, add
  `-readrate_initial_burst 4` so viewers get a buffer quickly. Not between
  back-to-back items: the lead would add up and make players jump forward.
- output: the segment muxer, not the HLS muxer:
  `-f segment -segment_format mpegts -segment_time 2 -segment_time_delta 0.05
  -segment_list list.csv -segment_list_type csv s%05d.ts`. Without the delta the
  first segment of each item is 4 s long.

Size, bitrate and preset are configurable (environment defaults, changeable live on
`/manage`).

### Live playlist

The app owns the live playlist. Simpler options do not work:
successive ffmpeg runs with `-f hls append_list` omit
`EXT-X-DISCONTINUITY-SEQUENCE`, leave orphan segments and write wrong program
date times; and polling an HLS-muxer playlist on Windows makes ffmpeg's rename
fail, silently losing segments.

- While an item runs, read new lines from its `list.csv` every 0.5 s (ignore a
  trailing partial line). Each line is `file,start,end` and is written after the
  segment is closed. Do a final read after exit.
- Maintain `EXT-X-MEDIA-SEQUENCE`, `EXT-X-DISCONTINUITY-SEQUENCE`, an
  `EXT-X-DISCONTINUITY` before each item's first segment (except the very first),
  and a fixed `EXT-X-TARGETDURATION`.
- Both sequence numbers start from the current epoch seconds, and segment URLs
  include the boot id, so a restart never goes backwards or reuses a cached URL.
- Window of 6 segments is advertised. A few older ones stay on disk for slow
  clients, then are deleted (on `PermissionError`, retry on a later pass). Empty
  item directories are removed. The work directory is cleared at startup.
- Served from memory at `/hls/live.m3u8` with `Cache-Control: no-cache` (404
  until the first segment exists). Segments at `/hls/<item>/<segment>.ts`,
  cacheable as immutable, serving only names the playlist knows.
- When the queue is empty, or the next download is not ready, the playlist stops
  growing. The next item continues it.

### Sources

- **File**: path resolved inside the content directory (symlink-safe check).
- **Web**: only `http://` and `https://` URLs, always passed after `--`. At
  enqueue, `yt-dlp -J --flat-playlist --no-playlist` validates it and gets the
  title, with a timeout. Playlist and channel results (`_type: "playlist"`) and
  live streams are rejected (not supported).
- **Prefetch**: a background thread downloads web items for the next two queue
  positions into the item directory, with `--no-playlist` and
  `-f "bv*[height<=?H]+ba/b[height<=?H]/bv*+ba/b"` (the `?` and fallback keep
  direct file URLs with unknown height working). The
  source file is deleted after playing or skipping. Skipping an item that is
  downloading cancels the download. yt-dlp needs a JavaScript runtime for YouTube
  (Deno in Docker; configurable).
- Reject files with no video stream.
- A failed item records an error (tail of stderr) in history and playback moves on.

### Process control

yt-dlp starts child processes, so kill whole trees. POSIX:
`start_new_session=True`, `os.killpg(pid, SIGKILL)`. Windows:
`CREATE_NEW_PROCESS_GROUP`, `taskkill /T /F /PID`. Always wait and close pipes.
Used for skip and shutdown.

### Options per item

- **Start time**: parsed strictly from `[[H:]M:]S` into seconds on the server then `-ss` before the input.
- **Subtitles**: a sidecar `.srt`/`.ass` next to a local file is burned in
  automatically. Copied into the item directory under a fixed name, so no path
  escaping inside filter strings. With a start time S:
  `setpts=PTS+S/TB,subtitles=sub.ass,setpts=PTS-STARTPTS`.
- **Corner overlay** (two lines of text): `drawtext` with `textfile` and
  `expansion=none`, using a free font (DejaVu), skipped if no font is found.
- **Volume boost**: the existing `compand` filter, with numeric range checks.

### HTTP

One app, one port (8080):

- Public: `/` viewer page, `/hls/...`, `/api/status` (title of what is playing and what
  is next; no paths or URLs), `/api/chat` and `/api/chat/stream`, `/static/`.
- `/manage` and its REST API: the management page. Every route goes through
  `manage.guard`: `ADMIN_PASSWORD` (HTTP Basic or a login cookie), refused with 503
  while the password is unset, a placeholder or under 10 characters. Wrong passwords
  are slowed and ban the client address after repeated failures (`ratelimit.py`). Writes
  must be JSON, same-site (the host and port of `Origin` equal those of `Host`, default
  ports counting as equal, so an HTTPS proxy that keeps `Host` works) and under a size
  limit. YouTube search runs `yt-dlp "ytsearch10:..."` (no API key) with limits.

### Viewer and sync

hls.js with a target latency of a few segments, `maxLiveSyncPlaybackRate` for gentle
catch-up and a max latency after which it jumps forward, so viewers converge on the
live edge. A custom control bar (mute, volume, fullscreen; no seek bar, it is live) and
an unmute button, since browsers start muted. Shows "waiting for the next video" when
idle and recovers without a reload. Browsers without MediaSource fall back to native HLS
(sync is looser there). A side panel holds Now Playing, the chat and Up Next.

### Docker

`python:3.13-slim-trixie` (pins the ffmpeg version), apt `ffmpeg` and `fonts-dejavu-core`,
Deno binary copied from `denoland/deno:bin`, dependencies from `uv.lock`, `yt-dlp` unpinned
in its own layer (refresh it by rebuilding without cache). Runs as non-root.
`docker-compose.yml`: one service `theater` publishing 8080 (bind address
`THEATER_BIND`), `restart: unless-stopped`, `ADMIN_PASSWORD` required via `.env`
(`.env.example` provided), a named volume `data` at `/data` for settings and the login
secret, `work` for scratch, and `./content` mounted read-only. `.env` is in `.gitignore`
and `.dockerignore`.

### Tests and docs

- `pytest` unit tests: playlist bookkeeping, command building, path and URL
  validation, queue and skip, `/manage` API and auth, chat, settings, HTTP routes.
- Integration tests with real ffmpeg (skipped if absent): generate clips of
  different shapes (4:3, anamorphic, no audio), play them in order, check the live playlist
  and that the result decodes at 1280x720 across the discontinuity, every segment
  (including each first one) is about 2 s or less, and audio is present and not
  silent when the source has it; skip kills the processes.
- Browser tests (Playwright, marker `browser`) of `/manage` and the viewer at desktop and phone sizes.
- `ruff` for lint and format.
- GitHub Actions: lint, tests, Docker build, integration tests run inside the
  built image (its ffmpeg differs from developer machines), and a container smoke
  test.
- `AGENTS.md` (goal, layout, commands, conventions); `CLAUDE.md` containing
  `@AGENTS.md`.

## Limits

- yt-dlp breaks whenever sites change; refreshing the image is the fix.
- Software encoding of 720p30 needs a couple of modest cores; configurable down.
