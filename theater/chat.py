"""The chat room: an in-memory ring of messages, cleaning, limits and event streams.

Everything here lives on the event loop (handlers are async), so there is no lock.
Nothing is written to disk; a restart clears the room. See ``docs/chat.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import json
import logging
import math
import random
import re
import secrets
import time
import unicodedata
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

log = logging.getLogger("theater.chat")

# ---- limits (module constants, so tests can patch them)
MAX_NAME = 20
MAX_TEXT = 300
RING = 100
QUEUE_SIZE = 50
WINDOW = 10.0  # seconds for every rate window
MSG_PER_CID = 5
MSG_PER_ADDR = 30
MSG_PER_ROOM = 60
ATTEMPTS_PER_CID = 10
ATTEMPTS_PER_ADDR = 90
OPENS_PER_ADDR = 60
MAX_LIVE = 60
MAX_STREAMS = 120
TABLE_MAX = 10000
MUTE_SECONDS = 600.0
KEEPALIVE = 15.0
MAX_MARKS = 32
SHARED_WARN = 5

CID_RE = re.compile(r"[A-Za-z0-9_-]{8,40}")
BIDI = {chr(c) for c in (*range(0x202A, 0x202F), *range(0x2066, 0x206A))}
FILLERS = {"ㅤ", "ᅟ", "ᅠ", "ﾠ", "⠀"}
PUBLIC_FIELDS = ("id", "time", "name", "text", "who")


class ChatError(Exception):
    """A refusal with an HTTP status and a message for the client."""

    def __init__(self, message: str, status: int = 400, retry_after: int | None = None):
        super().__init__(message)
        self.message, self.status, self.retry_after = message, status, retry_after


# ------------------------------------------------------------------ cleaning


def clean(value: str) -> str:
    """Remove control, line-break and bidi override characters, collapse spaces, trim.

    No Unicode normalisation. Only an absurd run (more than ``MAX_MARKS``) of combining
    marks is cut; the chat rows clip whatever is left.
    """
    out: list[str] = []
    marks = 0
    for ch in value:
        if ch in BIDI:
            continue
        category = unicodedata.category(ch)
        if category in ("Cc", "Zl", "Zp"):
            ch = " " if ch in "\t\n\r\x0b\x0c\x85  " else ""
            if not ch:
                continue
        if category in ("Mn", "Me"):
            marks += 1
            if marks > MAX_MARKS:
                continue
        else:
            marks = 0
        if ch == " " and out and out[-1] == " ":
            continue
        out.append(ch)
    return "".join(out).strip()


def visible(value: str) -> bool:
    return any(
        not ch.isspace() and unicodedata.category(ch) != "Cf" and ch not in FILLERS for ch in value
    )


def clean_field(value: object, label: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ChatError(f"{label} must be text")
    text = clean(value)
    if not text or not visible(text):
        raise ChatError(f"{label} is empty")
    if len(text) > limit:
        raise ChatError(f"{label} is longer than {limit} characters")
    return text


def valid_cid(value: object) -> bool:
    return isinstance(value, str) and CID_RE.fullmatch(value) is not None


def who_of(cid: str | None) -> str | None:
    if cid is None or not valid_cid(cid):
        return None
    return hashlib.sha256(cid.encode()).hexdigest()[:10]


def address_key(raw: object) -> str:
    """One key per client for every per-address limit and mute; never raises."""
    try:
        text = str(raw)[:64]
        ip = ipaddress.ip_address(text)
        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped is not None:
                return str(ip.ipv4_mapped)
            return str(ipaddress.ip_network((ip, 64), strict=False).network_address) + "/64"
        return str(ip)
    except Exception:
        return str(raw)[:64]


def parse_event_id(raw: object) -> tuple[str, int] | None:
    """``"<epoch>-<n>"`` as (epoch, n), or None for anything else."""
    if not isinstance(raw, str) or not raw or len(raw) > 64:
        return None
    epoch, sep, num = raw.rpartition("-")
    if (
        not sep
        or not re.fullmatch(r"[0-9a-f]{1,16}", epoch)
        or not num.isascii()
        or not num.isdigit()
        or len(num) > 15
    ):
        return None
    return epoch, int(num)


# ------------------------------------------------------------------- records


@dataclass
class Message:
    n: int
    id: str
    time: float
    name: str
    text: str
    who: str | None
    addr: str  # private
    cid: str  # private

    def as_event(self) -> dict:
        """The public fields only: never the address or the client id."""
        return {key: getattr(self, key) for key in PUBLIC_FIELDS}


@dataclass
class Subscriber:
    addr: str
    who: str | None
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(QUEUE_SIZE))
    ending: bool = False
    retry: int | None = None  # ms the client should wait, sent when the server ends the stream
    reset: bool = False
    history: list[Message] = field(default_factory=list)


_END = object()


class _Window:
    """Timestamps per key within a sliding window, with a cap on the number of keys."""

    def __init__(self, clock: Callable[[], float]):
        self.clock = clock
        self.data: dict[str, deque[float]] = {}

    def _live(self, key: str, now: float) -> deque[float] | None:
        times = self.data.get(key)
        if times is None:
            return None
        while times and now - times[0] >= WINDOW:
            times.popleft()
        if not times:
            del self.data[key]
            return None
        return times

    def count(self, key: str) -> int:
        times = self._live(key, self.clock())
        return len(times) if times else 0

    def wait(self, key: str) -> int:
        times = self._live(key, self.clock())
        return max(1, math.ceil(WINDOW - (self.clock() - times[0]))) if times else 1

    def add(self, key: str) -> None:
        now = self.clock()
        times = self._live(key, now)
        if times is None:
            if len(self.data) >= TABLE_MAX:
                for old in [k for k in self.data if self._live(k, now) is None]:
                    self.data.pop(old, None)
                while len(self.data) >= TABLE_MAX:
                    del self.data[next(iter(self.data))]
            times = self.data[key] = deque()
        times.append(now)


class ChatRoom:
    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ):
        self.clock, self.wall = clock, wall
        self.epoch = secrets.token_hex(4)
        self.n = 0
        self.ring: deque[Message] = deque()
        self.last_clear_n = 0  # n of the latest clear event
        self.dropped_n = 0  # n of the latest message pushed out of the ring
        self.subs: list[Subscriber] = []
        self.closed = False
        self.loop: asyncio.AbstractEventLoop | None = None
        self._mutes: dict[str, float] = {}
        self._cid_msgs, self._addr_msgs, self._room_msgs = (_Window(clock) for _ in range(3))
        self._cid_tries, self._addr_tries, self._opens = (_Window(clock) for _ in range(3))
        self._warned = False

    # ---- ids and events
    def _next_id(self) -> tuple[int, str]:
        self.n += 1
        return self.n, f"{self.epoch}-{self.n}"

    # ---- posting
    def _check(self, window: _Window, key: str, limit: int) -> None:
        if window.count(key) >= limit:
            raise ChatError("You are sending too fast; wait a moment", 429, window.wait(key))

    def muted_for(self, addr: str) -> float:
        until = self._mutes.get(addr)
        if until is None:
            return 0.0
        left = until - self.clock()
        if left <= 0:
            del self._mutes[addr]
            return 0.0
        return left

    def post(
        self, name: object, text: object, cid: object, raw_addr: object, *, rate: bool = True
    ) -> Message:
        """Validate, rate-limit and store a message; raises ChatError."""
        addr = address_key(raw_addr)
        cid_key = cid if valid_cid(cid) else None
        if rate:
            self._check(self._addr_tries, addr, ATTEMPTS_PER_ADDR)
            if cid_key:
                self._check(self._cid_tries, cid_key, ATTEMPTS_PER_CID)
            self._addr_tries.add(addr)
            if cid_key:
                self._cid_tries.add(cid_key)
        left = self.muted_for(addr)
        if left:
            raise ChatError(f"You are muted for {math.ceil(left / 60)} more minutes", 403)
        clean_name = clean_field(name, "Name", MAX_NAME)
        clean_text = clean_field(text, "Message", MAX_TEXT)
        if cid_key is None:
            raise ChatError("Invalid client id")
        if rate:
            self._check(self._cid_msgs, cid_key, MSG_PER_CID)
            self._check(self._addr_msgs, addr, MSG_PER_ADDR)
            self._check(self._room_msgs, "room", MSG_PER_ROOM)
            self._cid_msgs.add(cid_key)
            self._addr_msgs.add(addr)
            self._room_msgs.add("room")
        n, event_id = self._next_id()
        message = Message(
            n, event_id, self.wall(), clean_name, clean_text, who_of(cid_key), addr, cid_key
        )
        self.ring.append(message)
        while len(self.ring) > RING:
            self.dropped_n = self.ring.popleft().n
        self._publish(("message", event_id, message.as_event()))
        self._warn_shared(addr)
        return message

    def _warn_shared(self, addr: str) -> None:
        if not self._warned and self.sharing(addr) > SHARED_WARN:
            self._warned = True
            log.warning(
                "More than %d chat client ids share the address %s: if a reverse proxy is in "
                "front, set THEATER_TRUST_PROXY=1 (per-address limits and mutes need real "
                "client addresses)",
                SHARED_WARN,
                addr,
            )

    def sharing(self, addr: str) -> int:
        """How many distinct client ids posted from this address among the ring messages."""
        return len({m.cid for m in self.ring if m.addr == addr})

    def post_threadsafe(self, name: str, text: str, cid: str = "testclient1", addr: str = "test"):
        """For tests on another thread: post without rate limits and wait until it is applied."""
        assert self.loop is not None, "the room's loop is recorded at lifespan startup"

        async def run() -> Message:
            return self.post(name, text, cid, addr, rate=False)

        return asyncio.run_coroutine_threadsafe(run(), self.loop).result(10)

    # ---- moderation
    def clear(self) -> None:
        self.ring.clear()
        n, event_id = self._next_id()
        self.last_clear_n = n
        self._publish(("clear", event_id, {}))

    def mute(self, raw_addr: object, seconds: float = MUTE_SECONDS) -> str:
        key = address_key(raw_addr)
        now = self.clock()
        for old in [k for k, until in self._mutes.items() if until <= now]:
            del self._mutes[old]
        self._mutes[key] = now + seconds
        return key

    def recent(self) -> list[Message]:
        return list(self.ring)

    # ---- streams
    def _publish(self, event: tuple[str, str, dict]) -> None:
        for sub in list(self.subs):
            if sub.ending:
                continue
            try:
                sub.queue.put_nowait(event)
            except asyncio.QueueFull:
                self._end(sub)  # a slow subscriber is dropped; it reconnects with ?last=

    def _end(self, sub: Subscriber) -> None:
        """End a stream: empty its queue (a full one would refuse it), then add the sentinel."""
        if sub.ending:
            return
        sub.ending = True
        sub.retry = random.randint(2000, 6000)
        while True:
            try:
                sub.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        sub.queue.put_nowait(_END)

    def close(self) -> None:
        """Wake every subscriber so its stream ends; new streams end at once."""
        self.closed = True
        for sub in list(self.subs):
            self._end(sub)

    def _resumable(self, last: tuple[str, int] | None) -> bool:
        if last is None:
            return False
        epoch, n = last
        return epoch == self.epoch and max(self.last_clear_n, self.dropped_n) <= n <= self.n

    def subscribe(self, raw_addr: object, cid: object = None, last: object = None) -> Subscriber:
        """Register a stream in one synchronous step; raises ChatError (429, 503)."""
        addr = address_key(raw_addr)
        sub = Subscriber(addr, who_of(cid) if isinstance(cid, str) else None)
        if self.closed:
            self._end(sub)  # not registered: nothing to unsubscribe
            return sub
        if self._opens.count(addr) >= OPENS_PER_ADDR:
            raise ChatError("Too many stream openings; retry shortly", 429, 5)
        self._opens.add(addr)
        if len(self.subs) >= MAX_STREAMS:
            raise ChatError("Too many chat streams", 503, 5)
        live = [s for s in self.subs if not s.ending]
        if len(live) >= MAX_LIVE:
            counts: dict[str, int] = {}
            for s in live:
                counts[s.addr] = counts.get(s.addr, 0) + 1
            heaviest = max(counts.values())
            if heaviest <= counts.get(addr, 0):
                raise ChatError("Too many chat streams", 503, 5)
            victim_addr = next(a for a, c in counts.items() if c == heaviest)
            victim = next(s for s in reversed(live) if s.addr == victim_addr)
            self._end(victim)
        parsed = parse_event_id(last) if last else None
        if last and parsed is None:
            sub.reset = True
            sub.history = list(self.ring)
        elif parsed is not None and self._resumable(parsed):
            sub.history = [m for m in self.ring if m.n > parsed[1]]
        else:
            sub.reset = parsed is not None
            sub.history = list(self.ring)
        self.subs.append(sub)
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        with contextlib.suppress(ValueError):
            self.subs.remove(sub)

    def stream_count(self) -> int:
        return len(self.subs)

    async def stream(
        self,
        sub: Subscriber,
        keepalive: float | None = None,
        disconnected: Callable[[], Awaitable[bool]] | None = None,
    ) -> AsyncIterator[str]:
        """The SSE text chunks: hello, [reset], history, live, then new events."""
        yield sse("hello", None, {"who": sub.who})
        parts = [sse("reset", None, {})] if sub.reset else []
        parts += [sse("message", m.id, m.as_event()) for m in sub.history]
        parts.append(sse("live", None, {}))
        yield "".join(parts)
        while True:
            try:
                item = await asyncio.wait_for(sub.queue.get(), keepalive or KEEPALIVE)
            except TimeoutError:
                if disconnected is not None and await disconnected():
                    return
                yield ": keepalive\n\n"
                continue
            if item is _END:
                if sub.retry is not None:
                    yield f"retry: {sub.retry}\n\n"
                return
            yield sse(*item)


def sse(event: str, event_id: str | None, data: dict) -> str:
    head = f"id: {event_id}\n" if event_id else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
