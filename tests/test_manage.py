import base64
import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from theater import manage, sources
from theater.config import Settings
from theater.player import Player
from theater.sources import MediaInfo
from theater.web import create_app

PASSWORD = "s3cret"


@pytest.fixture
def player(settings, monkeypatch):
    monkeypatch.setattr(sources, "probe_media", lambda s, p: MediaInfo(True, True))
    monkeypatch.setattr(manage, "LOGIN_DELAY", 0)
    return Player(settings)  # not started: items just sit in the queue


def make_client(player, settings, password=PASSWORD):
    from dataclasses import replace

    app = create_app(player, replace(settings, admin_password=password))
    return TestClient(app, base_url="http://theater.test")


@pytest.fixture
def client(player, settings):
    return make_client(player, settings)


def basic(password=PASSWORD, user="admin"):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def post(client, url, body=None, headers=None, **kw):
    return client.post(url, json={} if body is None else body, headers=headers, **kw)


API = "/manage/api/"
ROUTES = [
    ("GET", "/manage"),
    ("GET", "/manage/app.js"),
    ("GET", "/manage/app.css"),
    ("GET", API + "queue"),
    ("GET", API + "files"),
    ("GET", API + "search?q=x"),
    ("POST", API + "skip"),
    ("POST", API + "enqueue"),
    ("GET", API + "settings"),
    ("POST", API + "settings"),
    ("POST", API + "settings/reset"),
    ("GET", API + "chat"),
    ("POST", API + "chat/clear"),
    ("POST", API + "chat/mute"),
]


# ------------------------------------------------------------------- auth


@pytest.mark.parametrize("password", ["", None])
def test_everything_is_refused_when_the_password_is_unset(player, settings, password):
    client = make_client(player, settings, password or "")
    for method, url in ROUTES + [("POST", API + "login")]:
        headers = {**basic(""), "Content-Type": "application/json"}
        reply = client.request(method, url, headers=headers, content=b"{}")
        assert reply.status_code == 503, (method, url)
    assert client.post(API + "login", json={"password": ""}).status_code == 503
    assert client.get("/").status_code == 200  # the viewer stays open
    assert client.get("/api/status").status_code == 200


def test_routes_need_the_password(player, settings):
    for method, url in ROUTES:
        client = make_client(player, settings)  # fresh ban list: wrong guesses add up
        reply = client.request(method, url, json={} if method == "POST" else None)
        assert reply.status_code == 401, (method, url)
        reply = client.request(
            method, url, headers=basic("wrong"), json={} if method == "POST" else None
        )
        assert reply.status_code == 401, (method, url)


def test_unauthenticated_page_is_a_login_form_without_the_panel(client):
    reply = client.get("/manage")
    assert reply.status_code == 401 and "password" in reply.text
    assert "/manage/app.js" not in reply.text


def test_management_assets_are_not_public_under_static(client):
    assert client.get("/static/manage/app.js").status_code == 404
    assert client.get("/static/manage/index.html").status_code == 404
    assert client.get("/static/viewer.js").status_code == 200


def test_basic_auth_ignores_the_user_name_and_serves_the_page(client):
    reply = client.get("/manage", headers=basic(user="anyone"))
    assert reply.status_code == 200 and "Theater Control" in reply.text
    assert reply.headers["cache-control"] == "no-store"
    assert client.get("/manage/app.js", headers=basic()).status_code == 200
    assert client.get("/manage/app.css", headers=basic()).status_code == 200


@pytest.mark.parametrize("header", ["Basic", "Basic !!!", "Bearer " + PASSWORD, "Basic Zm9v"])
def test_malformed_authorization_is_rejected(client, header):
    assert client.get(API + "queue", headers={"Authorization": header}).status_code == 401


def test_login_cookie_flow(client):
    assert post(client, API + "login", {"password": "nope"}).status_code == 401
    assert post(client, API + "login", {"password": 5}).status_code == 401
    reply = post(client, API + "login", {"password": PASSWORD})
    assert reply.status_code == 200
    cookie = reply.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/manage" in cookie
    assert client.get(API + "queue").status_code == 200  # the client keeps the cookie
    assert "Theater Control" in client.get("/manage").text
    assert post(client, API + "logout").status_code == 200
    assert client.get(API + "queue").status_code == 401


