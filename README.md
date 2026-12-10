# TheaterWithFriends

Host a website to watch a video with friends together, in sync.

**2026/2027 Update: Updated to work again, security patched, and backend cleaned up, but the UI is still a little crude.**

![The viewer](readme/viewer.webp)

![The management page](readme/manage.webp)

## Run it

    cp .env.example .env        # set ADMIN_PASSWORD
    docker compose up -d --build

- Friends open `http://YOUR_SERVER:8080/`
- You open `http://YOUR_SERVER:8080/manage`, sign in, and add a YouTube link, search, or pick a file from `content/`

Friends click "Click to Unmute" to hear it.

Each build installs the newest yt-dlp, but Docker reuses its cached layer, so a plain
`--build` keeps the old one. If a YouTube link stops working, refresh it:
`docker compose build --no-cache theater && docker compose up -d`.

## How it works

- You add a video on `/manage`; it joins the queue.
- YouTube and other web videos are downloaded by yt-dlp shortly before their turn (the next two in the queue).
- Each video is encoded once by ffmpeg to H.264/AAC in 2-second segments, at real-time speed.
- The server stitches the segments of all videos into one endless live HLS playlist.
- Everyone's browser plays that playlist near the live edge, so they stay in sync.
- Chat messages travel over a separate live connection and are only kept in memory.

```mermaid
flowchart TD
    A["/manage (you)"] --> Q[Queue]
    Q -->|web link| D[yt-dlp download]
    Q -->|file| E[ffmpeg encode]
    D --> E
    E --> P[Live HLS playlist]
    P --> V[Viewers]
    C[Chat] <--> V
```

More (HTTPS, chat moderation, video quality settings): [docs/hosting.md](docs/hosting.md).
Design: [docs/plan.md](docs/plan.md). Development: [AGENTS.md](AGENTS.md). Licence: `LICENSE.txt`.
