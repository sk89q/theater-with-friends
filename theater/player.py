"""Queue, history and skip, with a prefetch thread and a playback thread."""

from __future__ import annotations

import logging
import re
import secrets
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from . import sources
from .config import Settings
from .encoder import MAX_OVERLAY_CHARS, Encoder, Job, Options, clean_text
from .playlist import CsvTail, LivePlaylist
from .procs import Cancelled
from .video_settings import SettingsStore

log = logging.getLogger("theater.player")

PREFETCH_AHEAD = 2
HISTORY_LIMIT = 50
UPCOMING_SHOWN = 5
POLL_INTERVAL = 0.5
_ITEM_DIR = re.compile(r"^[0-9a-f]+-\d+$")

# Item states
QUEUED, DOWNLOADING, READY, PLAYING, DONE, FAILED, SKIPPED = (
    "queued", "downloading", "ready", "playing", "done", "failed", "skipped",
)  # fmt: skip


@dataclass(eq=False)
class Item:
    qid: int
    kind: str  # "web" or "file"
    source: str  # URL, or path relative to the content directory
    name: str
    options: Options
    dirname: str
    state: str = QUEUED
    error: str | None = None
    queued_at: float = field(default_factory=time.time)
    started_at: float | None = None
    media: Path | None = None  # local file to encode
    has_audio: bool = True
    subtitles: Path | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    skipped: bool = False
    encoded_with: dict | None = None  # settings it was encoded with, once it starts
    download_height: int | None = None  # height limit its download used (web items)

    def as_dict(self) -> dict:
        return {
            "qid": self.qid,
            "type": self.kind,
            "name": self.name,
            "filters": self.options.labels(),
            "state": self.state,
            "error": self.error,
            "queued": self.queued_at,
            "started": self.started_at,
            "encoded_with": self.encoded_with,
            "download_height": self.download_height,
        }


def parse_filters(raw: object) -> Options:
    """Turn the RPC filter list into validated Options."""
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise sources.SourceError("filters must be a list")
    start, overlay, boost = 0.0, None, None
    for entry in raw:
        if not isinstance(entry, dict) or not isinstance(entry.get("data", {}), dict):
            raise sources.SourceError("Invalid filter")
        kind, data = entry.get("type"), entry.get("data", {})
        if kind == "skip-time":
            start = sources.parse_start_time(data.get("time"))
        elif kind == "corner-overlay":
            texts = []
            for key in ("text1", "text2"):
                value = data.get(key)
                if not isinstance(value, str) or not clean_text(value):
                    raise sources.SourceError("Overlay needs two lines of text")
                if len(value) > MAX_OVERLAY_CHARS * 2:
                    raise sources.SourceError("Overlay text is too long")
                texts.append(clean_text(value))
            overlay = (texts[0], texts[1])
        elif kind == "volume-boost":
            gain, volume = _whole(data.get("gain")), _whole(data.get("volume"))
            if not 0 <= gain <= 40:
                raise sources.SourceError("Volume boost gain must be 0 to 40")
            if not -90 <= volume <= 0:
                raise sources.SourceError("Volume boost volume must be -90 to 0")
            boost = (gain, volume)
        else:
            raise sources.SourceError(f"Unknown filter type: {kind!r}")
    return Options(start=start, overlay=overlay, boost=boost)


