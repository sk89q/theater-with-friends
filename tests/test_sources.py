import json
import os

import pytest

from theater import procs, sources
from theater.sources import SourceError


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("0", 0), ("90", 90), ("1:30", 90), ("0:05", 5), ("1:02:03", 3723), (" 12 ", 12), (45, 45),
     ("90:00", 5400)],
)  # fmt: skip
def test_start_time_ok(text, seconds):
    assert sources.parse_start_time(text) == seconds


@pytest.mark.parametrize(
    "text",
    ["", "abc", "abc123", "1:2:3:4", "1:60", "1:61:00", "-5", "1.5", "1:", ":30", "1e3", "١٢", True,
     None, "1234567"],
)  # fmt: skip
def test_start_time_rejects_junk(text):
    with pytest.raises(SourceError):
        sources.parse_start_time(text)


def test_format_seconds():
    assert sources.format_seconds(75) == "1:15"
    assert sources.format_seconds(3723) == "1:02:03"


@pytest.mark.parametrize(
    "url",
    ["file:///etc/passwd", "ftp://x/y", "javascript:alert(1)", "", "http://", "https://a b/c",
     "-o /etc/x", "http://x/\nfoo", 5, "x" * 3000],
)  # fmt: skip
def test_validate_url_rejects(url):
    with pytest.raises(SourceError):
        sources.validate_url(url)


def test_validate_url_ok():
    assert sources.validate_url(" https://youtu.be/abc ") == "https://youtu.be/abc"
    assert sources.validate_url("HTTP://example.com/a.mp4")


def test_resolve_file_inside_content(settings):
    (settings.content_dir / "sub").mkdir()
    f = settings.content_dir / "sub" / "a.mp4"
    f.write_bytes(b"x")
    assert sources.resolve_file(settings.content_dir, "sub/a.mp4") == f.resolve()
    assert sources.resolve_file(settings.content_dir, "sub/../sub/a.mp4") == f.resolve()


@pytest.mark.parametrize(
    "rel", ["../x", "sub/../../x", "/etc/passwd", "C:/Windows/win.ini", "a\0b"]
)
def test_resolve_rejects_escape_and_missing(settings, rel):
    with pytest.raises(SourceError):
        sources.resolve_file(settings.content_dir, rel)


def test_resolve_rejects_symlink_escape(settings, tmp_path):
    outside = tmp_path / "secret.mp4"
    outside.write_bytes(b"x")
    link = settings.content_dir / "link.mp4"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("cannot create symlinks here")
    with pytest.raises(SourceError, match="outside"):
        sources.resolve_file(settings.content_dir, "link.mp4")
    assert sources.list_dir(settings, ".")["entries"] == []


def test_list_dir(settings):
    c = settings.content_dir
    (c / "b").mkdir()
    (c / "a.mp4").write_bytes(b"x")
    (c / "notes.txt").write_bytes(b"x")
    (c / "b" / "c.MKV").write_bytes(b"x")
    assert sources.list_dir(settings, ".") == {
        "entries": [{"path": "b", "dir": True}, {"path": "a.mp4", "dir": False}],
        "parent": None,
    }
    assert sources.list_dir(settings, "b") == {
        "entries": [{"path": "b/c.MKV", "dir": False}],
        "parent": ".",
    }
    with pytest.raises(SourceError):
        sources.list_dir(settings, "a.mp4")
    with pytest.raises(SourceError):
        sources.list_dir(settings, "..")


def test_sidecar_subtitles_prefer_ass(tmp_path):
    video = tmp_path / "v.mkv"
    video.write_bytes(b"x")
    assert sources.find_sidecar_subtitles(video) is None
    (tmp_path / "v.srt").write_text("x")
    assert sources.find_sidecar_subtitles(video).suffix == ".srt"
    (tmp_path / "v.ass").write_text("x")
    assert sources.find_sidecar_subtitles(video).suffix == ".ass"


def fake_run(monkeypatch, stdout=b"", returncode=0, stderr=b"", capture=None):
    def run(cmd, **kwargs):
        if capture is not None:
            capture.append((cmd, kwargs))
        return procs.Result(returncode, stdout, stderr)

    monkeypatch.setattr(procs, "run", run)


def test_probe_url_returns_title_and_passes_url_after_double_dash(settings, monkeypatch):
    calls = []
    fake_run(monkeypatch, json.dumps({"title": "A video"}).encode(), capture=calls)
    assert sources.probe_url(settings, "https://example.com/v") == "A video"
    cmd = calls[0][0]
    assert cmd[-2:] == ["--", "https://example.com/v"]
    assert "--no-playlist" in cmd and "--flat-playlist" in cmd and "-J" in cmd
    assert calls[0][1]["timeout"] == settings.probe_timeout


def test_probe_url_rejects_playlists_and_live(settings, monkeypatch):
    fake_run(monkeypatch, b'{"_type": "playlist", "title": "x"}')
    with pytest.raises(SourceError, match="Playlists"):
        sources.probe_url(settings, "https://example.com/p")
    fake_run(monkeypatch, b'{"title": "x", "is_live": true}')
    with pytest.raises(SourceError, match="Live"):
        sources.probe_url(settings, "https://example.com/l")
    fake_run(monkeypatch, b'{"title": "x", "live_status": "is_upcoming"}')
    with pytest.raises(SourceError, match="Live"):
        sources.probe_url(settings, "https://example.com/l")


