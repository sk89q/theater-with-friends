"""Validate files and URLs, probe media, and download web videos."""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import procs
from .config import Settings

MAX_URL_LENGTH = 2000


class SourceError(ValueError):
    """The user asked for something we cannot play."""


@dataclass(frozen=True)
class MediaInfo:
    has_video: bool
    has_audio: bool


# ---------------------------------------------------------------- start time

_TIME = re.compile(r"^(?:(?:([0-9]{1,3}):)?([0-9]{1,2}):)?([0-9]{1,6})$")


def parse_start_time(value: object) -> float:
    """Parse ``[[H:]M:]S`` strictly into seconds."""
    if isinstance(value, bool):
        raise SourceError("Invalid start time")
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str):
        raise SourceError("Invalid start time")
    text = value.strip()
    match = _TIME.match(text)
    if not match:
        raise SourceError(f"Invalid start time {text!r}: use [[H:]M:]S")
    hours, minutes, seconds = (int(g) if g is not None else None for g in match.groups())
    if hours is not None and minutes is not None and minutes > 59:
        raise SourceError("Invalid start time: minutes must be below 60")
    if minutes is not None and seconds is not None and seconds > 59:
        raise SourceError("Invalid start time: seconds must be below 60")
    return float((hours or 0) * 3600 + (minutes or 0) * 60 + (seconds or 0))


def format_seconds(seconds: float) -> str:
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


# --------------------------------------------------------------------- files


def _inside(root: str, path: str) -> bool:
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:  # different drives on Windows
        return False


def resolve_in_content(content_dir: Path, relative: str) -> Path:
    """Resolve ``relative`` inside the content directory, following symlinks.

    Raises SourceError if the result is outside it.
    """
    if not isinstance(relative, str) or "\0" in relative:
        raise SourceError("Invalid path")
    root = os.path.realpath(content_dir)
    target = os.path.realpath(os.path.join(root, relative))
    if not _inside(root, target):
        raise SourceError("Path is outside the content directory")
    return Path(target)


def resolve_file(content_dir: Path, relative: str) -> Path:
    path = resolve_in_content(content_dir, relative)
    if not path.is_file():
        raise SourceError(f"No such file: {relative}")
    return path


def list_dir(settings: Settings, relative: str) -> dict:
    root = Path(os.path.realpath(settings.content_dir))
    path = resolve_in_content(settings.content_dir, relative)
    if not path.is_dir():
        raise SourceError(f"No such directory: {relative}")
    entries = []
    for child in path.iterdir():
        real = Path(os.path.realpath(child))
        if not _inside(str(root), str(real)):
            continue  # symlink that leaves the content directory
        is_dir = real.is_dir()
        if not is_dir and (not real.is_file() or child.suffix.lower() not in settings.media_exts):
            continue
        entries.append({"path": child.relative_to(root).as_posix(), "dir": is_dir})
    entries.sort(key=lambda e: (not e["dir"], e["path"].lower()))
    parent = None if path == root else path.parent.relative_to(root).as_posix()
    return {"entries": entries, "parent": parent}


def find_sidecar_subtitles(path: Path) -> Path | None:
    for ext in (".ass", ".srt"):
        candidate = path.with_suffix(ext)
        if candidate.is_file():
            return candidate
    return None


def probe_media(settings: Settings, path: Path) -> MediaInfo:
    """Use ffprobe to see which streams a local file has."""
    result = procs.run(
        [
            settings.ffprobe, "-v", "error", "-print_format", "json",
            "-show_entries", "stream=codec_type:stream_disposition=attached_pic",
            "-i", str(path),
        ],
        timeout=settings.probe_timeout,
    )  # fmt: skip
    if result.returncode != 0:
        raise SourceError(f"Not a readable media file: {result.err_tail or 'ffprobe failed'}")
    try:
        streams = json.loads(result.stdout or b"{}").get("streams", [])
    except json.JSONDecodeError as exc:
        raise SourceError("ffprobe returned invalid output") from exc
    has_video = any(
        s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")
        for s in streams
    )
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    return MediaInfo(has_video, has_audio)


# ----------------------------------------------------------------------- web


def validate_url(url: object) -> str:
    if not isinstance(url, str):
        raise SourceError("URL must be a string")
    url = url.strip()
    if not url or len(url) > MAX_URL_LENGTH or re.search(r"[\s\x00-\x1f]", url):
        raise SourceError("Invalid URL")
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise SourceError("Only http:// and https:// URLs are supported")
    return url


