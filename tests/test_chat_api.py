"""``POST /api/chat`` (TestClient: non-streaming parts), the real-server stream and shutdown."""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import time
import urllib.error
import urllib.request
from dataclasses import replace
from urllib.parse import urlsplit

import pytest
from conftest import run_server
from starlette.testclient import TestClient

from theater import chat, web
from theater.player import Player
from theater.web import create_app

CID = "client-0001"
BODY = {"name": "Ann", "text": "hello", "cid": CID}


def make(settings, **changes):
    app = create_app(Player(settings), replace(settings, **changes))
    return app, TestClient(app, base_url="http://theater.test")


@pytest.fixture
def client(settings):
    return make(settings)[1]


# ------------------------------------------------------------------ POST


def test_valid_post_is_stored_and_public_response_is_small(settings):
    app, client = make(settings)
    reply = client.post("/api/chat", json=BODY)
    assert reply.status_code == 200 and reply.json()["ok"] is True
    [message] = app.state.chat.recent()
    assert message.text == "hello" and message.name == "Ann"
    assert message.addr == "testclient"


def test_invalid_posts(client):
    def status(**kw):
        return client.post("/api/chat", **kw).status_code

    assert status(content=b"{", headers={"content-type": "application/json"}) == 400
    assert status(content=b"[1]", headers={"content-type": "application/json"}) == 400
    assert status(content=b"\xff", headers={"content-type": "application/json"}) == 400
    assert status(content=b"{}", headers={"content-type": "text/plain"}) == 415
    assert status(json=BODY, headers={"origin": "http://evil.example"}) == 403
    assert status(json=BODY, headers={"sec-fetch-site": "cross-site"}) == 403
    assert status(json={**BODY, "pad": "x" * 3000}) == 413
    assert status(json={"name": "a", "text": "b"}) == 400
    for bad in ({"name": 1}, {"text": None}, {"cid": "short"}, {"cid": 5}, {"text": ""}):
        assert status(json={**BODY, **bad}) == 400
    reply = client.post("/api/chat", json={**BODY, "text": "​"})
    assert reply.status_code == 400 and reply.json()["error"]


def test_oversize_body_without_content_length_is_refused(client):
    def chunks():
        yield b'{"name":"a","text":"'
        yield b"x" * 3000
        yield b'"}'

    reply = client.post("/api/chat", content=chunks(), headers={"content-type": "application/json"})
    assert reply.status_code == 413 and reply.json()["error"]


def test_same_origin_post_is_accepted(client):
    assert (
        client.post("/api/chat", json=BODY, headers={"origin": "http://theater.test"}).status_code
        == 200
    )


def test_sixth_message_from_one_client_is_429(client):
    for _ in range(5):
        assert client.post("/api/chat", json=BODY).status_code == 200
    reply = client.post("/api/chat", json=BODY)
    assert reply.status_code == 429 and reply.json()["error"]
    assert int(reply.headers["retry-after"]) >= 1


def test_muted_address_gets_403_with_its_message(settings):
    app, client = make(settings)
    app.state.chat.mute("testclient")
    reply = client.post("/api/chat", json=BODY)
    assert reply.status_code == 403
    assert reply.json()["error"] == "You are muted for 10 more minutes"
    other = TestClient(app, client=("10.0.0.1", 1), base_url="http://theater.test")
    assert other.post("/api/chat", json=BODY).status_code == 200


def test_addresses_come_from_the_client_or_x_forwarded_for_with_trust_proxy(settings):
    app, client = make(settings, trust_proxy=True)
    client.post("/api/chat", json=BODY, headers={"x-forwarded-for": "evil, 203.0.113.7"})
    assert app.state.chat.recent()[0].addr == "203.0.113.7"
    app, client = make(settings)
    client.post("/api/chat", json=BODY, headers={"x-forwarded-for": "203.0.113.7"})
    assert app.state.chat.recent()[0].addr == "testclient"


def test_app_state_holds_the_room(settings):
    app, _ = make(settings)
    assert isinstance(app.state.chat, chat.ChatRoom)


