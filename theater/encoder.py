"""Build and run the ffmpeg process for one item."""

from __future__ import annotations

import collections
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path

from . import procs
from .config import Settings
from .sources import format_seconds

MAX_OVERLAY_CHARS = 100


@dataclass(frozen=True)
class Options:
    """Per-item options, already validated."""

    start: float = 0.0
    overlay: tuple[str, str] | None = None
    boost: tuple[int, int] | None = None  # (gain, volume)

    def labels(self) -> list[str]:
        out = []
        if self.overlay:
            out.append(f"corner overlay ({self.overlay[0]} / {self.overlay[1]})")
        if self.start:
            out.append(f"skip ahead {format_seconds(self.start)}")
        if self.boost:
            out.append(f"volume boost ({self.boost[0]}, {self.boost[1]})")
        return out


@dataclass
class Job:
    src: Path
    workdir: Path
    has_audio: bool
    options: Options = field(default_factory=Options)
    subtitles: Path | None = None  # sidecar file to burn in
    burst: bool = False  # the stream was idle: let viewers buffer quickly


@dataclass(frozen=True)
class Prepared:
    subtitle_name: str | None
    overlay: bool


def clean_text(text: str) -> str:
    return " ".join(text.split())[:MAX_OVERLAY_CHARS]


def filter_path(path: str) -> str:
    """Escape a file path for use as an ffmpeg filter option in a command line."""
    path = path.replace("\\", "/")
    for ch in ":',[];":
        path = path.replace(ch, "\\\\" + ch)
    return path


def prepare(settings: Settings, job: Job) -> Prepared:
    """Write the small helper files next to the output, under fixed names."""
    job.workdir.mkdir(parents=True, exist_ok=True)
    subtitle_name = None
    if job.subtitles is not None:
        subtitle_name = "sub" + job.subtitles.suffix.lower()
        shutil.copyfile(job.subtitles, job.workdir / subtitle_name)
    overlay = False
    if job.options.overlay and settings.font:
        for name, text in zip(("t1.txt", "t2.txt"), job.options.overlay, strict=True):
            (job.workdir / name).write_text(clean_text(text), encoding="utf-8")
        overlay = True
    return Prepared(subtitle_name, overlay)


def video_filter(settings: Settings, job: Job, prepared: Prepared) -> str:
    w, h = settings.width, settings.height
    chain = [
        "scale=w='iw*sar':h=ih",
        "setsar=1",
        f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2",
        f"pad={w}:{h}:-1:-1",
        "setsar=1",
        f"fps={settings.fps}",
    ]
    if prepared.subtitle_name:
        start = job.options.start
        if start:
            chain.append(f"setpts=PTS+{start:g}/TB")
        chain.append(f"subtitles={prepared.subtitle_name}")
        if start:
            chain.append("setpts=PTS-STARTPTS")
    if prepared.overlay and settings.font:
        font = filter_path(str(settings.font))
        common = f"fontfile={font}:expansion=none:fontcolor=white:box=1:x=w*0.05"
        chain.append(f"drawtext=textfile=t1.txt:{common}:y=h*0.03:fontsize=h/28:boxcolor=black@0.8")
        chain.append(
            f"drawtext=textfile=t2.txt:{common}:y=h*0.07:fontsize=h/16:boxcolor=0x97232f@0.9"
        )
    chain.append("format=yuv420p")
    return ",".join(chain)


def build_command(settings: Settings, job: Job, prepared: Prepared) -> list[str]:
    cmd = [settings.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]
    if job.options.start:
        cmd += ["-ss", f"{job.options.start:g}"]
    cmd += ["-readrate", "1"]
    if job.burst:
        cmd += ["-readrate_initial_burst", "4"]
    cmd += ["-i", str(job.src)]
    if job.has_audio:
        cmd += ["-map", "0:v:0", "-map", "0:a:0"]
    else:  # a silent second input so every item has the same stream layout
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        cmd += ["-map", "0:v:0", "-map", "1:a", "-shortest"]
    cmd += ["-vf", video_filter(settings, job, prepared)]
    if job.options.boost:
        gain, volume = job.options.boost
        cmd += ["-af", f"compand=.3 .3:1 1:-90/-60 -60/-40 -40/-30 -20/-20:6:{gain}:{volume}:0.2"]
    cmd += [
        "-c:v", "libx264", "-preset", settings.preset, "-crf", str(settings.crf),
        "-maxrate", settings.maxrate, "-bufsize", settings.bufsize,
        "-force_key_frames", "expr:gte(t,n_forced*2)",
        "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
        "-f", "segment", "-segment_format", "mpegts",
        "-segment_time", f"{settings.segment_time:g}", "-segment_time_delta", "0.05",
        "-segment_list", "list.csv", "-segment_list_type", "csv", "s%05d.ts",
    ]  # fmt: skip
    return cmd


class Encoder:
    """One running ffmpeg for one item, with its stderr tail captured."""

    def __init__(self, settings: Settings, job: Job):
        self.settings = settings
        self.job = job
        self.proc: subprocess.Popen | None = None
        self._stderr: collections.deque[str] = collections.deque(maxlen=30)
        self._reader: threading.Thread | None = None

    def start(self) -> None:
        prepared = prepare(self.settings, self.job)
        cmd = build_command(self.settings, self.job, prepared)
        self.proc = procs.popen(
            cmd,
            cwd=str(self.job.workdir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        self._reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._reader.start()

    def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        for line in iter(self.proc.stderr.readline, b""):
            self._stderr.append(line.decode("utf-8", "replace").rstrip())

    def poll(self) -> int | None:
        return self.proc.poll() if self.proc else None

    def kill(self) -> None:
        if self.proc:
            procs.kill_tree(self.proc)

    def close(self) -> None:
        """Wait for the process, the stderr reader, and release the pipes."""
        if self.proc:
            self.proc.wait()
        if self._reader:
            self._reader.join(timeout=5)
        if self.proc:
            procs.close_pipes(self.proc)

    @property
    def stderr_tail(self) -> str:
        return procs.tail("\n".join(self._stderr))