def test_secure_cookie_behind_https_proxy(client):
    reply = post(
        client,
        API + "login",
        {"password": PASSWORD},
        headers={"X-Forwarded-Proto": "https", "Origin": "https://theater.test"},
    )
    assert reply.status_code == 200 and "Secure" in reply.headers["set-cookie"]


def test_session_tokens():
    key = b"k" * 32
    token = manage.make_session(key, "pw", now=1000)
    assert manage.session_ok(key, "pw", token, now=1000)
    assert not manage.session_ok(key, "other", token, now=1000)  # password changed
    assert not manage.session_ok(b"x" * 32, "pw", token, now=1000)  # secret rotated
    late = 1000 + manage.SESSION_SECONDS + 1
    assert manage.session_status(key, "pw", token, now=late) == "expired"
    assert manage.session_status(key, "pw", "x." + token.split(".")[1], now=1000) == "bad"
    assert manage.session_status(key, "pw", "garbage", now=1000) == "bad"
    assert manage.session_status(key, "", token, now=1000) == "bad"


def test_session_secret_is_random_persisted_and_rotates(tmp_path):
    path = tmp_path / "w" / "session.key"
    first = manage.Sessions(path)
    assert len(first.secret) == 32 and manage.Sessions(path).secret == first.secret
    old = first.secret
    assert first.rotate() != old and manage.Sessions(path).secret == first.secret


def test_logout_ends_every_session_including_a_copied_cookie(client):
    reply = post(client, API + "login", {"password": PASSWORD})
    copied = reply.cookies["theater_session"]
    assert (
        client.get(API + "queue", headers={"Cookie": f"theater_session={copied}"}).status_code
        == 200
    )
    assert post(client, API + "logout").status_code == 200
    stale = client.get(API + "queue", headers={"Cookie": f"theater_session={copied}"})
    assert stale.status_code == 401


def test_logout_needs_authentication(player, settings):
    fresh = make_client(player, settings)
    assert post(fresh, API + "logout").status_code == 401


def test_repeated_wrong_passwords_get_the_client_banned(client):
    for _ in range(5):
        assert client.get(API + "queue", headers=basic("wrong")).status_code == 401
    banned = client.get(API + "queue", headers=basic(PASSWORD))  # even the right one now
    assert banned.status_code == 429 and int(banned.headers["retry-after"]) > 0
    assert post(client, API + "login", {"password": PASSWORD}).status_code == 429
    assert client.get("/manage").status_code == 429
    assert client.get("/api/status").status_code == 200  # viewers are unaffected


def test_wrong_logins_and_bad_cookies_count_too(client):
    for _ in range(3):
        post(client, API + "login", {"password": "nope"})
    for _ in range(2):
        client.get(API + "queue", headers={"Cookie": "theater_session=1.deadbeef"})
    assert client.get(API + "queue", headers=basic(PASSWORD)).status_code == 429


def test_missing_credentials_do_not_count(client):
    for _ in range(20):
        assert client.get(API + "queue").status_code == 401
    assert client.get(API + "queue", headers=basic()).status_code == 200


def test_a_right_password_forgives_earlier_failures(client):
    for _ in range(4):
        post(client, API + "login", {"password": "nope"})
    assert post(client, API + "login", {"password": PASSWORD}).status_code == 200
    for _ in range(4):
        post(client, API + "login", {"password": "nope"})
    assert post(client, API + "login", {"password": PASSWORD}).status_code == 200


def test_bans_are_per_address_and_proxy_aware(player, settings):
    from dataclasses import replace

    app = create_app(player, replace(settings, admin_password=PASSWORD, trust_proxy=True))
    c = TestClient(app, base_url="http://theater.test")
    for _ in range(5):
        c.get(API + "queue", headers={**basic("wrong"), "X-Forwarded-For": "1.1.1.1"})
    assert (
        c.get(API + "queue", headers={**basic(), "X-Forwarded-For": "1.1.1.1"}).status_code == 429
    )
    assert (
        c.get(API + "queue", headers={**basic(), "X-Forwarded-For": "2.2.2.2"}).status_code == 200
    )
    # a spoofed leading entry does not help: only the last one counts
    spoof = {**basic(), "X-Forwarded-For": "2.2.2.2, 1.1.1.1"}
    assert c.get(API + "queue", headers=spoof).status_code == 429


