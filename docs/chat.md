# Chat

## Purpose

Friends chat while they watch, on the viewer page. Chat is anonymous (a free-text name, no
accounts), lives in memory only (a restart empties the room), keeps the last 100 messages
and is always on: there is no switch. Not goals: persistence, private messages, links,
accounts, large audiences.

## Routes

- `GET /api/chat/stream`: Server-Sent Events. Optional `?cid=` (the client id, to get `who`)
  and `?last=` (an event id). HEAD returns an empty 200. 429 when one address opens more than
  60 streams per 10 s, 503 when the stream caps are reached (both with `Retry-After: 5`).
- `POST /api/chat`: JSON `{name, text, cid}`, at most 2 KB. Answers `{ok, id}`. Errors are
  always `{"error": ...}`: 400 content, 403 cross-site or muted, 413 too large, 415 not
  JSON, 429 too fast (with `Retry-After`).
- Admin, behind `manage.guard`: `GET /manage/api/chat` (messages with the sender address,
  how many client ids share it, mute minutes left, stream count), `POST /manage/api/chat/clear`
  and `POST /manage/api/chat/mute` with `{id}` of a message (mutes that address for 600 s).

## Events

Each SSE event has an id `<epoch>-<n>`: the epoch is random per start, `n` counts messages
and `clear` events. Order on connect: `hello` (`{who}`), optional `reset`, the history as
`message` events, `live`, then new events. `message` data is exactly
`{id, time, name, text, who}` (`Message.as_event`); the address and the client id are never
sent. `who` is the first 10 hex characters of sha256 of the client id, so a page can
recognise its own messages. `clear` tells clients to empty their log. A `: keepalive`
comment goes out every 15 s.

## Cleaning and limits

All are constants in `theater/chat.py`.

- Name 1 to 20 characters (`MAX_NAME`), text 1 to 300 (`MAX_TEXT`), counted after cleaning.
- Cleaning removes control characters, line breaks and bidi overrides, collapses spaces,
  trims, and drops combining marks beyond 32 in a row (`MAX_MARKS`). No Unicode
  normalisation. A value with no visible character (only spaces, format characters or
  filler characters) is refused.
- Client id: `[A-Za-z0-9_-]{8,40}`, made by the page and kept in `localStorage`.
- Rates over `WINDOW` = 10 s: messages 5 per client id, 30 per address, 60 for the room;
  attempts (accepted or not) 10 per client id and 90 per address; stream opens 60 per address.
- Streams: 60 live (`MAX_LIVE`); at the cap a new stream from the address with the most
  streams is refused, otherwise the newest stream of the heaviest address is ended. 120
  entries in all (`MAX_STREAMS`). Each stream has a queue of 50; a full queue ends the
  stream. A client that stops reading is cut after 30 s. uvicorn runs with
  `limit_concurrency=500`.
- Rate tables are pruned on use and capped at 10,000 keys. Mutes last 600 s.
- Addresses: IPv4-mapped IPv6 is unwrapped, other IPv6 counts by /64, anything else is used
  as text capped at 64 characters.

## Resume

The browser sends `Last-Event-ID` on its own reconnects; the client's own reopen uses
`?last=` (the header wins when both exist). If the id is from this epoch and not older than
the ring or the last clear, only newer messages follow. An id that is present but unparseable,
from another epoch, from the future, or too old gives `reset` plus the full history. No id gives
the full history. When the server ends a stream it first sends `retry:` of 2000 to 6000 ms.
The client reopens by itself with a backoff of 2 s doubling to 30 s, and closes its stream
after 30 s in a hidden tab (reopened when visible).

## Security

- All chat text is set with `textContent`; links are not made clickable.
- POST must be JSON and same-site (`httpguard.same_site`), and under 2 KB.
- Mute (by address) and Clear are in `/manage`. Names are not verified and client ids can be
  forged; the per-client limit is therefore not a security boundary.
- Per-address limits and mutes need real client addresses. Set `THEATER_TRUST_PROXY=1` only
  behind a reverse proxy that sets `X-Forwarded-For`. Without it, viewers behind one address
  share budgets; a warning is logged once when more than 5 client ids post from one address.

## Shutdown

`ChatServer.shutdown` calls `ChatRoom.close()` before uvicorn waits for connections, so open
streams end at once; after that new streams end immediately. `timeout_graceful_shutdown=5` is
the backstop and `main()` turns SIGTERM into `sys.exit(0)` so the player is stopped.

## Viewer

- A panel with Chat and Up Next tabs, a Now Playing line, "Change Name" and Hide. The name is
  asked on first use (default `Guest 1234`) and, with the open/closed choice, kept in `localStorage`.
- Phone layout is the base CSS: the video on top and a panel of `max(33svh, 200px)`. Side
  column (320 px; 260 px on a short landscape screen) only for `(min-width: 900px) and
  (height > 500px)` or `(orientation: landscape) and (height <= 500px)`. Panel and video
  sizes never depend on content; collapsing changes them by a fixed amount.
- When the panel is collapsed, in fullscreen, or on the Up Next tab, messages from other
  people made after `live` show as bubbles on the video (at most 3, 6 s each, no clicks).
  The unread badge (capped at 99+) is on the Chat tab or the reopen button.
- Inputs are at least 16 px and touch targets at least 44 px.

## Tests

`tests/test_chat.py` (room, cleaning, limits, resume, streams), `tests/test_chat_api.py`
(routes, real-server streams, shutdown, admin) and the chat and layout tests in
`tests/test_browser.py` (marker `browser`, at 390x844, 844x390 and a desktop size).

Not verified: real iPhone Safari (fullscreen, safe-area insets, EventSource on resume from
background); only Chromium touch emulation is tested.
