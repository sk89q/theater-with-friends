# Hosting details

Proxy, bans, chat, settings and updating yt-dlp. The quick start is in the README.

## Keep yt-dlp fresh

Sites change often and yt-dlp breaks with them. Refresh it every few weeks (or
whenever a URL stops working):

    docker compose build --no-cache theater && docker compose up -d

## HTTPS

There is no TLS here. Put a reverse proxy (Caddy, nginx, ...) in front of port 8080.
The proxy must pass the original `Host` header on (nginx: `proxy_set_header Host
$host;`, Caddy does by default). `/manage` refuses writes whose `Origin` has a different
host or port than `Host`, so with a proxy that rewrites `Host` the page would show
"Cross-site request refused". Ports 80 and 443 count as the same. The management page
and API use the one `ADMIN_PASSWORD` (HTTP Basic with any user name, or the login cookie);
they stay closed (503) while it is unset, a placeholder like `change-me`, or shorter than
10 characters. The viewer needs no password.

Wrong passwords are slowed (one second each), and 5 of them within 10 minutes get that
client address banned for 15 minutes (twice as long for each repeat, up to 24 hours);
bans are kept in memory, so a restart lifts them. Behind a proxy every client shares the
proxy's address, so set `THEATER_TRUST_PROXY=1` (the ban then uses the last
`X-Forwarded-For` entry, which your proxy must set; do that only when the app is reachable
only through the proxy) and `THEATER_SECURE_COOKIES=1`, and set `THEATER_BIND=127.0.0.1`
in `.env` so plain-http port 8080 is not reachable from outside. Logging out ends every
login session. Still choose a long password.

## Chat

Each viewer picks a name and chats in the side panel (messages are kept in memory only).
Moderation (Clear, Mute) is on the Chat tab of `/manage`. Behind a reverse proxy set
`THEATER_TRUST_PROXY=1` so limits and mutes see real addresses, and turn off proxy buffering
(nginx: `proxy_buffering off;`) because chat uses Server-Sent Events.

## Settings

Environment variables for the `theater` service (all optional):

| Variable | Default | |
|---|---|---|
| `THEATER_WIDTH`, `THEATER_HEIGHT` | 1280, 720 | Output size |
| `THEATER_PRESET` | `veryfast` | x264 preset; use `ultrafast` on a weak CPU |
| `THEATER_CRF`, `THEATER_MAXRATE`, `THEATER_BUFSIZE` | 21, 3500k, 7000k | Quality |
| `THEATER_MAX_DOWNLOAD_HEIGHT` | 720 | Largest web video height downloaded |
| `THEATER_JS_RUNTIME` | auto | yt-dlp JavaScript runtime (Deno is in the image) |

`ADMIN_PASSWORD` (required for `/manage`). YouTube search uses yt-dlp and needs no API key. Search is limited (one at a time, 6 per minute, repeats served from a 10-minute cache) to protect the server's address from YouTube rate limits.

## Changing video settings while it runs

The variables above are only defaults. On `/manage`, the Settings tab changes size, quality,
bitrate and download height without a restart; a change applies to the next video (download
height: to downloads not yet started). Saved settings live in the `data` volume
(`/data/settings.json`) and survive restarts. **`docker compose down -v` deletes the volume.**
Bitrates are whole numbers with `k` or `M`. Backup, restore and reset: [docs/settings.md](settings.md).