def test_forwarded_header_is_ignored_unless_trusted(client):
    for i in range(5):
        client.get(API + "queue", headers={**basic("wrong"), "X-Forwarded-For": f"9.9.9.{i}"})
    assert client.get(API + "queue", headers=basic()).status_code == 429


def test_oversized_bodies_are_refused(client):
    big = "x" * (manage.MAX_BODY + 1)
    reply = client.post(
        API + "login",
        content=json.dumps({"password": big}),
        headers={"Content-Type": "application/json"},
    )
    assert reply.status_code == 413

    # no Content-Length (chunked): the streaming cap still applies
    def chunks():
        yield b'{"password": "'
        for _ in range(10):
            yield b"y" * 4096

    reply = client.post(
        API + "login", content=chunks(), headers={"Content-Type": "application/json"}
    )
    assert reply.status_code == 413


def test_secure_cookies_can_be_forced(player, settings):
    from dataclasses import replace

    app = create_app(player, replace(settings, admin_password=PASSWORD, secure_cookies=True))
    c = TestClient(app, base_url="http://theater.test")
    reply = c.post(API + "login", json={"password": PASSWORD})
    assert "Secure" in reply.headers["set-cookie"]


def test_management_assets_are_not_served_by_static_in_any_case(client):
    for path in ("manage/app.js", "MANAGE/app.js", "Manage/index.html", "/manage/app.js"):
        assert client.get("/static/" + path).status_code == 404


def test_password_comparison():
    assert manage.password_ok("a", "a") and not manage.password_ok("a", "b")
    assert not manage.password_ok("", "") and not manage.password_ok("a", "")
    assert manage.password_ok("pässword", "pässword")


# ------------------------------------------------------------- cross-site


def test_cross_site_writes_are_refused(client):
    auth = basic()
    for origin in (
        "https://evil.example",
        "null",
        "http://theater.test:9999",
        "http://theater.test@evil.example",
        "ftp://theater.test",
    ):
        reply = post(client, API + "skip", {"qid": 1}, headers={**auth, "Origin": origin})
        assert reply.status_code == 403, origin
    reply = post(client, API + "login", {"password": PASSWORD}, headers={"Origin": "http://x.test"})
    assert reply.status_code == 403
    assert "set-cookie" not in reply.headers
    headers = {**auth, "Sec-Fetch-Site": "cross-site"}
    assert post(client, API + "skip", {"qid": 1}, headers=headers).status_code == 403


def test_same_site_origin_comparison_uses_host_and_port_only(client):
    ok = {**basic()}
    for origin, host in (
        ("http://theater.test", "theater.test"),
        ("https://theater.test", "theater.test"),  # proxy: https outside, plain inside
        ("https://theater.test:443", "theater.test"),
        ("http://THEATER.test:80", "theater.test:80"),
        ("http://theater.test:8080", "theater.test:8080"),
        ("https://theater.test:8443", "theater.test:8443"),
        ("http://[::1]:8080", "[::1]:8080"),
    ):
        reply = post(
            client, API + "skip", {"qid": 1}, headers={**ok, "Origin": origin, "Host": host}
        )
        assert reply.status_code == 404, (origin, host)  # got through to the handler
    for origin, host in (
        ("http://theater.test:8080", "theater.test"),
        ("http://theater.test", "theater.test:8080"),
        ("http://other.test", "theater.test"),
    ):
        reply = post(
            client, API + "skip", {"qid": 1}, headers={**ok, "Origin": origin, "Host": host}
        )
        assert reply.status_code == 403, (origin, host)


def test_writes_must_be_json(client):
    headers = basic()
    for content_type in ("text/plain", "application/x-www-form-urlencoded", None):
        sent = {**headers, **({"Content-Type": content_type} if content_type else {})}
        reply = client.post(API + "skip", content=b'{"qid": 1}', headers=sent)
        assert reply.status_code == 415, content_type
    reply = client.post(
        API + "skip",
        content=b'{"qid": 1}',
        headers={**headers, "Content-Type": "application/json; charset=utf-8"},
    )
    assert reply.status_code == 404


def test_the_json_check_runs_before_authentication_is_trusted(client):
    reply = client.post(API + "skip", content=b"{}", headers={"Content-Type": "text/plain"})
    assert reply.status_code == 415


# -------------------------------------------------------------------- API


