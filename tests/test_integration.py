"""End-to-end tests with a real ffmpeg (run with ``pytest -m integration``)."""

from __future__ import annotations

import functools
import http.server
import json
import re
import shutil
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from theater.config import find_font
from theater.encoder import Encoder, Job, Options
from theater.player import Player
from theater.web import create_app

pytestmark = pytest.mark.integration


def ffprobe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format",
         str(path)],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return json.loads(out.stdout)


def mean_volume(path: Path) -> float:
    run = subprocess.run(
        ["ffmpeg", "-i", str(path), "-vn", "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    match = re.search(r"mean_volume: (-?[\d.]+|-inf) dB", run.stderr)
    assert match, run.stderr
    return float("-inf") if match.group(1) == "-inf" else float(match.group(1))


def wait_for(predicate, timeout: float, what: str):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")


def run_encoder(settings, job: Job, timeout: float = 60) -> Path:
    enc = Encoder(settings, job)
    enc.start()
    wait_for(lambda: enc.poll() is not None, timeout, "ffmpeg to finish")
    enc.close()
    assert enc.proc.returncode == 0, enc.stderr_tail
    return job.workdir


def segments_of(workdir: Path) -> list[Path]:
    return sorted(workdir.glob("s*.ts"))


@pytest.fixture
def player(settings):
    p = Player(settings)
    p.start()
    yield p
    p.stop()


def test_plays_items_in_order_with_one_live_playlist(settings, clips, player, tmp_path):
    for key in ("fourthree", "anamorphic", "noaudio"):
        shutil.copy(clips[key], settings.content_dir / f"{key}.mp4")
        player.enqueue("file", {"path": f"{key}.mp4"})
    client = TestClient(create_app(player, settings))
    assert client.get("/hls/live.m3u8").status_code in (200, 404)

    seen: dict[str, bytes] = {}  # url -> bytes, in first-seen order
    discontinuities = 0
    last_text = ""

    def poll_once() -> None:
        nonlocal discontinuities, last_text
        reply = client.get("/hls/live.m3u8")
        if reply.status_code != 200:
            return
        text = reply.text
        last_text = text
        assert reply.headers["cache-control"] == "no-cache"
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if line.endswith(".ts") and line not in seen:
                seg = client.get("/hls/" + line)
                assert seg.status_code == 200
                assert "immutable" in seg.headers["cache-control"]
                seen[line] = seg.content
                if lines[i - 2] == "#EXT-X-DISCONTINUITY":
                    discontinuities += 1

    def all_done() -> bool:
        poll_once()
        snap = player.snapshot()
        return not snap["queue"] and snap["current"] is None and len(snap["history"]) == 3

    wait_for(all_done, 90, "all three items to finish")
    poll_once()

    history = player.snapshot()["history"]
    assert [h["state"] for h in history] == ["done"] * 3, history
    assert discontinuities == 2
    assert "#EXT-X-DISCONTINUITY-SEQUENCE" in last_text
    assert "#EXT-X-ENDLIST" not in last_text

    folder = tmp_path / "got"
    folder.mkdir()
    by_item: dict[str, list[Path]] = {}
    for url, data in seen.items():
        item, name = url.split("/")
        path = folder / f"{item}_{name}"
        path.write_bytes(data)
        by_item.setdefault(item, []).append(path)
    assert len(by_item) == 3
    assert len(seen) >= 3 * 2

    for item_segments in by_item.values():
        for seg in item_segments:  # includes each item's first segment
            info = ffprobe(seg)
            assert float(info["format"]["duration"]) <= 2.2, seg
            video = next(s for s in info["streams"] if s["codec_type"] == "video")
            assert (video["width"], video["height"]) == (1280, 720)
            assert video.get("sample_aspect_ratio", "1:1") == "1:1"
            assert any(s["codec_type"] == "audio" for s in info["streams"])

    ordered_items = list(by_item)  # first-seen order == play order
    assert mean_volume(by_item[ordered_items[0]][1]) > -45  # source has a sine tone
    assert mean_volume(by_item[ordered_items[1]][1]) > -45
    assert mean_volume(by_item[ordered_items[2]][1]) < -80  # no source audio: silence

    local = folder / "all.m3u8"
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:3", "#EXT-X-MEDIA-SEQUENCE:0"]
    for n, item in enumerate(ordered_items):
        if n:
            lines.append("#EXT-X-DISCONTINUITY")
        for seg in by_item[item]:
            lines += [f"#EXTINF:{float(ffprobe(seg)['format']['duration']):.3f},", seg.name]
    local.write_text("\n".join([*lines, "#EXT-X-ENDLIST", ""]))
    decode = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(local), "-f", "null", "-"],
        capture_output=True, text=True,
    )  # fmt: skip
    assert decode.returncode == 0, decode.stderr
    # ffmpeg's null muxer grumbles about a few ms of audio dts overlap where the HLS
    # demuxer joins items at a discontinuity; any other message is a real problem.
    problems = [
        line
        for line in decode.stderr.splitlines()
        if "non monotonically increasing dts" not in line
    ]
    assert problems == []

    # Finished items are cleaned up from the work directory.
    wait_for(lambda: not list(settings.work_dir.glob("*-*/src.*")), 5, "sources removed")


