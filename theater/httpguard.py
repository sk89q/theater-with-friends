"""HTTP checks shared by ``/manage`` and the public chat routes.

Cross-site refusal, the client address, JSON content type and a size-limited JSON body
reader live here once, so there is no second copy of the security checks.
"""

from __future__ import annotations

import json
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import sources

HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


class BodyTooLarge(sources.SourceError):
    """The request body is bigger than the limit."""


def _host_port(netloc: str, scheme: str | None) -> tuple[str, int | None] | None:
    """Lower-cased host and port; the default ports 80 and 443 become None."""
    try:
        parts = urlsplit("//" + netloc)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host or parts.username is not None:
        return None
    if port is None and scheme is not None:
        port = {"http": 80, "https": 443}.get(scheme)
    return host, None if port in (80, 443) else port


def same_site(request: Request) -> bool:
    """Whether a write may proceed: no Origin, or an Origin that matches Host."""
    if request.headers.get("sec-fetch-site", "same-origin") == "cross-site":
        return False
    origin = request.headers.get("origin")
    if origin is None:
        return True
    parts = urlsplit(origin)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False  # includes "null"
    wanted = _host_port(parts.netloc, parts.scheme)
    actual = _host_port(request.headers.get("host", ""), None)
    return wanted is not None and wanted == actual


def is_json(request: Request) -> bool:
    kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
    return kind == "application/json"


def client_address(request: Request, trust_proxy: bool) -> str:
    """The client address. Behind a trusted proxy, its last X-Forwarded-For entry."""
    if trust_proxy:
        forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
        if forwarded:
            return forwarded
    return request.client.host if request.client else "unknown"


def fail(message: str, status: int = 400) -> Response:
    return JSONResponse({"error": message}, status_code=status, headers=HEADERS)


def too_large_by_header(request: Request, limit: int) -> bool:
    return int(request.headers.get("content-length", "0") or 0) > limit


async def read_json(request: Request, limit: int) -> dict:
    """The JSON object body, refusing more than ``limit`` bytes while reading."""
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise BodyTooLarge("Request too large")
        chunks.append(chunk)
    try:
        data = json.loads(b"".join(chunks))
    except ValueError as exc:  # includes bad UTF-8
        raise sources.SourceError("Invalid JSON") from exc
    if not isinstance(data, dict):
        raise sources.SourceError("Expected a JSON object")
    return data
