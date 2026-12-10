"""Queue, skip and prefetch behaviour with fake ffmpeg and yt-dlp."""

from __future__ import annotations

import threading
import time

import pytest

from theater import player as player_mod
from theater import sources
from theater.player import Player, parse_filters
from theater.procs import Cancelled
from theater.sources import MediaInfo, SourceError


def wait_for(predicate, timeout=5.0, what="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


class FakeEncoder:
    """Stands in for ffmpeg: writes two segments, then runs until released or killed."""

    instances: list[FakeEncoder] = []

    def __init__(self, settings, job):
        self.settings = settings
        self.job = job
        self.release = threading.Event()
        self.killed = False
        self.returncode: int | None = None
        self.fail_with: str | None = None
        self.stderr_tail = ""
        self.proc = self
        FakeEncoder.instances.append(self)

    def start(self):
        self.job.workdir.mkdir(parents=True, exist_ok=True)
        (self.job.workdir / "list.csv").write_text("s00000.ts,0,2\ns00001.ts,2,4\n")
        for n in range(2):
            (self.job.workdir / f"s{n:05d}.ts").write_bytes(b"ts")
        if self.job.src.name.startswith("fail"):
            self.fail_with = "boom: bad input"
            self.release.set()

    def poll(self):
        if self.killed:
            self.returncode = -9
        elif self.release.is_set():
            self.returncode = 1 if self.fail_with else 0
        return self.returncode

    def kill(self):
        self.killed = True

    def close(self):
        if self.fail_with:
            self.stderr_tail = self.fail_with


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    FakeEncoder.instances = []
    monkeypatch.setattr(player_mod, "Encoder", FakeEncoder)
    monkeypatch.setattr(player_mod, "POLL_INTERVAL", 0.02)
    monkeypatch.setattr(
        sources, "probe_media", lambda s, p: MediaInfo(has_video=p.suffix != ".mp3", has_audio=True)
    )


@pytest.fixture
def player(settings):
    p = Player(settings)
    p.start()
    yield p
    for enc in FakeEncoder.instances:
        enc.release.set()
    p.stop()


def add_file(settings, name="a.mp4"):
    (settings.content_dir / name).write_bytes(b"x")
    return name


def finish_current(player):
    wait_for(lambda: FakeEncoder.instances, what="encoder to start")
    FakeEncoder.instances[-1].release.set()


def test_filters_are_parsed_strictly():
    opts = parse_filters(
        [
            {"type": "skip-time", "data": {"time": "1:30"}},
            {"type": "corner-overlay", "data": {"text1": " a\nb ", "text2": "c"}},
            {"type": "volume-boost", "data": {"gain": 6, "volume": -20}},
        ]
    )
    assert opts.start == 90 and opts.overlay == ("a b", "c") and opts.boost == (6, -20)
    assert parse_filters(None).start == 0


@pytest.mark.parametrize(
    "raw",
    [
        "x",
        [5],
        [{"type": "nope", "data": {}}],
        [{"type": "skip-time", "data": {"time": "abc123"}}],
        [{"type": "skip-time", "data": {}}],
        [{"type": "corner-overlay", "data": {"text1": "a", "text2": ""}}],
        [{"type": "corner-overlay", "data": {"text1": "a" * 300, "text2": "b"}}],
        [{"type": "volume-boost", "data": {"gain": 99, "volume": -20}}],
        [{"type": "volume-boost", "data": {"gain": 5, "volume": 10}}],
        [{"type": "volume-boost", "data": {"gain": "x", "volume": -1}}],
        [{"type": "volume-boost", "data": {"gain": 1.5, "volume": -1}}],
        [{"type": "volume-boost", "data": {"gain": True, "volume": -1}}],
    ],
)
def test_bad_filters_are_rejected(raw):
    with pytest.raises(SourceError):
        parse_filters(raw)


def test_enqueue_validation(settings, player):
    with pytest.raises(SourceError):
        player.enqueue("file", {"path": "missing.mp4"})
    with pytest.raises(SourceError):
        player.enqueue("file", {"path": "../outside.mp4"})
    with pytest.raises(SourceError, match="no video"):
        player.enqueue("file", {"path": add_file(settings, "song.mp3")})
    with pytest.raises(SourceError):
        player.enqueue("graphics", {})
    with pytest.raises(SourceError):
        player.enqueue("file", "not a dict")
    with pytest.raises(SourceError):
        player.enqueue("web", {"url": "file:///etc/passwd"})
    assert player.snapshot()["queue"] == []


def test_plays_in_order_and_records_history(settings, player):
    first = player.enqueue("file", {"path": add_file(settings, "a.mp4")})
    second = player.enqueue("file", {"path": add_file(settings, "b.mp4")})
    assert (first.qid, second.qid) == (1, 2)
    wait_for(lambda: player.snapshot()["current"], what="playback")
    assert player.snapshot()["current"]["name"] == "a"
    assert player.status() == {"now": "a", "next": "b", "upcoming": ["b"]}
    finish_current(player)
    wait_for(lambda: player.snapshot()["current"]["qid"] == 2, what="second item")
    FakeEncoder.instances[-1].release.set()
    wait_for(lambda: len(player.snapshot()["history"]) == 2)
    assert [h["state"] for h in player.snapshot()["history"]] == ["done", "done"]
    assert player.status() == {"now": None, "next": None, "upcoming": []}
    text = player.playlist.render()
    assert "#EXT-X-DISCONTINUITY\n" in text and text.count(".ts") == 4


def test_failed_item_records_error_and_playback_continues(settings, player):
    player.enqueue("file", {"path": add_file(settings, "fail.mp4")})
    player.enqueue("file", {"path": add_file(settings, "ok.mp4")})
    wait_for(lambda: len(player.snapshot()["history"]) == 1, what="failure")
    failed = player.snapshot()["history"][0]
    assert failed["state"] == "failed" and "boom" in failed["error"]
    wait_for(lambda: player.snapshot()["current"], what="next item")
    assert player.snapshot()["current"]["name"] == "ok"


def test_skip_current_kills_the_encoder(settings, player):
    item = player.enqueue("file", {"path": add_file(settings)})
    wait_for(lambda: FakeEncoder.instances)
    assert player.skip(item.qid)
    wait_for(lambda: player.snapshot()["history"])
    assert FakeEncoder.instances[0].killed
    assert player.snapshot()["history"][0]["state"] == "skipped"
    assert player.snapshot()["current"] is None


def test_skip_queued_item(settings, player):
    player.enqueue("file", {"path": add_file(settings, "a.mp4")})
    queued = player.enqueue("file", {"path": add_file(settings, "b.mp4")})
    wait_for(lambda: FakeEncoder.instances)
    assert player.skip(queued.qid)
    assert player.snapshot()["queue"] == []
    assert player.snapshot()["history"][0]["state"] == "skipped"
    assert not player.skip(queued.qid)
    assert not player.skip(999)


def test_status_never_leaks_paths_or_urls(settings, player, monkeypatch):
    monkeypatch.setattr(sources, "probe_url", lambda s, u: "Cool video")
    monkeypatch.setattr(sources, "download", lambda *a, **k: threading.Event().wait())
    player.enqueue("file", {"path": add_file(settings, "movie.mp4")})
    player.enqueue("web", {"url": "https://secret.example/watch?v=abc"})
    wait_for(lambda: FakeEncoder.instances)
    text = repr(player.status())
    assert "secret.example" not in text and "movie.mp4" not in text
    assert player.status() == {"now": "movie", "next": "Cool video", "upcoming": ["Cool video"]}
    for enc in FakeEncoder.instances:
        enc.release.set()


class FakeWeb:
    def __init__(self, monkeypatch, settings):
        self.downloads: list[str] = []
        self.heights: list[int] = []
        self.started = threading.Event()
        self.gate = threading.Event()
        monkeypatch.setattr(sources, "probe_url", lambda s, u: f"title of {u}")
        monkeypatch.setattr(sources, "download", self.download)
        self.settings = settings

    def download(self, settings, url, dest_dir, cancel=None):
        self.downloads.append(url)
        self.heights.append(settings.max_download_height)
        self.started.set()
        while not self.gate.is_set():
            if cancel is not None and cancel.is_set():
                raise Cancelled
            time.sleep(0.01)
        path = dest_dir / "src.mkv"
        path.write_bytes(b"x")
        return path


def test_prefetch_covers_only_the_next_two_positions(settings, player, monkeypatch):
    web = FakeWeb(monkeypatch, settings)
    web.gate.set()
    for n in range(4):
        player.enqueue("web", {"url": f"https://example.com/{n}"})
    wait_for(lambda: len(web.downloads) == 3, what="three downloads")
    time.sleep(0.3)
    # item 0 is playing; items 1 and 2 are the next two positions; item 3 waits
    assert sorted(web.downloads) == [f"https://example.com/{n}" for n in range(3)]
    assert FakeEncoder.instances[0].job.src.name == "src.mkv"
    FakeEncoder.instances[0].release.set()
    wait_for(lambda: len(web.downloads) == 4, what="the last download")
    wait_for(lambda: len(FakeEncoder.instances) == 2)
    for enc in FakeEncoder.instances:
        enc.release.set()
    # downloaded sources are deleted after playing
    wait_for(lambda: len(player.snapshot()["history"]) >= 2)
    first = settings.work_dir / f"{player.boot_id}-1"
    assert not list(first.glob("src.*"))


def test_skipping_a_download_cancels_it(settings, player, monkeypatch):
    web = FakeWeb(monkeypatch, settings)
    item = player.enqueue("web", {"url": "https://example.com/slow"})
    assert web.started.wait(5)
    assert player.snapshot()["queue"][0]["state"] == "downloading"
    assert player.skip(item.qid)
    wait_for(lambda: not list(settings.work_dir.glob("*-*")), what="work dir cleanup")
    assert player.snapshot()["queue"] == []
    assert FakeEncoder.instances == []


def test_failed_download_is_recorded_and_skipped_over(settings, player, monkeypatch):
    monkeypatch.setattr(sources, "probe_url", lambda s, u: "Bad")

    def broken(*a, **k):
        raise SourceError("Download failed: 403")

    monkeypatch.setattr(sources, "download", broken)
    player.enqueue("web", {"url": "https://example.com/x"})
    wait_for(lambda: player.snapshot()["history"])
    entry = player.snapshot()["history"][0]
    assert entry["state"] == "failed" and "403" in entry["error"]


def test_work_dir_is_cleared_at_startup_but_only_our_dirs(settings):
    work = settings.work_dir
    (work / "deadbeef-3").mkdir(parents=True)
    (work / "deadbeef-3" / "s00000.ts").write_bytes(b"x")
    (work / "keep.txt").write_text("mine")
    (work / "other").mkdir()
    Player(settings).clear_work_dir()
    assert not (work / "deadbeef-3").exists()
    assert (work / "keep.txt").exists() and (work / "other").exists()


def test_history_is_bounded(settings, player):
    for n in range(player_mod.HISTORY_LIMIT + 5):
        item = player.enqueue("file", {"path": add_file(settings, f"{n}.mp4")})
        if n:
            player.skip(item.qid)
    assert len(player.snapshot()["history"]) <= player_mod.HISTORY_LIMIT


def test_item_started_after_a_settings_change_uses_the_new_values(settings, player):
    add_file(settings, "a.mp4")
    add_file(settings, "b.mp4")
    player.enqueue("file", {"path": "a.mp4"})
    wait_for(lambda: FakeEncoder.instances, what="first encoder")
    first = FakeEncoder.instances[0]
    player.store.update({"width": 854, "height": 480, "crf": 26})
    player.enqueue("file", {"path": "b.mp4"})
    assert (first.settings.width, first.settings.height) == (1280, 720)  # unchanged
    first.release.set()
    wait_for(lambda: len(FakeEncoder.instances) == 2, what="second encoder")
    second = FakeEncoder.instances[1]
    assert (second.settings.width, second.settings.height, second.settings.crf) == (854, 480, 26)
    snap = player.snapshot()
    assert snap["current"]["encoded_with"] == {
        "box": "854x480",
        "preset": "veryfast",
        "crf": 26,
        "maxrate": "3500k",
        "bufsize": "7000k",
    }
    assert snap["history"][0]["encoded_with"]["box"] == "1280x720"
    assert snap["history"][0]["download_height"] is None


def test_encoder_gets_cleaned_environment_defaults(settings):
    from dataclasses import replace

    p = Player(replace(settings, maxrate="6m", bufsize="12m"))
    assert p.store.overlay(p.settings).maxrate == "6000k"


def test_download_uses_the_height_snapshot_and_records_it(settings, player, monkeypatch):
    web = FakeWeb(monkeypatch, settings)
    web.gate.set()
    player.store.update({"max_download_height": 480})
    player.enqueue("web", {"url": "https://example.com/0"})
    wait_for(lambda: web.heights, what="download")
    assert web.heights == [480]
    wait_for(lambda: player.snapshot()["current"] or player.snapshot()["history"])
    everything = [
        *player.snapshot()["queue"],
        player.snapshot()["current"],
        *player.snapshot()["history"],
    ]
    assert [i["download_height"] for i in everything if i] == [480]


def test_skipped_item_keeps_encoded_with_null(settings, player):
    add_file(settings, "a.mp4")
    add_file(settings, "b.mp4")
    player.enqueue("file", {"path": "a.mp4"})
    queued = player.enqueue("file", {"path": "b.mp4"})
    wait_for(lambda: FakeEncoder.instances, what="first encoder")
    player.skip(queued.qid)
    finish_current(player)
    wait_for(lambda: len(player.snapshot()["history"]) == 1)
    assert all(h["encoded_with"] is None for h in player.snapshot()["history"] if h["qid"] == 2)


def test_player_without_a_store_still_works(settings):
    p = Player(settings)
    assert p.store.overrides == {} and p.store.overlay(settings).width == settings.width