def test_probe_url_errors(settings, monkeypatch):
    fake_run(monkeypatch, returncode=1, stderr=b"ERROR: Unsupported URL\n")
    with pytest.raises(SourceError, match="Unsupported URL"):
        sources.probe_url(settings, "https://example.com/x")
    fake_run(monkeypatch, b"not json")
    with pytest.raises(SourceError):
        sources.probe_url(settings, "https://example.com/x")
    with pytest.raises(SourceError):
        sources.probe_url(settings, "file:///etc/passwd")

    def timeout(cmd, **kw):
        raise TimeoutError

    monkeypatch.setattr(procs, "run", timeout)
    with pytest.raises(SourceError, match="Timed out"):
        sources.probe_url(settings, "https://example.com/x")


def test_probe_url_title_fallback(settings, monkeypatch):
    fake_run(monkeypatch, b'{"title": ""}')
    assert sources.probe_url(settings, "https://example.com/x") == "Web video"


def test_js_runtime_is_passed_when_configured(settings, monkeypatch):
    from dataclasses import replace

    calls = []
    fake_run(monkeypatch, b'{"title": "t"}', capture=calls)
    sources.probe_url(replace(settings, js_runtime="node"), "https://example.com/x")
    assert calls[0][0][3:5] == ["--js-runtimes", "node"]


def test_download_command_and_result(settings, tmp_path, monkeypatch):
    dest = tmp_path / "dl"
    dest.mkdir()
    (dest / "src.mkv").write_bytes(b"1234")
    (dest / "src.mkv.part").write_bytes(b"1234567890")
    calls = []
    fake_run(monkeypatch, capture=calls)
    path = sources.download(settings, "https://example.com/v", dest)
    assert path.name == "src.mkv"
    cmd, kwargs = calls[0]
    fmt = cmd[cmd.index("-f") + 1]
    assert fmt == "bv*[height<=?720]+ba/b[height<=?720]/bv*+ba/b"
    assert "--no-playlist" in cmd and cmd[-2:] == ["--", "https://example.com/v"]
    assert kwargs["cwd"] == str(dest)


def test_download_failure(settings, tmp_path, monkeypatch):
    fake_run(monkeypatch, returncode=1, stderr=b"boom")
    with pytest.raises(SourceError, match="boom"):
        sources.download(settings, "https://example.com/v", tmp_path)
    fake_run(monkeypatch)
    with pytest.raises(SourceError, match="no file"):
        sources.download(settings, "https://example.com/v", tmp_path)


def test_probe_media(settings, tmp_path, monkeypatch):
    streams = {"streams": [
        {"codec_type": "video", "disposition": {"attached_pic": 1}},
        {"codec_type": "audio"},
    ]}  # fmt: skip
    fake_run(monkeypatch, json.dumps(streams).encode())
    info = sources.probe_media(settings, tmp_path / "x.mp3")
    assert (info.has_video, info.has_audio) == (False, True)  # cover art is not video
    streams["streams"][0]["disposition"]["attached_pic"] = 0
    fake_run(monkeypatch, json.dumps(streams).encode())
    assert sources.probe_media(settings, tmp_path / "x.mp4").has_video
    fake_run(monkeypatch, returncode=1, stderr=b"Invalid data")
    with pytest.raises(SourceError, match="Invalid data"):
        sources.probe_media(settings, tmp_path / "x.bin")


def test_search_videos(settings, monkeypatch):
    calls = []
    body = {
        "entries": [
            {"id": "abc", "title": "One", "channel": "Ch", "duration": 125, "url": None},
            {"id": "def", "title": "Two", "url": "https://www.youtube.com/watch?v=def"},
            {"title": "no id or url"},
            {"id": "x", "title": "bad", "url": "javascript:alert(1)"},
        ]
    }
    fake_run(monkeypatch, json.dumps(body).encode(), capture=calls)
    found = sources.search_videos(settings, " -rick   roll ")
    cmd = calls[0][0]
    assert cmd[-2:] == ["--", "ytsearch10:-rick roll"]
    assert "--flat-playlist" in cmd and calls[0][1]["timeout"] == settings.probe_timeout
    assert [f["title"] for f in found] == ["One", "Two"]
    assert found[0]["url"] == "https://www.youtube.com/watch?v=abc"
    assert found[0]["duration"] == "2:05" and found[1]["duration"] is None


def test_search_videos_errors(settings, monkeypatch):
    for bad in (None, "", "   ", "x" * 500, "a\x01b"):
        with pytest.raises(SourceError):
            sources.search_videos(settings, bad)
    fake_run(monkeypatch, returncode=1, stderr=b"ERROR: nope")
    with pytest.raises(SourceError, match="nope"):
        sources.search_videos(settings, "x")
    fake_run(monkeypatch, b"[]")
    with pytest.raises(SourceError):
        sources.search_videos(settings, "x")

    def timeout(*a, **k):
        raise TimeoutError

    monkeypatch.setattr(procs, "run", timeout)
    with pytest.raises(SourceError, match="Timed out"):
        sources.search_videos(settings, "x")