def test_bad_json_bodies(client):
    headers = {**basic(), "Content-Type": "application/json"}
    assert client.post(API + "skip", content=b"nope", headers=headers).status_code == 400
    assert client.post(API + "skip", content=b"[1]", headers=headers).status_code == 400


def test_enqueue_file_queue_and_skip(client, settings):
    (settings.content_dir / "a.mp4").write_bytes(b"x")
    auth = basic()
    options = {
        "start": "1:30",
        "overlay": {"text1": "Hello", "text2": "World"},
        "boost": {"gain": 6, "volume": -20},
    }
    reply = post(
        client, API + "enqueue", {"type": "file", "path": "a.mp4", "options": options}, auth
    )
    assert reply.status_code == 200 and reply.json() == {"qid": 1, "name": "a"}
    state = client.get(API + "queue", headers=auth).json()
    item = state["queue"][0]
    assert item["qid"] == 1 and item["type"] == "file" and len(item["filters"]) == 3
    assert post(client, API + "skip", {"qid": 1}, auth).json() == {"ok": True}
    state = client.get(API + "queue", headers=auth).json()
    assert state["queue"] == [] and state["history"][0]["state"] == "skipped"
    assert post(client, API + "skip", {"qid": 1}, auth).status_code == 404
    assert post(client, API + "skip", {"qid": "1"}, auth).status_code == 404
    assert post(client, API + "skip", {"qid": True}, auth).status_code == 404


def test_history_shows_errors(client, player, settings):
    from theater.encoder import Options
    from theater.player import FAILED, Item

    item = Item(
        1, "web", "https://x.test/v", "Broken", Options(), "d-1", state=FAILED, error="boom"
    )
    player._history.appendleft(item)
    history = client.get(API + "queue", headers=basic()).json()["history"]
    assert history[0]["error"] == "boom" and history[0]["state"] == "failed"
    assert "https://x.test" not in json.dumps(client.get("/api/status").json())


def test_enqueue_errors_are_400_with_a_message(client, settings):
    auth = basic()
    (settings.content_dir / "a.mp4").write_bytes(b"x")
    for body in (
        {"type": "file", "path": "../outside.mp4"},
        {"type": "file", "path": "missing.mp4"},
        {"type": "file"},
        {"type": "web", "url": "file:///etc/passwd"},
        {"type": "nope"},
        {"type": "file", "path": "a.mp4", "options": {"start": "1:99"}},
        {"type": "file", "path": "a.mp4", "options": {"boost": {"gain": 99, "volume": 0}}},
        {"type": "file", "path": "a.mp4", "options": {"overlay": {"text1": "x"}}},
        {"type": "file", "path": "a.mp4", "options": "x"},
    ):
        reply = post(client, API + "enqueue", body, auth)
        assert reply.status_code == 400 and reply.json()["error"], body


def test_enqueue_web_uses_the_probed_title(client, monkeypatch):
    monkeypatch.setattr(sources, "probe_url", lambda s, url: "A title")
    reply = post(client, API + "enqueue", {"type": "web", "url": "https://x.test/v"}, basic())
    assert reply.json() == {"qid": 1, "name": "A title"}


def test_files_listing_and_path_escape(client, settings):
    (settings.content_dir / "sub").mkdir()
    (settings.content_dir / "sub" / "b.mkv").write_bytes(b"x")
    (settings.content_dir / "notes.txt").write_text("x")
    (settings.content_dir.parent / "secret.mp4").write_bytes(b"x")
    auth = basic()
    root = client.get(API + "files", headers=auth).json()
    assert root["parent"] is None and root["entries"] == [{"path": "sub", "dir": True}]
    sub = client.get(API + "files?path=sub", headers=auth).json()
    assert sub["parent"] == "." and sub["entries"] == [{"path": "sub/b.mkv", "dir": False}]
    for path in ("..", "../", "sub/../..", "/", "C:/", "sub%2F..%2F..", "missing"):
        reply = client.get(API + "files?path=" + path, headers=auth)
        assert reply.status_code == 400, path
        assert "secret" not in reply.text
    reply = post(client, API + "enqueue", {"type": "file", "path": "../secret.mp4"}, auth)
    assert reply.status_code == 400


