import pytest
from starlette.testclient import TestClient

from theater.player import Player
from theater.web import create_app


@pytest.fixture
def player(settings):
    return Player(settings)


@pytest.fixture
def client(player, settings):
    return TestClient(create_app(player, settings))


def add(player, settings, item="a-1", name="s00000.ts", data=b"TS"):
    (settings.work_dir / item).mkdir(parents=True, exist_ok=True)
    (settings.work_dir / item / name).write_bytes(data)
    player.playlist.add_segment(item, name, 2.0)


def test_viewer_page_and_static(client):
    page = client.get("/")
    assert page.status_code == 200 and "<video" in page.text and "muted" in page.text
    assert "playsinline" in page.text and "autoplay" in page.text
    assert client.get("/static/viewer.js").status_code == 200
    hls = client.get("/static/hls.min.js")
    assert hls.status_code == 200 and len(hls.content) > 100_000


def test_playlist_is_404_until_first_segment(client, player, settings):
    reply = client.get("/hls/live.m3u8")
    assert reply.status_code == 404 and reply.headers["cache-control"] == "no-cache"
    add(player, settings)
    reply = client.get("/hls/live.m3u8")
    assert reply.status_code == 200
    assert reply.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    assert reply.headers["cache-control"] == "no-cache"
    assert reply.text.splitlines()[-1] == "a-1/s00000.ts"


def test_segments_are_immutable_and_only_known_names_are_served(client, player, settings):
    add(player, settings, data=b"hello")
    (settings.work_dir / "a-1" / "s00009.ts").write_bytes(b"unlisted")
    (settings.work_dir / "secret.txt").write_text("nope")
    reply = client.get("/hls/a-1/s00000.ts")
    assert reply.content == b"hello"
    assert reply.headers["content-type"] == "video/mp2t"
    assert "immutable" in reply.headers["cache-control"]
    assert client.get("/hls/a-1/s00009.ts").status_code == 404
    assert client.get("/hls/a-1/list.csv").status_code == 404
    assert client.get("/hls/%2e%2e/secret.txt").status_code == 404
    assert client.get("/hls/a-1/..%2fsecret.txt").status_code == 404
    assert client.get("/hls/../secret.txt").status_code == 404


def test_known_segment_whose_file_is_gone_is_404(client, player, settings):
    add(player, settings)
    (settings.work_dir / "a-1" / "s00000.ts").unlink()
    assert client.get("/hls/a-1/s00000.ts").status_code == 404


def test_status_has_titles_only(client, player, settings):
    assert client.get("/api/status").json() == {"now": None, "next": None, "upcoming": []}