def test_head_on_the_stream_is_an_empty_200_and_registers_nothing(settings):
    app, client = make(settings)
    reply = client.head("/api/chat/stream")
    assert reply.status_code == 200 and reply.content == b""
    assert reply.headers["content-type"].startswith("text/event-stream")
    assert app.state.chat.stream_count() == 0


def test_refused_stream_has_a_status(settings, monkeypatch):
    monkeypatch.setattr(chat, "OPENS_PER_ADDR", 0)
    _, client = make(settings)
    reply = client.get("/api/chat/stream")
    assert reply.status_code == 429 and reply.headers["retry-after"] == "5"


# ------------------------------------------------------------- real server


class Stream:
    """A raw HTTP/1.1 stream read with a timeout."""

    def __init__(self, url, path="/api/chat/stream", headers=None, timeout=5):
        parts = urlsplit(url)
        self.sock = socket.create_connection((parts.hostname, parts.port), timeout=timeout)
        lines = [f"GET {path} HTTP/1.1", f"Host: {parts.netloc}", *(headers or [])]
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        self.text = ""
        self.closed = False

    def read_until(self, marker, timeout=5):
        end = time.time() + timeout
        while marker not in self.text and not self.closed:
            self.sock.settimeout(max(end - time.time(), 0.01))
            try:
                data = self.sock.recv(65536)
            except TimeoutError:
                break
            if not data:
                self.closed = True
            self.text += data.decode("utf-8", "replace")
        return self.text

    def close(self):
        self.sock.close()


def post(url, body):
    req = urllib.request.Request(
        url + "/api/chat",
        json.dumps(body).encode(),
        {"Content-Type": "application/json"},
    )
    return urllib.request.urlopen(req, timeout=5).status