def test_search(client, monkeypatch):
    def fake(settings, query):
        if not isinstance(query, str):
            raise sources.SourceError("Type something to search for")
        return [{"title": query, "url": "https://y.test"}]

    monkeypatch.setattr(sources, "search_videos", fake)
    reply = client.get(API + "search?q=cats", headers=basic())
    assert reply.json() == {"results": [{"title": "cats", "url": "https://y.test"}]}
    assert client.get(API + "search", headers=basic()).status_code == 400


def test_status_lists_upcoming_titles_only(client, settings):
    (settings.content_dir / "a.mp4").write_bytes(b"x")
    (settings.content_dir / "b.mp4").write_bytes(b"x")
    for name in ("a.mp4", "b.mp4"):
        post(client, API + "enqueue", {"type": "file", "path": name}, basic())
    status = client.get("/api/status").json()
    assert status == {"now": None, "next": "a", "upcoming": ["a", "b"]}


def test_settings_default_has_no_password(settings):
    assert isinstance(settings, Settings) and settings.admin_password == ""


def test_session_key_lives_in_data_dir_not_work_dir(client, settings):
    reply = client.post(API + "login", json={"password": PASSWORD})
    assert reply.status_code == 200
    assert (settings.data_dir / "session.key").is_file()
    assert not (settings.work_dir / "session.key").exists()


def test_tests_never_write_into_the_working_directory(player, settings, tmp_path, monkeypatch):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    client = make_client(player, settings)
    client.post(API + "login", json={"password": PASSWORD})
    assert not Path("data").exists()


# ------------------------------------------------------------------ settings API

JSON = {"Content-Type": "application/json"}


def save(client, changes, **kw):
    return client.post(API + "settings", json={"changes": changes}, headers=basic(), **kw)


def test_settings_get_shape_and_no_secrets(client, settings):
    reply = client.get(API + "settings", headers=basic())
    assert reply.status_code == 200
    data = reply.json()
    assert set(data["values"]) == set(data["defaults"]) == set(data["fields"])
    assert len(data["values"]) == 7
    assert data["writable"] is True and data["overridden"] == []
    assert PASSWORD not in reply.text and str(settings.work_dir) not in reply.text
    assert str(settings.content_dir) not in reply.text and str(settings.data_dir) not in reply.text


def test_settings_save_partial_update_and_defaults(client, player):
    data = save(client, {"width": 854, "height": 480}).json()
    assert data["values"]["width"] == 854 and data["overridden"] == ["width", "height"]
    assert player.store.overrides == {"width": 854, "height": 480}
    data = save(client, {"width": None}).json()
    assert data["overridden"] == ["height"] and data["values"]["width"] == 1280


def test_settings_save_is_all_or_nothing(client, player):
    reply = save(client, {"width": 854, "crf": 99})
    assert reply.status_code == 400 and "error" in reply.json()
    assert player.store.overrides == {}


def test_settings_conflict_is_a_400(client):
    reply = save(client, {"maxrate": "9000k"})
    assert reply.status_code == 400 and "Buffer Size" in reply.json()["error"]


@pytest.mark.parametrize("changes", [{}, [], "x", None, 5])
def test_settings_changes_must_be_a_non_empty_object(client, changes):
    reply = client.post(API + "settings", json={"changes": changes}, headers=basic())
    assert reply.status_code == 400 and "error" in reply.json()
    assert client.post(API + "settings", json={}, headers=basic()).status_code == 400


def test_settings_null_for_unstored_known_key_is_skipped(client, settings):
    reply = save(client, {"width": None})
    assert reply.status_code == 200
    assert not (settings.data_dir / "settings.json").exists()
    assert save(client, {"nosuchkey": None}).status_code == 400


def test_settings_reset_with_the_ui_body_and_content_type(client, player):
    save(client, {"width": 854})
    assert client.post(API + "settings/reset", content=b"{}", headers=basic()).status_code == 415
    reply = client.post(API + "settings/reset", json={}, headers=basic())
    assert reply.status_code == 200 and reply.json()["overridden"] == []
    assert player.store.overrides == {}


def test_settings_writes_need_json_and_same_site(client):
    body = {"changes": {"width": 854}}
    assert client.post(API + "settings", content=b"x=1", headers=basic()).status_code == 415
    evil = {**basic(), "Origin": "http://evil.example"}
    assert client.post(API + "settings", json=body, headers=evil).status_code == 403


