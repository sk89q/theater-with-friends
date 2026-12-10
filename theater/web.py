"""The web app: viewer page, HLS, ``/api/status`` and ``/manage``."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import httpguard, sources
from .chat import ChatError, ChatRoom
from .config import Settings
from .manage import manage_routes
from .player import Player

log = logging.getLogger("theater.web")
STATIC = Path(__file__).parent / "static"
NO_CACHE = {"Cache-Control": "no-cache"}
CHAT_MAX_BODY = 2 * 1024
SEND_TIMEOUT = 30.0  # a client that stops reading is cut after this long
STREAM_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
    "X-Content-Type-Options": "nosniff",
}


class PublicFiles(StaticFiles):
    """``/static`` without the management assets (those need the password)."""

    async def get_response(self, path: str, scope):
        if path.replace("\\", "/").lstrip("/").lower().startswith("manage"):
            raise HTTPException(404)
        return await super().get_response(path, scope)


class ChatServer(uvicorn.Server):
    """A uvicorn server that wakes the chat streams before it waits for connections.

    An SSE response never ends by itself, so without this uvicorn would wait out its
    graceful-shutdown time with every viewer connected.
    """

    def __init__(self, config: uvicorn.Config, room: ChatRoom):
        super().__init__(config)
        self.room = room

    async def shutdown(self, sockets=None) -> None:
        self.room.close()
        await super().shutdown(sockets)


class ChatStream(StreamingResponse):
    """The SSE response: always unsubscribes, and cuts a client that stops reading."""

    def __init__(self, room: ChatRoom, sub, agen, **kwargs):
        super().__init__(agen, **kwargs)
        self.room, self.sub, self.agen = room, sub, agen

    async def __call__(self, scope, receive, send) -> None:
        async def timed_send(message) -> None:
            async with asyncio.timeout(SEND_TIMEOUT):
                await send(message)

        try:
            await super().__call__(scope, receive, timed_send)
        finally:
            self.room.unsubscribe(self.sub)
            await self.agen.aclose()


def create_app(player: Player, settings: Settings) -> Starlette:
    async def index(request: Request) -> Response:
        return FileResponse(STATIC / "index.html", headers=NO_CACHE)

    async def live(request: Request) -> Response:
        text = player.playlist.render()
        if text is None:
            return PlainTextResponse("Nothing is playing yet", status_code=404, headers=NO_CACHE)
        return Response(text, media_type="application/vnd.apple.mpegurl", headers=NO_CACHE)

    async def segment(request: Request) -> Response:
        path = player.playlist.segment_path(
            request.path_params["item"], request.path_params["name"]
        )
        if path is None or not path.is_file():
            return PlainTextResponse("Not found", status_code=404)
        return FileResponse(
            path,
            media_type="video/mp2t",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    async def status(request: Request) -> Response:
        return JSONResponse(player.status(), headers=NO_CACHE)

    room = ChatRoom()

    @contextlib.asynccontextmanager
    async def lifespan(app):
        room.loop = asyncio.get_running_loop()
        yield

    def chat_fail(error: ChatError) -> Response:
        response = httpguard.fail(error.message, error.status)
        if error.retry_after:
            response.headers["Retry-After"] = str(error.retry_after)
        return response

    async def chat_stream(request: Request) -> Response:
        if request.method == "HEAD":
            return Response(media_type="text/event-stream", headers=STREAM_HEADERS)
        last = request.headers.get("last-event-id") or request.query_params.get("last")
        address = httpguard.client_address(request, settings.trust_proxy)
        try:  # one synchronous step: limits, registration and the history snapshot
            sub = room.subscribe(address, request.query_params.get("cid"), last)
        except ChatError as exc:
            return chat_fail(exc)
        agen = room.stream(sub, disconnected=request.is_disconnected)
        return ChatStream(room, sub, agen, media_type="text/event-stream", headers=STREAM_HEADERS)

    async def chat_post(request: Request) -> Response:
        if not httpguard.same_site(request):
            return httpguard.fail("Cross-site request refused", 403)
        if not httpguard.is_json(request):
            return httpguard.fail("Content-Type must be application/json", 415)
        if httpguard.too_large_by_header(request, CHAT_MAX_BODY):
            return httpguard.fail("Request too large", 413)
        try:
            data = await httpguard.read_json(request, CHAT_MAX_BODY)
            address = httpguard.client_address(request, settings.trust_proxy)
            message = room.post(data.get("name"), data.get("text"), data.get("cid"), address)
        except httpguard.BodyTooLarge as exc:
            return httpguard.fail(str(exc), 413)
        except sources.SourceError as exc:
            return httpguard.fail(str(exc))
        except ChatError as exc:
            return chat_fail(exc)
        return JSONResponse({"ok": True, "id": message.id}, headers=httpguard.HEADERS)

    app = Starlette(
        lifespan=lifespan,
        routes=[
            Route("/", index),
            Route("/hls/live.m3u8", live),
            Route("/hls/{item}/{name}", segment),
            Route("/api/status", status),
            Route("/api/chat/stream", chat_stream),
            Route("/api/chat", chat_post, methods=["POST"]),
            *manage_routes(player, settings, room),
            Mount("/static", PublicFiles(directory=STATIC), name="static"),
        ],
    )
    app.state.chat = room
    return app