def test_skip_kills_the_encoder(settings, clips, player):
    shutil.copy(clips["long"], settings.content_dir / "long.mp4")
    first = player.enqueue("file", {"path": "long.mp4"})
    player.enqueue("file", {"path": "long.mp4"})
    wait_for(lambda: player.playlist.render(), 30, "first segment")
    proc = player._encoder.proc
    assert proc.poll() is None
    assert player.skip(first.qid)
    wait_for(lambda: proc.poll() is not None, 10, "ffmpeg to die")
    wait_for(
        lambda: player.snapshot()["current"] and player.snapshot()["current"]["qid"] == 2,
        15,
        "the next item to start",
    )
    assert player.snapshot()["history"][0]["state"] == "skipped"
    assert player.skip(2)
    wait_for(lambda: player.snapshot()["current"] is None, 10, "playback to stop")


def test_web_url_downloads_and_plays(settings, clips, player, tmp_path):
    folder = tmp_path / "www"
    folder.mkdir()
    shutil.copy(clips["short"], folder / "clip.mp4")
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(folder))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        item = player.enqueue("web", {"url": f"http://127.0.0.1:{server.server_port}/clip.mp4"})
        assert item.name
        wait_for(lambda: player.snapshot()["history"], 60, "the item to finish")
    finally:
        server.shutdown()
    done = player.snapshot()["history"][0]
    assert done["state"] == "done", done
    assert not list((settings.work_dir).glob("*/src.*"))  # download deleted


def test_failed_item_records_error_and_playback_moves_on(settings, clips, player):
    (settings.content_dir / "bad.mp4").write_bytes(b"x" * 2000)
    with pytest.raises(ValueError, match="readable|no video"):
        player.enqueue("file", {"path": "bad.mp4"})
    shutil.copy(clips["long"], settings.content_dir / "long.mp4")
    shutil.copy(clips["short"], settings.content_dir / "gone.mp4")
    shutil.copy(clips["short"], settings.content_dir / "ok.mp4")
    first = player.enqueue("file", {"path": "long.mp4"})
    gone = player.enqueue("file", {"path": "gone.mp4"})
    ok = player.enqueue("file", {"path": "ok.mp4"})
    (settings.content_dir / "gone.mp4").unlink()  # passes the probe, fails to encode
    wait_for(lambda: player.snapshot()["current"], 30, "the first item to start")
    player.skip(first.qid)
    wait_for(lambda: len(player.snapshot()["history"]) == 3, 60, "all items to end")
    states = {h["qid"]: h for h in player.snapshot()["history"]}
    assert states[gone.qid]["state"] == "failed" and states[gone.qid]["error"]
    assert states[ok.qid]["state"] == "done"


# ---- per-item options, straight through the encoder


def job_for(settings, clips, tmp_path, key="short", **kwargs) -> Job:
    info = ffprobe(clips[key])
    return Job(
        src=clips[key],
        workdir=tmp_path / "enc",
        has_audio=any(s["codec_type"] == "audio" for s in info["streams"]),
        burst=True,
        **kwargs,
    )


def test_start_time_skips_ahead(settings, clips, tmp_path):
    job = job_for(settings, clips, tmp_path, options=Options(start=1))
    workdir = run_encoder(settings, job)
    total = sum(float(ffprobe(s)["format"]["duration"]) for s in segments_of(workdir))
    assert 1.5 <= total <= 2.6  # 3 s clip, 1 s skipped


def frame_of(segment: Path) -> bytes:
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(segment), "-frames:v", "1",
         "-f", "image2pipe", "-c:v", "bmp", "-"],
        capture_output=True, check=True,
    ).stdout  # fmt: skip


@pytest.mark.parametrize("start", [0, 1])
def test_sidecar_subtitles_are_burned_in(settings, clips, tmp_path, start):
    plain = run_encoder(settings, job_for(settings, clips, tmp_path, options=Options(start=start)))
    plain_frame = frame_of(segments_of(plain)[0])
    shutil.rmtree(plain)
    srt = tmp_path / "short.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:03,000\nHELLO WORLD\n", encoding="utf-8")
    burned = run_encoder(
        settings, job_for(settings, clips, tmp_path, options=Options(start=start), subtitles=srt)
    )
    assert frame_of(segments_of(burned)[0]) != plain_frame
    assert segments_of(burned)  # the chain with setpts did not break the output