def test_settings_oversize_body_refused(client):
    big = {"changes": {"width": 854}, "pad": "x" * 20000}
    assert client.post(API + "settings", json=big, headers=basic()).status_code == 413


def test_settings_wrong_password_is_banned_like_everything_else(player, settings):
    client = make_client(player, settings)
    codes = [
        client.get(API + "settings", headers=basic("wrong-password")).status_code for _ in range(8)
    ]
    assert codes[0] == 401 and codes[-1] == 429


def test_settings_save_failure_is_a_json_500_without_paths(player, settings, tmp_path):
    from dataclasses import replace

    from theater.video_settings import SettingsStore

    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    player.store = SettingsStore(settings, blocker / "settings.json")
    client = make_client(player, settings)
    got = client.get(API + "settings", headers=basic()).json()
    assert got["writable"] is False and str(blocker) not in json.dumps(got)
    reply = save(client, {"width": 854})
    assert reply.status_code == 500 and reply.json()["error"].startswith("Cannot save settings")
    assert str(blocker) not in reply.text
    assert replace(settings).data_dir  # settings untouched


def test_settings_read_only_store_reports_it(player, settings, tmp_path):
    from theater.video_settings import SettingsStore

    path = tmp_path / "ro" / "settings.json"
    path.parent.mkdir()
    path.write_text('{"version": 2, "values": {}}')
    player.store = SettingsStore(settings, path)
    client = make_client(player, settings)
    got = client.get(API + "settings", headers=basic()).json()
    assert got["writable"] is False and str(tmp_path) not in json.dumps(got)
    reply = save(client, {"width": 854})
    assert reply.status_code == 500 and reply.json()["error"] == "settings file could not be read"


def test_settings_a_value_error_is_never_a_bare_500(client):
    for bad in ({"width": "854"}, {"width": [1]}, {"preset": {"a": 1}}, {1: 2}):
        reply = client.post(API + "settings", json={"changes": bad}, headers=basic())
        assert reply.status_code == 400, bad
        assert reply.json()["error"]


def test_settings_unexpected_oserror_is_a_json_500(client, player, monkeypatch):
    def boom(changes):
        raise OSError(5, "I/O error", "/secret/path")

    monkeypatch.setattr(player.store, "update", boom)
    reply = save(client, {"width": 854})
    assert reply.status_code == 500 and reply.json() == {"error": "Cannot save settings"}


# ------------------------------------------------------------------- chat moderation


def chat_post(client, text="hi", cid="client-0001", name="Ann", **kw):
    return client.post("/api/chat", json={"name": name, "text": text, "cid": cid}, **kw)


def test_chat_listing_shows_addresses_and_sharing(client):
    client.post(API + "login", json={"password": PASSWORD})
    assert chat_post(client, "one", cid="client-0001").status_code == 200
    assert chat_post(client, "two", cid="client-0002").status_code == 200
    listing = client.get(API + "chat").json()
    assert [m["text"] for m in listing["messages"]] == ["one", "two"]
    assert listing["messages"][0]["addr"] == "testclient"
    assert listing["messages"][0]["people"] == 2 and listing["messages"][0]["muted_minutes"] == 0


def test_chat_mute_blocks_only_that_address_and_clear_empties(client):
    client.post(API + "login", json={"password": PASSWORD})
    ok = chat_post(client, "hi", headers={"x-forwarded-for": "9.9.9.9"})
    assert ok.status_code == 200
    mid = client.get(API + "chat").json()["messages"][0]["id"]
    assert post(client, API + "chat/mute", {"id": "nope-1"}).status_code == 404
    muted = post(client, API + "chat/mute", {"id": mid})
    assert muted.status_code == 200 and muted.json()["minutes"] == 10
    reply = chat_post(client, "again")
    assert reply.status_code == 403 and "muted" in reply.json()["error"]
    assert client.get(API + "chat").json()["messages"][0]["muted_minutes"] == 10
    assert post(client, API + "chat/clear").status_code == 200
    assert client.get(API + "chat").json()["messages"] == []


def test_chat_admin_writes_must_be_json_and_same_site(client):
    client.post(API + "login", json={"password": PASSWORD})
    assert client.post(API + "chat/clear", content=b"{}").status_code == 415
    cross = post(client, API + "chat/clear", headers={"origin": "http://evil.example"})
    assert cross.status_code == 403


