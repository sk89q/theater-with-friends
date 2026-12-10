"""The management page (``/manage``) and its JSON API, behind ``ADMIN_PASSWORD``.

Auth is HTTP Basic (any user name) or a signed login cookie. If the password is
unset, a placeholder or too short, every management route is refused. Repeated wrong
passwords get the client address banned for a while (see ``ratelimit``). Writes must be JSON, and an
``Origin`` header, if present, must name the same host and port as ``Host``
(default ports 80 and 443 count as equal), so an HTTPS reverse proxy works only
if it preserves the ``Host`` header.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import logging
import math
import os
import time
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from . import sources
from .chat import ChatRoom
from .config import Settings
from .httpguard import (  # noqa: F401  (re-exported: tests and callers use manage.<name>)
    HEADERS,
    BodyTooLarge,
    client_address,
    fail,
    is_json,
    read_json,
    same_site,
    too_large_by_header,
)
from .player import Player
from .ratelimit import FailureLimiter
from .video_settings import SettingsUnavailable

log = logging.getLogger("theater.manage")
STATIC = Path(__file__).parent / "static" / "manage"
COOKIE = "theater_session"
SESSION_SECONDS = 7 * 24 * 3600
MAX_BODY = 16 * 1024  # JSON bodies are tiny; refuse anything bigger
LOGIN_DELAY = 1.0  # every wrong password waits this long before the answer

# ---- YouTube search limits (module constants, so tests can patch them). They protect the
# server's address from YouTube rate limits, whatever the browser does.
SEARCHES_PER_MINUTE = 6  # for the whole server
SEARCH_CACHE_SECONDS = 600.0  # same normalised query: answered from memory
SEARCH_FAIL_CACHE_SECONDS = 30.0  # a failed search is remembered briefly, so retries are free
SEARCH_CACHE_MAX = 50
clock = time.monotonic  # tests replace this with a fake clock


class SearchGate:
    """One search at a time, a per-minute budget and a small result cache.

    Lives on the event loop (no lock). ``begin`` returns ``None`` to go ahead, or a
    ``(message, retry_after)`` refusal; every ``begin`` that returns ``None`` must be
    paired with ``finish``.
    """

    def __init__(self) -> None:
        self.running = False
        self.starts: list[float] = []
        self.cache: dict[str, tuple[float, object]] = {}  # key -> (expires, results | error)

    @staticmethod
    def key(query: object) -> str | None:
        if not isinstance(query, str) or not query.strip():
            return None
        return " ".join(query.lower().split())

    def cached(self, key: str) -> object | None:
        entry = self.cache.get(key)
        if entry is None:
            return None
        if entry[0] <= clock():
            del self.cache[key]
            return None
        return entry[1]

    def begin(self) -> tuple[str, int] | None:
        if self.running:
            return "A search is already running, try again in a moment", 2
        now = clock()
        self.starts = [t for t in self.starts if now - t < 60]
        if len(self.starts) >= SEARCHES_PER_MINUTE:
            wait = math.ceil(60 - (now - self.starts[0]))
            return f"Too many searches, wait {wait} seconds", max(wait, 1)
        self.starts.append(now)
        self.running = True
        return None

    def finish(self, key: str, outcome: object) -> None:
        self.running = False
        seconds = (
            SEARCH_FAIL_CACHE_SECONDS if isinstance(outcome, Exception) else SEARCH_CACHE_SECONDS
        )
        now = clock()
        self.cache = {k: v for k, v in self.cache.items() if v[0] > now}
        while len(self.cache) >= SEARCH_CACHE_MAX:
            del self.cache[min(self.cache, key=lambda k: self.cache[k][0])]
        self.cache[key] = (now + seconds, outcome)


# ---------------------------------------------------------------------- auth


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def password_ok(expected: str, given: str) -> bool:
    """Constant-time comparison (both sides are hashed to equal length first)."""
    return bool(expected) and hmac.compare_digest(_digest(expected), _digest(given))


class Sessions:
    """The secret that signs login cookies: random, kept in a file, rotated on logout.

    Rotating it ends every session (a copied cookie stops working). The password is
    also mixed into each signature, so changing it ends sessions too.
    """

    def __init__(self, path: Path):
        self.path = path
        self.secret = self._load()

    def _load(self) -> bytes:
        try:
            text = self.path.read_text().strip()
            if len(text) >= 64:
                return bytes.fromhex(text)
        except (OSError, ValueError):
            pass
        return self.rotate()

    def rotate(self) -> bytes:
        self.secret = os.urandom(32)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(self.secret.hex())
            os.chmod(self.path, 0o600)
        except OSError:
            log.warning("Cannot store %s: sessions will not survive a restart", self.path)
        return self.secret


def _sign(secret: bytes, password: str, expires: int) -> str:
    message = f"{expires}:{_digest(password).hex()}".encode()
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def make_session(secret: bytes, password: str, now: float | None = None) -> str:
    expires = int((time.time() if now is None else now) + SESSION_SECONDS)
    return f"{expires}.{_sign(secret, password, expires)}"


def session_status(secret: bytes, password: str, token: str, now: float | None = None) -> str:
    """ "ok", "expired" (valid but old) or "bad"."""
    if not password:
        return "bad"
    expires, _, signature = token.partition(".")
    if not expires.isdigit() or not hmac.compare_digest(
        _sign(secret, password, int(expires)), signature
    ):
        return "bad"
    return "ok" if int(expires) >= (time.time() if now is None else now) else "expired"


def session_ok(secret: bytes, password: str, token: str, now: float | None = None) -> bool:
    return session_status(secret, password, token, now) == "ok"


def basic_password(header: str) -> str | None:
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(value.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None
    return decoded.partition(":")[2] if ":" in decoded else None


def auth_state(request: Request, password: str, secret: bytes) -> str:
    """ "ok", "none" (no usable credentials) or "bad" (credentials that are wrong)."""
    if not password:
        return "none"
    bad = False
    given = basic_password(request.headers.get("authorization", ""))
    if given is not None:
        if password_ok(password, given):
            return "ok"
        bad = True
    token = request.cookies.get(COOKIE)
    if token:
        status = session_status(secret, password, token)
        if status == "ok":
            return "ok"
        bad = bad or status == "bad"
    return "bad" if bad else "none"


# ----------------------------------------------------------------------- app


_fail = fail


def _ok(payload: object) -> Response:
    return JSONResponse(payload, headers=HEADERS)


def filters_from(options: object) -> list[dict]:
    """Turn the UI's friendly options into the filter list ``Player.enqueue`` takes."""
    if options is None:
        return []
    if not isinstance(options, dict):
        raise sources.SourceError("options must be an object")
    filters: list[dict] = []
    start = options.get("start")
    if start not in (None, ""):
        filters.append({"type": "skip-time", "data": {"time": start}})
    if options.get("overlay") not in (None, {}):
        filters.append({"type": "corner-overlay", "data": options["overlay"]})
    if options.get("boost") not in (None, {}):
        filters.append({"type": "volume-boost", "data": options["boost"]})
    return filters