@pytest.fixture
def font_settings(settings):
    font = find_font()
    if font is None:
        for candidate in (
            "C:/Windows/Fonts/arial.ttf",
            "/System/Library/Fonts/Supplemental/Arial.ttf",
        ):
            if Path(candidate).is_file():
                font = Path(candidate)
    if font is None:
        pytest.skip("no font available")
    return replace(settings, font=font)


def test_corner_overlay_draws_text(font_settings, clips, tmp_path):
    plain = run_encoder(font_settings, job_for(font_settings, clips, tmp_path))
    plain_frame = frame_of(segments_of(plain)[0])
    shutil.rmtree(plain)
    options = Options(overlay=("Line: one", "50% off [now]; it's here, 'quoted'\\"))
    shown = run_encoder(font_settings, job_for(font_settings, clips, tmp_path, options=options))
    assert frame_of(segments_of(shown)[0]) != plain_frame


def test_volume_boost_filter_runs(settings, clips, tmp_path):
    job = job_for(settings, clips, tmp_path, options=Options(boost=(6, -20)))
    workdir = run_encoder(settings, job)
    assert mean_volume(segments_of(workdir)[0]) > -60


def test_settings_change_between_two_items_changes_the_size(settings, clips):
    from theater.__main__ import build_player

    for n in (1, 2):
        shutil.copy(clips["short"], settings.content_dir / f"clip{n}.mp4")
    player = build_player(settings)
    player.start()
    try:
        client = TestClient(create_app(player, settings))
        player.enqueue("file", {"path": "clip1.mp4"})
        wait_for(lambda: player.snapshot()["current"], 30, "the first item to start")
        player.store.update({"width": 854, "height": 480, "crf": 28})
        player.enqueue("file", {"path": "clip2.mp4"})

        seen: dict[str, bytes] = {}
        discontinuities = 0

        def done() -> bool:
            nonlocal discontinuities
            reply = client.get("/hls/live.m3u8")
            if reply.status_code == 200:
                lines = reply.text.splitlines()
                for i, line in enumerate(lines):
                    if line.endswith(".ts") and line not in seen:
                        seen[line] = client.get("/hls/" + line).content
                        discontinuities += lines[i - 2] == "#EXT-X-DISCONTINUITY"
            return len(player.snapshot()["history"]) == 2

        wait_for(done, 90, "both items to finish")
        history = player.snapshot()["history"]
        assert [h["state"] for h in history] == ["done", "done"], history
        assert [h["encoded_with"]["box"] for h in reversed(history)] == ["1280x720", "854x480"]
        assert discontinuities == 1
        sizes, folder = [], settings.work_dir / "got"
        folder.mkdir()
        for url, data in seen.items():
            path = folder / url.replace("/", "_")
            path.write_bytes(data)
            video = next(s for s in ffprobe(path)["streams"] if s["codec_type"] == "video")
            sizes.append((video["width"], video["height"]))
        assert sizes[0] == (1280, 720) and sizes[-1] == (854, 480)
        assert set(sizes) == {(1280, 720), (854, 480)}
        assert sizes == sorted(sizes, reverse=True)  # all of item one, then all of item two
    finally:
        player.stop()


def test_the_bitrate_cap_really_limits_the_bitrate(settings, tmp_path):
    from theater.video_settings import SettingsStore

    src = tmp_path / "noise.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "nullsrc=s=640x360:r=25:d=10",
         "-vf", "geq=random(1)*255:128:128", "-c:v", "libx264", "-preset", "ultrafast",
         "-crf", "10", "-pix_fmt", "yuv420p", str(src)],
        check=True,
    )  # fmt: skip

    def kbps(folder: Path) -> float:
        total = sum(p.stat().st_size for p in folder.glob("s*.ts"))
        return total * 8 / 1000 / 10

    # capped: the real code path, through the store's cleaning of "0.4m" into "400k"
    base = replace(settings, width=640, height=360, preset="veryfast", crf=21)
    capped_settings = SettingsStore(replace(base, maxrate="0.4m", bufsize="0.8m"), None).overlay(
        base
    )
    job = Job(src=src, workdir=tmp_path / "capped", has_audio=False, burst=True)
    from theater.encoder import build_command, prepare

    job.workdir.mkdir(parents=True)
    argv = build_command(capped_settings, job, prepare(capped_settings, job))
    assert argv[argv.index("-maxrate") + 1] == "400k"
    run_encoder(capped_settings, job)
    capped = kbps(job.workdir)

    # uncapped reference: raw ffmpeg outside build_command (which always passes a cap)
    raw = tmp_path / "raw"
    raw.mkdir()
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(src), "-c:v", "libx264", "-preset", "veryfast",
         "-crf", "21", "-pix_fmt", "yuv420p", "-f", "segment", "-segment_time", "2",
         str(raw / "s%05d.ts")],
        check=True,
    )  # fmt: skip
    uncapped = kbps(raw)

    assert capped <= 2 * 400, capped
    assert uncapped >= 10 * 400, uncapped
