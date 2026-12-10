"""Settings, read from environment variables (all prefixed ``THEATER_``)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

DEFAULT_EXTS = (
    ".mp4", ".mkv", ".avi", ".ogm", ".ogg", ".flv", ".wmv", ".mpg", ".mpeg",
    ".mov", ".webm", ".m4v", ".ts",
)  # fmt: skip

FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
)


@dataclass(frozen=True)
class Settings:
    content_dir: Path
    work_dir: Path
    data_dir: Path = Path("data")  # state that must survive restarts
    host: str = "0.0.0.0"
    port: int = 8080
    admin_password: str = ""  # from ADMIN_PASSWORD; empty disables /manage
    trust_proxy: bool = False  # ban by the last X-Forwarded-For address (behind a proxy)
    secure_cookies: bool = False  # always mark the login cookie Secure (TLS proxy)
    width: int = 1280
    height: int = 720
    fps: int = 30
    crf: int = 21
    maxrate: str = "3500k"
    bufsize: str = "7000k"
    preset: str = "veryfast"
    segment_time: float = 2.0
    window: int = 6
    keep_extra: int = 4
    max_download_height: int = 720
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    ytdlp: str = "yt-dlp"
    js_runtime: str | None = None
    font: Path | None = None
    media_exts: tuple[str, ...] = DEFAULT_EXTS
    probe_timeout: float = 60.0
    download_timeout: float = 3600.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env

        def get(name: str, default: str) -> str:
            return env.get(f"THEATER_{name}") or default

        font_value = get("FONT", "")
        font = Path(font_value) if font_value else find_font()
        exts = tuple(
            e.strip().lower() if e.strip().startswith(".") else "." + e.strip().lower()
            for e in get("MEDIA_EXTS", "").split(",")
            if e.strip()
        )
        return cls(
            content_dir=Path(get("CONTENT_DIR", "content")),
            work_dir=Path(get("WORK_DIR", str(Path(_tmp()) / "theater-work"))),
            data_dir=Path(get("DATA_DIR", "data")),
            host=get("HOST", "0.0.0.0"),
            port=int(get("PORT", "8080")),
            admin_password=_admin_password(env.get("ADMIN_PASSWORD", "")),
            trust_proxy=get("TRUST_PROXY", "") == "1",
            secure_cookies=get("SECURE_COOKIES", "") == "1",
            width=int(get("WIDTH", "1280")),
            height=int(get("HEIGHT", "720")),
            fps=int(get("FPS", "30")),
            crf=int(get("CRF", "21")),
            maxrate=get("MAXRATE", "3500k"),
            bufsize=get("BUFSIZE", "7000k"),
            preset=get("PRESET", "veryfast"),
            segment_time=float(get("SEGMENT_TIME", "2")),
            window=int(get("WINDOW", "6")),
            max_download_height=int(get("MAX_DOWNLOAD_HEIGHT", "720")),
            ffmpeg=get("FFMPEG", "ffmpeg"),
            ffprobe=get("FFPROBE", "ffprobe"),
            ytdlp=get("YTDLP", "yt-dlp"),
            js_runtime=get("JS_RUNTIME", "") or None,
            font=font,
            media_exts=exts or DEFAULT_EXTS,
        )


# Placeholder values from .env.example (compared case-insensitively): never accepted.
PLACEHOLDER_PASSWORDS = frozenset({"change-me", "changeme", "password", "admin"})


MIN_PASSWORD_LENGTH = 10


def _admin_password(value: str) -> str:
    """The configured password, or "" (management disabled) if it is weak."""
    if value.strip().lower() in PLACEHOLDER_PASSWORDS or len(value) < MIN_PASSWORD_LENGTH:
        return ""
    return value


def _tmp() -> str:
    import tempfile

    return tempfile.gettempdir()


def find_font() -> Path | None:
    for candidate in FONT_CANDIDATES:
        if Path(candidate).is_file():
            return Path(candidate)
    return None
