from pathlib import Path

from theater.config import Settings


def test_defaults(tmp_path):
    s = Settings.from_env({})
    assert s.port == 8080 and s.admin_password == ""
    assert (s.width, s.height, s.fps, s.crf, s.preset) == (1280, 720, 30, 21, "veryfast")
    assert s.js_runtime is None


def test_environment_overrides():
    s = Settings.from_env(
        {
            "THEATER_PORT": "9000",
            "THEATER_WIDTH": "640",
            "THEATER_HEIGHT": "360",
            "THEATER_PRESET": "ultrafast",
            "ADMIN_PASSWORD": "a-long-password",
            "THEATER_TRUST_PROXY": "1",
            "THEATER_SECURE_COOKIES": "1",
            "THEATER_CONTENT_DIR": "/media",
            "THEATER_FONT": "/f.ttf",
            "THEATER_JS_RUNTIME": "node",
            "THEATER_MEDIA_EXTS": "mp4,.MKV",
        }
    )
    assert (s.port, s.width, s.height, s.preset) == (9000, 640, 360, "ultrafast")
    assert s.admin_password == "a-long-password" and s.trust_proxy and s.secure_cookies
    assert s.content_dir == Path("/media") and s.font == Path("/f.ttf")
    assert s.js_runtime == "node" and s.media_exts == (".mp4", ".mkv")


def test_placeholder_passwords_disable_management():
    for value in ("", "change-me", "Change-Me", " admin ", "password", "short-pw"):
        assert Settings.from_env({"ADMIN_PASSWORD": value}).admin_password == ""
    assert Settings.from_env({"ADMIN_PASSWORD": "x7Kq-real-pw"}).admin_password == "x7Kq-real-pw"


def test_short_passwords_disable_management():
    assert Settings.from_env({"ADMIN_PASSWORD": "123456789"}).admin_password == ""
    assert Settings.from_env({"ADMIN_PASSWORD": "1234567890"}).admin_password == "1234567890"


def test_data_dir_defaults_to_relative_data_and_is_not_created(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    s = Settings.from_env({})
    assert s.data_dir == Path("data")
    assert not (tmp_path / "data").exists()
    assert Settings.from_env({"THEATER_DATA_DIR": "/data"}).data_dir == Path("/data")