def _whole(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise sources.SourceError("Volume boost needs numbers")
    try:
        number = float(value)
    except ValueError as exc:
        raise sources.SourceError("Volume boost needs numbers") from exc
    if number != int(number):
        raise sources.SourceError("Volume boost needs whole numbers")
    return int(number)


class Player:
    def __init__(self, settings: Settings, store: SettingsStore | None = None):
        self.settings = settings
        # Editable video settings. Without a store they live in memory only.
        self.store = store or SettingsStore(settings, None)
        self.boot_id = secrets.token_hex(4)
        self.playlist = LivePlaylist(
            settings.work_dir,
            window=settings.window,
            keep_extra=settings.keep_extra,
            segment_time=settings.segment_time,
        )
        self._cond = threading.Condition()
        self._queue: list[Item] = []
        self._history: deque[Item] = deque(maxlen=HISTORY_LIMIT)
        self._current: Item | None = None
        self._encoder: Encoder | None = None
        self._counter = 0
        self._last_end: float | None = None
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # ------------------------------------------------------------- lifecycle

    def start(self) -> None:
        self.clear_work_dir()
        self._threads = [
            threading.Thread(target=self._prefetch_loop, name="prefetch", daemon=True),
            threading.Thread(target=self._playback_loop, name="playback", daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            for item in [*self._queue, *([self._current] if self._current else [])]:
                item.cancel.set()
            encoder = self._encoder
            self._cond.notify_all()
        if encoder:
            encoder.kill()
        for thread in self._threads:
            thread.join(timeout=15)

    def clear_work_dir(self) -> None:
        work = self.settings.work_dir
        work.mkdir(parents=True, exist_ok=True)
        for child in work.iterdir():
            if child.is_dir() and _ITEM_DIR.match(child.name):
                shutil.rmtree(child, ignore_errors=True)

    # --------------------------------------------------------------- queueing

    def enqueue(self, kind: str, data: object, filters: object = None) -> Item:
        """Validate and queue an item. Blocks while a URL is looked up."""
        if not isinstance(data, dict):
            raise sources.SourceError("data must be an object")
        options = parse_filters(filters)
        media: Path | None = None
        has_audio = True
        subtitles: Path | None = None
        if kind == "file":
            path = data.get("path")
            if not isinstance(path, str) or not path:
                raise sources.SourceError("A file needs a path")
            media = sources.resolve_file(self.settings.content_dir, path)
            info = sources.probe_media(self.settings, media)
            if not info.has_video:
                raise sources.SourceError("That file has no video stream")
            has_audio = info.has_audio
            subtitles = sources.find_sidecar_subtitles(media)
            source, name = path, media.stem
        elif kind == "web":
            source = sources.validate_url(data.get("url"))
            name = sources.probe_url(self.settings, source)
        else:
            raise sources.SourceError(f"Unknown source type: {kind!r}")
        with self._cond:
            self._counter += 1
            item = Item(
                qid=self._counter,
                kind=kind,
                source=source,
                name=name,
                options=options,
                dirname=f"{self.boot_id}-{self._counter}",
                state=READY if kind == "file" else QUEUED,
                media=media,
                has_audio=has_audio,
                subtitles=subtitles,
            )
            self._queue.append(item)
            self._cond.notify_all()
        log.info("Queued #%d %s (%s)", item.qid, item.name, kind)
        return item

    def skip(self, qid: int) -> bool:
        """Skip a queued item, or the one playing. Returns False if not found."""
        encoder = removed = None
        downloading = False
        with self._cond:
            if self._current is not None and self._current.qid == qid:
                self._current.skipped = True
                self._current.cancel.set()
                encoder = self._encoder
            else:
                removed = next((i for i in self._queue if i.qid == qid), None)
                if removed is None:
                    return False
                self._queue.remove(removed)
                removed.skipped = True
                removed.cancel.set()  # stops a download in progress
                downloading = removed.state == DOWNLOADING
                removed.state = SKIPPED
                self._history.appendleft(removed)
                self._cond.notify_all()
        if encoder:
            encoder.kill()
        if removed is not None and not downloading:
            self._cleanup(removed)  # a download in progress cleans up after itself
        return True

    def _cleanup(self, item: Item) -> None:
        self._remove_media(item)
        self.playlist.finish_item(item.dirname)

    def snapshot(self) -> dict:
        with self._cond:
            return {
                "queue": [i.as_dict() for i in self._queue],
                "current": self._current.as_dict() if self._current else None,
                "history": [i.as_dict() for i in self._history],
            }

    def status(self) -> dict:
        """Public view: titles only, no paths or URLs."""
        with self._cond:
            now = self._current.name if self._current else None
            upcoming = [i.name for i in self._queue[:UPCOMING_SHOWN]]
        return {"now": now, "next": upcoming[0] if upcoming else None, "upcoming": upcoming}

    # ---------------------------------------------------------------- prefetch

    def _prefetch_loop(self) -> None:
        while not self._stop.is_set():
            with self._cond:
                item = next(
                    (
                        i
                        for i in self._queue[:PREFETCH_AHEAD]
                        if i.kind == "web" and i.state == QUEUED
                    ),
                    None,
                )
                if item is None:
                    self._cond.wait(timeout=1.0)
                    continue
                item.state = DOWNLOADING
                snapshot = self.store.overlay(self.settings)
                item.download_height = snapshot.max_download_height
            self._download(item, snapshot)

    def _download(self, item: Item, snapshot: Settings) -> None:
        workdir = self.settings.work_dir / item.dirname
        error, cancelled = None, False
        try:
            workdir.mkdir(parents=True, exist_ok=True)
            media = sources.download(snapshot, item.source, workdir, item.cancel)
            info = sources.probe_media(self.settings, media)
            if not info.has_video:
                raise sources.SourceError("That download has no video stream")
            item.media, item.has_audio = media, info.has_audio
        except Cancelled:
            cancelled = True
        except Exception as exc:
            log.warning("Download of #%d failed: %s", item.qid, exc)
            error = str(exc)
        with self._cond:
            if item.state == DOWNLOADING and not cancelled:
                if error is None:
                    item.state = READY
                else:
                    item.state, item.error = FAILED, error
            self._cond.notify_all()
        if item.skipped:
            self._cleanup(item)

    def _remove_media(self, item: Item) -> None:
        """Delete a downloaded source file (never a file in the content dir)."""
        if item.kind != "web":
            return
        workdir = self.settings.work_dir / item.dirname
        for path in workdir.glob("src.*"):
            path.unlink(missing_ok=True)

    # ---------------------------------------------------------------- playback

    def _take_next(self) -> Item | None:
        with self._cond:
            while not self._stop.is_set():
                if self._queue and self._queue[0].state in (READY, FAILED):
                    item = self._queue.pop(0)
                    self._current = item
                    return item
                self._cond.wait(timeout=1.0)
        return None

    def _playback_loop(self) -> None:
        while (item := self._take_next()) is not None:
            try:
                self._play(item)
            except Exception as exc:  # never let the thread die
                log.exception("Playback of #%d crashed", item.qid)
                item.state, item.error = FAILED, str(exc)
            self._finish(item)

    def _finish(self, item: Item) -> None:
        self._cleanup(item)
        with self._cond:
            self._current = None
            self._encoder = None
            self._history.appendleft(item)
            self._last_end = time.monotonic()
            self._cond.notify_all()
        log.info("Finished #%d %s: %s", item.qid, item.name, item.state)

    def _play(self, item: Item) -> None:
        if item.state == FAILED:
            return
        assert item.media is not None
        idle = self._last_end is None or time.monotonic() - self._last_end > 1.0
        workdir = self.settings.work_dir / item.dirname
        job = Job(
            src=item.media,
            workdir=workdir,
            has_audio=item.has_audio,
            options=item.options,
            subtitles=item.subtitles,
            burst=idle,
        )
        snapshot = self.store.overlay(self.settings)  # one item never mixes old and new
        encoder = Encoder(snapshot, job)
        with self._cond:
            if item.skipped:
                item.state = SKIPPED
                return
            item.state, item.started_at = PLAYING, time.time()
            item.encoded_with = {
                "box": f"{snapshot.width}x{snapshot.height}",
                "preset": snapshot.preset,
                "crf": snapshot.crf,
                "maxrate": snapshot.maxrate,
                "bufsize": snapshot.bufsize,
            }
            self._encoder = encoder
            encoder.start()
        tail = CsvTail(workdir / "list.csv")
        count = 0
        try:
            while True:
                finished = encoder.poll() is not None
                for name, duration in tail.read():
                    self.playlist.add_segment(item.dirname, name, duration)
                    count += 1
                self.playlist.prune()
                if finished:
                    break
                self._stop.wait(POLL_INTERVAL)
                if self._stop.is_set():
                    encoder.kill()
        finally:
            encoder.close()
        code = encoder.proc.returncode if encoder.proc else None
        if item.skipped or self._stop.is_set():
            item.state = SKIPPED
        elif code != 0:
            item.state, item.error = FAILED, encoder.stderr_tail or f"ffmpeg exited with {code}"
        elif count == 0:
            item.state, item.error = FAILED, "Nothing was produced (start time past the end?)"
        else:
            item.state = DONE
