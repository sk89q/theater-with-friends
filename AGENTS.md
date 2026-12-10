# AGENTS.md

## Goal

An easy-to-host website. The host sends it videos (YouTube etc. URLs, or files on
the server); friends open it in a browser and watch the same stream, in sync.
Non-goals: adaptive bitrate, per-friend accounts, TLS (use a reverse proxy),
large audiences. Chat is in scope (anonymous, in memory only, see `docs/chat.md`). The design is in `docs/plan.md`; read it before changing the
pipeline.

## Layout

- `theater/`: the Python app (>= 3.12; Starlette + uvicorn). One ffmpeg per item,
  and the app assembles one live HLS playlist from the segments.
  - `config.py` settings from `THEATER_*` env vars; `sources.py` file/URL
    validation, ffprobe, yt-dlp; `encoder.py` ffmpeg command and process;
    `player.py` queue/history/skip with prefetch and playback threads;
    `playlist.py` the live playlist; `video_settings.py` the admin-editable video settings and
    their store (`<data_dir>/settings.json`, see `docs/settings.md`); `procs.py` process-tree kill; `web.py` the one
    app (viewer, HLS, `/api/status`, the public chat routes); `chat.py` the in-memory `ChatRoom`
    (cleaning, limits, SSE events); `manage.py` `/manage` auth and the REST API (incl. chat moderation);
    `httpguard.py` cross-site check, client address and size-limited JSON body shared by
    `/manage` and the public chat routes; `static/` viewer page (`viewer.js` player and panel, `chat.js` chat) and vendored hls.js (don't edit
    `hls.min.js`); `static/manage/` the management page (plain HTML/CSS/JS, served
    only behind the password, never through `/static`).
- `tests/`: pytest. `test_integration.py` uses real ffmpeg (marker `integration`);
  `test_browser.py` holds the Playwright tests of `/manage` and the viewer, including phone sizes (marker `browser`).
- `scripts/smoke.sh`: the container smoke test (CI and local; own Compose project `theater-smoke`).
- `Dockerfile` (stages `base`, `test`, `runtime`), `docker-compose.yml`,
  `.github/workflows/ci.yml`.

## Commands

    uv sync                                   # install (dev group included)
    uv run ruff check . && uv run ruff format --check .
    uv run pytest                             # unit tests (fast)
    uv run pytest -m integration              # real ffmpeg, about 1.5 minutes
    uv run pytest -m browser                  # needs: uv run playwright install chromium
    ADMIN_PASSWORD=local-dev-password uv run python -m theater # run locally: :8080 viewer, /manage
    bash scripts/smoke.sh                     # container smoke test (needs Docker; Git Bash on Windows)
    docker build --target test -t theater-test . && docker run --rm --init theater-test
    ADMIN_PASSWORD=local-dev-password docker compose up -d --build

Windows: run the commands from a console; `uv` and `ffmpeg` come from winget.

## Conventions

- Format and lint with ruff (line length 100); keep it clean before committing.
- New behaviour needs tests. Unit tests fake ffmpeg/yt-dlp (see `tests/test_player.py`);
  anything that depends on ffmpeg's real behaviour goes in `test_integration.py`.
- Never put user input into an ffmpeg filter string: write it to a file inside the
  item directory under a fixed name (`textfile=`, `sub.srt`). Pass URLs to yt-dlp
  after `--`.
- Kill processes with `procs.kill_tree` (yt-dlp starts children); always wait and
  close pipes.
- Every `/manage` route (page, assets, API) goes through `manage.guard`: password
  required (refused with 503 if `ADMIN_PASSWORD` is unset, a placeholder such as `change-me`, or
  under 10 characters), wrong passwords feed `ratelimit.FailureLimiter` (bans), writes must be
  JSON, same-site and under `MAX_BODY`. The viewer side (`/api/status`) exposes titles only, never paths or URLs.
  Render untrusted text (titles, errors) with `textContent` in the UI, never `innerHTML`.
- Chat (`docs/chat.md`): render all chat text with `textContent`; public events carry
  `{id, time, name, text, who}` only, never the address or client id (`Message.as_event`);
  keep the limits in `chat.py` constants. Viewer layout rules: the panel and the video box have
  fixed sizes (never content-dependent), phones are the base CSS and the side column is an
  override, inputs are at least 16 px and touch targets at least 44 px; changes to the viewer
  need browser tests at 390x844, 844x390 and a desktop size.
- Video settings the admin may change live in `video_settings.py`: validate every value with
  `parse_value`, send ffmpeg only canonical `<n>k` bitrates, and read them per item through
  `store.overlay(settings)`. State that must survive restarts goes in `data_dir`, never `work_dir`.
- Secrets come from environment variables (`ADMIN_PASSWORD`); never commit keys or a
  `.env`. One container, one port (8080).
- `yt-dlp` is intentionally unpinned in the Docker image.
- Small, independent commits; other machines push to this repo, so do not rewrite
  history or push without being asked.