def manage_routes(player: Player, settings: Settings, room: ChatRoom | None = None) -> list[Route]:
    password = settings.admin_password
    if not password:
        log.warning("ADMIN_PASSWORD is unset, a placeholder or too short: /manage is disabled")
    sessions = Sessions(settings.data_dir / "session.key")
    limiter = FailureLimiter()
    gate = SearchGate()

    def address(request: Request) -> str:
        return client_address(request, settings.trust_proxy)

    def banned(request: Request) -> Response | None:
        left = limiter.blocked(address(request))
        if not left:
            return None
        response = _fail("Too many wrong passwords; try again later", 429)
        response.headers["Retry-After"] = str(int(left) + 1)
        return response

    async def reject(request: Request) -> Response:
        """A wrong password: count it, make the client wait, then say no."""
        limiter.fail(address(request))
        await asyncio.sleep(LOGIN_DELAY)
        return _fail("Wrong password", 401)

    def guard(handler, *, writes: bool = False, public: bool = False):
        """Wrap a handler with the ban list, password and cross-site checks."""

        async def wrapped(request: Request) -> Response:
            if not password:
                return _fail("Management is disabled: set a strong ADMIN_PASSWORD", 503)
            if (refusal := banned(request)) is not None:
                return refusal
            if writes:
                if not same_site(request):
                    return _fail("Cross-site request refused", 403)
                if not is_json(request):
                    return _fail("Content-Type must be application/json", 415)
                if too_large_by_header(request, MAX_BODY):
                    return _fail("Request too large", 413)
            if not public:
                state = auth_state(request, password, sessions.secret)
                if state == "bad":
                    return await reject(request)
                if state != "ok":
                    return _fail("Authentication required", 401)
            return await handler(request)

        return wrapped

    async def body(request: Request) -> dict:
        return await read_json(request, MAX_BODY)

    def wrap_errors(handler):
        async def wrapped(request: Request) -> Response:
            try:
                return await handler(request)
            except BodyTooLarge as exc:
                return _fail(str(exc), 413)
            except sources.SourceError as exc:
                return _fail(str(exc))

        return wrapped

    async def page(request: Request) -> Response:
        return FileResponse(STATIC / "index.html", headers=HEADERS)

    async def login_page(request: Request) -> Response:
        return FileResponse(STATIC / "login.html", status_code=401, headers=HEADERS)

    async def index(request: Request) -> Response:
        if not password:
            return _fail("Management is disabled: set a strong ADMIN_PASSWORD", 503)
        if (refusal := banned(request)) is not None:
            return refusal
        state = auth_state(request, password, sessions.secret)
        if state == "ok":
            return await page(request)
        if state == "bad":
            limiter.fail(address(request))
        return await login_page(request)

    def asset(name: str, media_type: str):
        async def serve(request: Request) -> Response:
            return FileResponse(STATIC / name, media_type=media_type, headers=HEADERS)

        return guard(serve)

    async def login(request: Request) -> Response:
        data = await body(request)
        given = data.get("password")
        if not isinstance(given, str) or not password_ok(password, given):
            return await reject(request)
        limiter.success(address(request))
        response = _ok({"ok": True})
        response.set_cookie(
            COOKIE,
            make_session(sessions.secret, password),
            max_age=SESSION_SECONDS,
            path="/manage",
            httponly=True,
            samesite="strict",
            secure=settings.secure_cookies
            or request.headers.get("x-forwarded-proto", request.url.scheme) == "https",
        )
        return response

    async def logout(request: Request) -> Response:
        sessions.rotate()  # ends every session, including a copied cookie
        response = _ok({"ok": True})
        response.delete_cookie(COOKIE, path="/manage")
        return response

    async def queue(request: Request) -> Response:
        return _ok(player.snapshot())

    async def skip(request: Request) -> Response:
        qid = (await body(request)).get("qid")
        if isinstance(qid, bool) or not isinstance(qid, int) or not player.skip(qid):
            return _fail("No queued or playing item with that id", 404)
        return _ok({"ok": True})

    async def enqueue(request: Request) -> Response:
        data = await body(request)
        kind = data.get("type")
        if kind == "web":
            payload = {"url": data.get("url")}
        elif kind == "file":
            payload = {"path": data.get("path")}
        else:
            raise sources.SourceError("type must be 'web' or 'file'")
        filters = filters_from(data.get("options"))
        item = await run_in_threadpool(player.enqueue, kind, payload, filters)
        return _ok({"qid": item.qid, "name": item.name})

    async def get_settings(request: Request) -> Response:
        return _ok(player.store.describe())  # memory only: safe on the event loop

    async def save(call, *args) -> Response:
        try:
            await run_in_threadpool(call, *args)
        except OSError as exc:  # SettingsUnavailable: a fixed, path-free message
            log.warning("Saving settings failed: %s", exc)
            message = str(exc) if isinstance(exc, SettingsUnavailable) else "Cannot save settings"
            return _fail(message, 500)
        return _ok(player.store.describe())

    async def post_settings(request: Request) -> Response:
        return await save(player.store.update, (await body(request)).get("changes"))

    async def reset_settings(request: Request) -> Response:
        await body(request)  # the UI sends {}; the content is ignored
        return await save(player.store.reset)

    async def files(request: Request) -> Response:
        path = request.query_params.get("path", ".")
        return _ok(await run_in_threadpool(sources.list_dir, settings, path))

    async def search(request: Request) -> Response:
        query = request.query_params.get("q")
        key = gate.key(query)
        if key is None:  # invalid: sources says why, without touching yt-dlp
            return _ok({"results": sources.search_videos(settings, query)})
        if (hit := gate.cached(key)) is not None:
            if isinstance(hit, Exception):
                raise hit
            return _ok({"results": hit})
        if (refusal := gate.begin()) is not None:
            response = _fail(refusal[0], 429)
            response.headers["Retry-After"] = str(refusal[1])
            return response
        try:
            found = await run_in_threadpool(sources.search_videos, settings, query)
        except sources.SourceError as exc:
            gate.finish(key, exc)
            raise
        except BaseException:
            gate.running = False
            raise
        gate.finish(key, found)
        return _ok({"results": found})

    async def chat_list(request: Request) -> Response:
        messages = [
            {
                "id": m.id,
                "time": m.time,
                "name": m.name,
                "text": m.text,
                "addr": m.addr,
                "people": room.sharing(m.addr),
                "muted_minutes": math.ceil(room.muted_for(m.addr) / 60),
            }
            for m in room.recent()
        ]
        return _ok({"messages": messages, "streams": room.stream_count()})

    async def chat_clear(request: Request) -> Response:
        await body(request)
        room.clear()
        return _ok({"ok": True})

    async def chat_mute(request: Request) -> Response:
        message_id = (await body(request)).get("id")
        target = next((m for m in room.recent() if m.id == message_id), None)
        if target is None:
            return _fail("That message is no longer in the room", 404)
        room.mute(target.addr)
        return _ok({"ok": True, "minutes": math.ceil(room.muted_for(target.addr) / 60)})

    api = "/manage/api"
    chat_routes = [
        Route(f"{api}/chat", guard(chat_list)),
        Route(f"{api}/chat/clear", guard(wrap_errors(chat_clear), writes=True), methods=["POST"]),
        Route(f"{api}/chat/mute", guard(wrap_errors(chat_mute), writes=True), methods=["POST"]),
    ]
    return [
        *(chat_routes if room is not None else []),
        Route("/manage", index),
        Route("/manage/", index),
        Route("/manage/app.js", asset("app.js", "text/javascript")),
        Route("/manage/app.css", asset("app.css", "text/css")),
        Route(
            f"{api}/login", guard(wrap_errors(login), writes=True, public=True), methods=["POST"]
        ),
        Route(f"{api}/logout", guard(logout, writes=True), methods=["POST"]),
        Route(f"{api}/queue", guard(queue)),
        Route(f"{api}/skip", guard(wrap_errors(skip), writes=True), methods=["POST"]),
        Route(f"{api}/enqueue", guard(wrap_errors(enqueue), writes=True), methods=["POST"]),
        Route(f"{api}/settings", guard(get_settings)),
        Route(
            f"{api}/settings",
            guard(wrap_errors(post_settings), writes=True),
            methods=["POST"],
        ),
        Route(
            f"{api}/settings/reset",
            guard(wrap_errors(reset_settings), writes=True),
            methods=["POST"],
        ),
        Route(f"{api}/files", guard(wrap_errors(files))),
        Route(f"{api}/search", guard(wrap_errors(search))),
    ]