# ------------------------------------------------------------ search limits


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def searches(monkeypatch):
    """A fake yt-dlp search that counts calls, plus a fake clock for the limits."""
    clock = FakeClock()
    monkeypatch.setattr(manage, "clock", clock)
    state = type("S", (), {})()
    state.calls = []
    state.fail = False
    state.clock = clock

    def fake(settings, query):
        state.calls.append(query)
        if state.fail:
            raise sources.SourceError("Search failed: boom")
        return [{"title": query, "url": "https://y.test"}]

    monkeypatch.setattr(sources, "search_videos", fake)
    return state


def search(client, q):
    return client.get(API + "search", params={"q": q}, headers=basic())


def test_search_rejects_a_second_search_while_one_runs(client, monkeypatch, searches):
    import threading

    started, release = threading.Event(), threading.Event()

    def slow(settings, query):
        searches.calls.append(query)
        started.set()
        release.wait(5)
        return []

    monkeypatch.setattr(sources, "search_videos", slow)
    first = []
    thread = threading.Thread(target=lambda: first.append(search(client, "one")))
    thread.start()
    assert started.wait(5)
    reply = search(client, "two")
    assert reply.status_code == 429
    assert reply.json() == {"error": "A search is already running, try again in a moment"}
    release.set()
    thread.join(5)
    assert first[0].status_code == 200
    assert searches.calls == ["one"]  # the second never reached yt-dlp
    assert search(client, "two").status_code == 200  # free again afterwards


def test_search_per_minute_limit_with_retry_after(client, searches):
    for i in range(manage.SEARCHES_PER_MINUTE):
        assert search(client, f"q{i}").status_code == 200
        searches.clock.now += 1
    reply = search(client, "one more")
    assert reply.status_code == 429
    wait = int(reply.headers["Retry-After"])
    assert 1 <= wait <= 60
    assert str(wait) in reply.json()["error"]
    assert len(searches.calls) == manage.SEARCHES_PER_MINUTE
    searches.clock.now += wait
    assert search(client, "one more").status_code == 200


def test_search_cache_hit_is_free_and_ignores_case_and_spaces(client, searches):
    first = search(client, "Funny  Cats")
    assert search(client, " funny cats ").json() == first.json()
    assert len(searches.calls) == 1
    # a cache hit costs no budget either
    for _ in range(20):
        assert search(client, "FUNNY CATS").status_code == 200
    assert len(searches.calls) == 1


def test_search_cache_expires(client, searches):
    search(client, "cats")
    searches.clock.now += manage.SEARCH_CACHE_SECONDS - 1
    search(client, "cats")
    assert len(searches.calls) == 1
    searches.clock.now += 2
    search(client, "cats")
    assert len(searches.calls) == 2


def test_failed_search_is_cached_for_a_short_time(client, searches):
    searches.fail = True
    for _ in range(3):
        reply = search(client, "cats")
        assert reply.status_code == 400
        assert reply.json() == {"error": "Search failed: boom"}
    assert len(searches.calls) == 1
    searches.fail = False
    searches.clock.now += manage.SEARCH_FAIL_CACHE_SECONDS + 1
    assert search(client, "cats").status_code == 200
    assert len(searches.calls) == 2


def test_search_cache_is_bounded(client, searches, monkeypatch):
    monkeypatch.setattr(manage, "SEARCHES_PER_MINUTE", 1000)
    for i in range(manage.SEARCH_CACHE_MAX + 10):
        search(client, f"q{i}")
    search(client, "q0")  # the oldest was evicted, so it searches again
    assert searches.calls.count("q0") == 2
    search(client, f"q{manage.SEARCH_CACHE_MAX + 9}")
    assert searches.calls.count(f"q{manage.SEARCH_CACHE_MAX + 9}") == 1


def test_invalid_search_does_not_use_the_budget(client, monkeypatch):
    monkeypatch.setattr(manage, "clock", FakeClock())
    monkeypatch.setattr(sources, "search_videos", _real_search)
    for _ in range(manage.SEARCHES_PER_MINUTE + 2):
        assert client.get(API + "search?q=%20", headers=basic()).status_code == 400
    monkeypatch.setattr(sources, "search_videos", lambda s, q: [])
    assert search(client, "real query").status_code == 200  # budget untouched


_real_search = sources.search_videos
