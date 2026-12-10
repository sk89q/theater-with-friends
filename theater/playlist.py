"""The live HLS playlist, assembled by us from per-item segments."""

from __future__ import annotations

import math
import re
import shutil
import threading
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

SEGMENT_NAME = re.compile(r"^s\d{5}\.ts$")


@dataclass(frozen=True)
class Segment:
    seq: int
    item: str  # item directory name, "<boot-id>-<n>"
    name: str  # "s00000.ts"
    duration: float
    discontinuity: bool  # first segment of an item (except the very first)


class CsvTail:
    """Read new complete ``file,start,end`` lines of ffmpeg's segment list."""

    def __init__(self, path: Path):
        self.path = path
        self._pos = 0

    def read(self) -> list[tuple[str, float]]:
        try:
            with open(self.path, "rb") as f:
                f.seek(self._pos)
                data = f.read()
        except FileNotFoundError:
            return []
        end = data.rfind(b"\n")
        if end < 0:
            return []  # nothing complete yet
        self._pos += end + 1
        out = []
        for line in data[: end + 1].decode("utf-8", "replace").splitlines():
            parts = line.strip().split(",")
            if len(parts) != 3 or not SEGMENT_NAME.match(parts[0]):
                continue
            try:
                start, stop = float(parts[1]), float(parts[2])
            except ValueError:
                continue
            out.append((parts[0], max(stop - start, 0.0)))
        return out


class LivePlaylist:
    """Sliding live playlist over segments from many ffmpeg runs.

    Sequence numbers start at the current epoch seconds, so a restarted server
    never goes backwards. ``prune`` deletes files that left the window.
    """

    def __init__(
        self,
        work_dir: Path,
        *,
        window: int = 6,
        keep_extra: int = 4,
        segment_time: float = 2.0,
        base: int | None = None,
    ):
        self.work_dir = work_dir
        self.window = window
        self.keep_extra = keep_extra
        self.target_duration = math.ceil(segment_time) + 1
        base = int(time.time()) if base is None else base
        self._next_seq = base
        self._disc_base = base
        self._lock = threading.Lock()
        self._segments: list[Segment] = []  # served segments, oldest first
        self._known: set[tuple[str, str]] = set()
        self._item_count: Counter[str] = Counter()  # served segments per item
        self._finished: set[str] = set()
        self._seen_first: set[str] = set()
        self._started = False
        self._trash: list[Path] = []  # files we failed to delete, retried later
        self._dead_dirs: set[Path] = set()
        self._discontinuities_dropped = 0

    # --------------------------------------------------------------- writing

    def add_segment(self, item: str, name: str, duration: float) -> Segment:
        with self._lock:
            first = item not in self._seen_first
            self._seen_first.add(item)
            seg = Segment(self._next_seq, item, name, duration, first and self._started)
            self._started = True
            self._next_seq += 1
            self._segments.append(seg)
            self._known.add((item, name))
            self._item_count[item] += 1
            return seg

    def finish_item(self, item: str) -> None:
        """No more segments will come from ``item``."""
        with self._lock:
            self._finished.add(item)
            self._reap_item(item)

    # --------------------------------------------------------------- reading

    def render(self) -> str | None:
        """The playlist text, or None until the first segment exists."""
        with self._lock:
            if not self._segments:
                return None
            shown = self._segments[-self.window :]
            first_seq = shown[0].seq
            dropped = sum(1 for s in self._segments if s.seq < first_seq and s.discontinuity)
            dropped += self._discontinuities_dropped
            lines = [
                "#EXTM3U",
                "#EXT-X-VERSION:3",
                f"#EXT-X-TARGETDURATION:{self.target_duration}",
                f"#EXT-X-MEDIA-SEQUENCE:{first_seq}",
                f"#EXT-X-DISCONTINUITY-SEQUENCE:{self._disc_base + dropped}",
            ]
            for seg in shown:
                if seg.discontinuity:
                    lines.append("#EXT-X-DISCONTINUITY")
                lines.append(f"#EXTINF:{seg.duration:.3f},")
                lines.append(f"{seg.item}/{seg.name}")
            return "\n".join(lines) + "\n"

    def is_known(self, item: str, name: str) -> bool:
        with self._lock:
            return (item, name) in self._known

    def segment_path(self, item: str, name: str) -> Path | None:
        return self.work_dir / item / name if self.is_known(item, name) else None

    # --------------------------------------------------------------- cleanup

    def prune(self) -> None:
        """Drop segments that fell out of the window plus a few spare ones."""
        with self._lock:
            keep = self.window + self.keep_extra
            while len(self._segments) > keep:
                seg = self._segments.pop(0)
                if seg.discontinuity:
                    self._discontinuities_dropped += 1
                self._known.discard((seg.item, seg.name))
                self._item_count[seg.item] -= 1
                self._trash.append(self.work_dir / seg.item / seg.name)
                self._reap_item(seg.item)
            self._empty_trash()

    def _reap_item(self, item: str) -> None:
        if item in self._finished and self._item_count[item] <= 0:
            self._dead_dirs.add(self.work_dir / item)
            self._item_count.pop(item, None)
        self._empty_trash()

    def _empty_trash(self) -> None:
        remaining = []
        for path in self._trash:
            try:
                path.unlink(missing_ok=True)
            except OSError:  # PermissionError on Windows while a client reads it
                remaining.append(path)
        self._trash = remaining
        for directory in list(self._dead_dirs):
            if any(p.parent == directory for p in self._trash):
                continue
            shutil.rmtree(directory, ignore_errors=True)
            if not directory.exists():
                self._dead_dirs.discard(directory)