def wait_for(check, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(0.05)
    return check()


def events(text):
    return [line.split(": ", 1)[1] for line in text.splitlines() if line.startswith("event: ")]


def test_stream_has_history_then_new_messages_and_never_the_address(chat_server):
    url, app, room = chat_server
    post(url, BODY)
    s = Stream(url, "/api/chat/stream?cid=" + CID)
    text = s.read_until("event: live")
    assert "200 OK" in text and "text/event-stream" in text
    assert "x-accel-buffering: no" in text.lower()
    assert events(text) == ["hello", "message", "live"]
    post(url, {**BODY, "text": "second"})
    text = s.read_until("second")
    assert events(text) == ["hello", "message", "live", "message"]
    assert "127.0.0.1" not in text.split("\r\n\r\n", 1)[1]
    assert CID not in text and chat.who_of(CID) in text
    s.close()


def test_x_forwarded_for_cannot_change_the_address_without_trust_proxy(chat_server):
    url, app, room = chat_server
    req = urllib.request.Request(
        url + "/api/chat",
        json.dumps(BODY).encode(),
        {"Content-Type": "application/json", "X-Forwarded-For": "203.0.113.7"},
    )
    urllib.request.urlopen(req, timeout=5)
    assert room.recent()[0].addr == "127.0.0.1"


def test_resume_over_the_wire_and_the_header_beats_the_query(chat_server):
    url, app, room = chat_server
    for i in range(3):
        post(url, {**BODY, "text": f"m{i}", "cid": f"client-{i:04d}"})
    first, last = (m.id for m in (room.recent()[0], room.recent()[2]))
    s = Stream(url, f"/api/chat/stream?last={first}")
    assert events(s.read_until("event: live")) == ["hello", "message", "message", "live"]
    s.close()
    s = Stream(url, f"/api/chat/stream?last={first}", [f"Last-Event-ID: {last}"])
    assert events(s.read_until("event: live")) == ["hello", "live"]
    s.close()
    s = Stream(url, "/api/chat/stream?last=deadbeef-1")
    assert events(s.read_until("event: live"))[:2] == ["hello", "reset"]
    s.close()
    s = Stream(url, "/api/chat/stream?last=" + "9" * 100)  # too long: never a 500
    assert "200 OK" in s.read_until("event: live")
    s.close()


def test_a_vanished_client_is_unsubscribed(chat_server):
    url, app, room = chat_server
    s = Stream(url)
    s.read_until("event: live")
    assert wait_for(lambda: room.stream_count() == 1)
    s.close()
    assert wait_for(lambda: room.stream_count() == 0)


def test_disconnect_is_noticed_when_the_server_advertises_asgi_2_4(settings, monkeypatch):
    monkeypatch.setattr(chat, "KEEPALIVE", 0.1)
    app = create_app(Player(settings), settings)
    inner = app

    async def middleware(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "asgi": {**scope.get("asgi", {}), "spec_version": "2.4"}}
        await inner(scope, receive, send)

    middleware.state = app.state
    with run_server(middleware) as url:
        s = Stream(url)
        s.read_until("event: live")
        assert wait_for(lambda: app.state.chat.stream_count() == 1)
        s.close()
        assert wait_for(lambda: app.state.chat.stream_count() == 0, timeout=5)


def test_keepalive_comments_arrive(chat_server, monkeypatch):
    url, app, room = chat_server
    monkeypatch.setattr(chat, "KEEPALIVE", 0.1)
    s = Stream(url)
    assert ": keepalive" in s.read_until(": keepalive")
    s.close()


def test_the_room_loop_is_recorded_and_post_threadsafe_works(chat_server):
    url, app, room = chat_server
    assert room.loop is not None
    room.post_threadsafe("Bob", "from a thread")
    s = Stream(url)
    assert "from a thread" in s.read_until("event: live")
    s.close()


def test_shutdown_ends_open_streams_without_the_backstop(settings):
    app = create_app(Player(settings), settings)
    started = time.time()
    with run_server(app) as url:  # no timeout_graceful_shutdown: only close() can end the stream
        streams = [Stream(url) for _ in range(3)]
        for s in streams:
            s.read_until("event: live")
        assert app.state.chat.stream_count() == 3
        stopping = time.time()
    assert time.time() - stopping < 2
    for s in streams:
        assert "retry: " in s.read_until("retry: ", timeout=2)
        s.close()
    assert time.time() - started < 15


def test_a_new_stream_after_close_ends_immediately(chat_server):
    url, app, room = chat_server
    asyncio.run_coroutine_threadsafe(_close(room), room.loop).result(5)
    s = Stream(url)
    text = s.read_until("retry: ")
    assert "retry: " in text
    s.close()


async def _close(room):
    room.close()


# --------------------------------------------------------- send time-out


def test_a_stalled_reader_is_cut_by_the_send_timeout(settings, monkeypatch):
    monkeypatch.setattr(web, "SEND_TIMEOUT", 0.1)
    app = create_app(Player(settings), settings)
    room = app.state.chat

    async def go():
        sub = room.subscribe("a", CID)
        sent = []

        async def send(message):
            sent.append(message["type"])
            if len(sent) > 1:
                await asyncio.Event().wait()  # never returns: a reader that stopped reading

        async def receive():
            await asyncio.Event().wait()

        response = web.ChatStream(room, sub, room.stream(sub), media_type="text/event-stream")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(response({"type": "http", "asgi": {}}, receive, send), 3)
        assert room.stream_count() == 0  # unsubscribed even though the send failed

    asyncio.run(go())


# ------------------------------------------------------------- SIGTERM


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM is TerminateProcess on Windows")
def test_sigterm_stops_the_player(tmp_path):
    import os
    import signal
    import subprocess

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        **os.environ,
        "THEATER_PORT": str(port),
        "THEATER_HOST": "127.0.0.1",
        "THEATER_CONTENT_DIR": str(tmp_path / "content"),
        "THEATER_WORK_DIR": str(tmp_path / "work"),
        "THEATER_DATA_DIR": str(tmp_path / "data"),
        "ADMIN_PASSWORD": "local-dev-password",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "theater"], env=env, stderr=subprocess.PIPE, text=True
    )
    try:
        assert wait_for(lambda: _up(port), timeout=20)
        stream = Stream(f"http://127.0.0.1:{port}")
        stream.read_until("event: live")
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=8) == 0
        assert "player stopped" in proc.stderr.read()
    finally:
        proc.kill()


def _up(port):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=1)
        return True
    except (urllib.error.URLError, OSError):
        return False