def _ytdlp_base(settings: Settings) -> list[str]:
    cmd = [settings.ytdlp, "--no-warnings", "--no-color"]
    if settings.js_runtime:
        cmd += ["--js-runtimes", settings.js_runtime]
    return cmd


def probe_url(settings: Settings, url: str) -> str:
    """Check a web URL with yt-dlp and return its title."""
    url = validate_url(url)
    cmd = [*_ytdlp_base(settings), "-J", "--flat-playlist", "--no-playlist", "--", url]
    try:
        result = procs.run(cmd, timeout=settings.probe_timeout)
    except TimeoutError as exc:
        raise SourceError("Timed out looking up that URL") from exc
    except FileNotFoundError as exc:
        raise SourceError("yt-dlp is not installed") from exc
    if result.returncode != 0:
        raise SourceError(f"Cannot play that URL: {result.err_tail or 'yt-dlp failed'}")
    try:
        info = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise SourceError("yt-dlp returned invalid output") from exc
    if not isinstance(info, dict):
        raise SourceError("yt-dlp returned invalid output")
    if info.get("_type") == "playlist":
        raise SourceError("Playlists and channels are not supported; use a single video URL")
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        raise SourceError("Live streams are not supported")
    title = str(info.get("title") or "").strip()
    return title[:200] or "Web video"


MAX_QUERY_LENGTH = 200
SEARCH_RESULTS = 10


def search_videos(settings: Settings, query: object) -> list[dict]:
    """Search YouTube through yt-dlp (no API key). Returns up to 10 results."""
    if not isinstance(query, str) or not query.strip():
        raise SourceError("Type something to search for")
    query = " ".join(query.split())
    if len(query) > MAX_QUERY_LENGTH or re.search(r"[\x00-\x1f]", query):
        raise SourceError("Invalid search")
    # After "--", so a query that starts with "-" is not taken as an option.
    cmd = [
        *_ytdlp_base(settings), "-J", "--flat-playlist", "--", f"ytsearch{SEARCH_RESULTS}:{query}",
    ]  # fmt: skip
    try:
        result = procs.run(cmd, timeout=settings.probe_timeout)
    except TimeoutError as exc:
        raise SourceError("Timed out searching") from exc
    except FileNotFoundError as exc:
        raise SourceError("yt-dlp is not installed") from exc
    if result.returncode != 0:
        raise SourceError(f"Search failed: {result.err_tail or 'yt-dlp failed'}")
    try:
        entries = json.loads(result.stdout).get("entries") or []
    except (json.JSONDecodeError, AttributeError) as exc:
        raise SourceError("yt-dlp returned invalid output") from exc
    found = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        vid = entry.get("id")
        url = entry.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else None)
        try:
            url = validate_url(url)
        except SourceError:
            continue
        duration = entry.get("duration")
        found.append(
            {
                "title": str(entry.get("title") or url)[:200],
                "url": url,
                "channel": str(entry.get("channel") or entry.get("uploader") or "")[:100],
                "duration": format_seconds(duration)
                if isinstance(duration, int | float) and duration >= 0
                else None,
                "live": bool(entry.get("is_live") or entry.get("live_status") == "is_live"),
            }
        )
    return found


def download(
    settings: Settings, url: str, dest_dir: Path, cancel: threading.Event | None = None
) -> Path:
    """Download a web video into ``dest_dir`` as ``src.<ext>``."""
    height = settings.max_download_height
    fmt = f"bv*[height<=?{height}]+ba/b[height<=?{height}]/bv*+ba/b"
    cmd = [
        *_ytdlp_base(settings), "--no-playlist", "--no-mtime", "--no-part",
        "-f", fmt, "--merge-output-format", "mkv",
        "-o", "src.%(ext)s", "--", validate_url(url),
    ]  # fmt: skip
    result = procs.run(cmd, cwd=str(dest_dir), timeout=settings.download_timeout, cancel=cancel)
    if result.returncode != 0:
        raise SourceError(f"Download failed: {result.err_tail or 'yt-dlp failed'}")
    files = [
        p
        for p in dest_dir.glob("src.*")
        if p.suffix not in (".part", ".ytdl", ".temp") and p.is_file()
    ]
    if not files:
        raise SourceError("Download produced no file")
    return max(files, key=lambda p: p.stat().st_size)
