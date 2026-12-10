from __future__ import annotations

import contextlib
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from theater.config import Settings
from theater.web import ChatServer

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    content = tmp_path / "content"
    content.mkdir()
    return Settings(
        content_dir=content,
        work_dir=tmp_path / "work",
        data_dir=tmp_path / "data",
        font=None,
    )


@contextlib.contextmanager
def run_server(app, *, graceful_timeout: int | None = None):
    """Serve ``app`` with a real uvicorn on a free local port in a thread; yields the URL.

    Like ``main()``: the ChatServer subclass (streams end at shutdown) and no proxy headers.
    """
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        proxy_headers=False,
        timeout_graceful_shutdown=graceful_timeout,
    )
    uv = ChatServer(config, app.state.chat)
    thread = threading.Thread(target=uv.run, daemon=True)
    thread.start()
    while not uv.started:
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        uv.should_exit = True
        thread.join(timeout=10)


def make_clip(path: Path, video: str, *, audio: bool, seconds: int = 6, extra: str = "") -> None:
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"{video}:duration={seconds}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    if extra:
        cmd += ["-vf", extra]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    cmd += ["-c:a", "aac", "-shortest"] if audio else ["-an"]
    cmd.append(str(path))
    subprocess.run(cmd, check=True)


@pytest.fixture(scope="session")
def clips(tmp_path_factory) -> dict[str, Path]:
    """Short clips of different shapes: 4:3, anamorphic DVD-style, no audio."""
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg not installed")
    folder = tmp_path_factory.mktemp("clips")
    out = {
        "fourthree": folder / "fourthree.mp4",
        "anamorphic": folder / "anamorphic.mp4",
        "noaudio": folder / "noaudio.mp4",
        "short": folder / "short.mp4",
        "long": folder / "long.mp4",
    }
    make_clip(out["fourthree"], "testsrc2=size=640x480:rate=25", audio=True)
    make_clip(out["anamorphic"], "testsrc2=size=720x480:rate=25", audio=True, extra="setsar=32/27")
    make_clip(out["noaudio"], "testsrc2=size=640x360:rate=25", audio=False)
    make_clip(out["short"], "testsrc2=size=640x360:rate=25", audio=True, seconds=3)
    make_clip(out["long"], "testsrc2=size=640x360:rate=25", audio=True, seconds=120)
    return out


@pytest.fixture
def chat_server(settings):
    """A real server on a free port: yields (url, app, chat room)."""
    from dataclasses import replace

    from theater.player import Player
    from theater.web import create_app

    # the admin password is "pw", so browser tests can use /manage
    app = create_app(
        Player(settings), replace(settings, admin_password="pw")
    )  # the player is not started
    with run_server(app) as url:
        yield url, app, app.state.chat
