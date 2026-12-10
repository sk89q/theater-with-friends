import json
import os
import threading
from dataclasses import replace

import pytest

from theater import video_settings as vs
from theater.config import Settings
from theater.video_settings import SettingsError, SettingsStore, SettingsUnavailable


@pytest.fixture
def path(tmp_path):
    return tmp_path / "data" / "settings.json"


def store_for(settings, path, **env):
    return SettingsStore(replace(settings, **env), path)


# ---- parse_value


@pytest.mark.parametrize(
    "key,value,expected",
    [
        ("width", 854, 854),
        ("width", 160, 160),
        ("width", 3840, 3840),
        ("height", 90, 90),
        ("crf", 14, 14),
        ("crf", 35, 35),
        ("preset", "medium", "medium"),
        ("max_download_height", 1080, 1080),
        ("maxrate", "6m", "6000k"),
        ("maxrate", "6M", "6000k"),
        ("maxrate", "6000k", "6000k"),
        ("maxrate", " 6M ", "6000k"),
        ("bufsize", "200k", "200k"),
        ("bufsize", "20000k", "20000k"),
    ],
)
def test_parse_value_good(key, value, expected):
    assert vs.parse_value(key, value) == expected


@pytest.mark.parametrize(
    "key,value",
    [
        ("width", 855),
        ("width", 158),
        ("width", 3842),
        ("height", 88),
        ("width", 854.0),
        ("width", "854"),
        ("width", True),
        ("width", None),
        ("width", [854]),
        ("crf", 13),
        ("crf", 36),
        ("crf", 1e3),
        ("preset", "slow"),
        ("preset", ["fast"]),
        ("preset", 3),
        ("max_download_height", 721),
        ("max_download_height", True),
        ("maxrate", "6.5M"),
        ("maxrate", "6"),
        ("maxrate", "0k"),
        ("maxrate", "199k"),
        ("maxrate", "20001k"),
        ("maxrate", "123456k"),
        ("maxrate", 6000),
        ("maxrate", {"a": 1}),
        ("maxrate", float("nan")),
        ("nosuchkey", 1),
    ],
)
def test_parse_value_bad(key, value):
    with pytest.raises(SettingsError):
        vs.parse_value(key, value)


def test_settings_error_is_a_source_error():
    from theater.sources import SourceError

    assert issubclass(SettingsError, SourceError)


# ---- cross field rule


def test_cross_field_failures_needs_an_overridden_key():
    values = {"maxrate": "6000k", "bufsize": "3000k"}
    assert vs.cross_field_failures(values, {"maxrate"}) == [("maxrate", "bufsize")]
    assert vs.cross_field_failures(values, {"bufsize"}) == [("maxrate", "bufsize")]
    assert vs.cross_field_failures(values, set()) == []
    assert vs.cross_field_failures({"maxrate": "3000k", "bufsize": "3000k"}, {"maxrate"}) == []


def test_update_rejects_bufsize_below_maxrate_and_names_both(settings, path):
    store = store_for(settings, path)
    with pytest.raises(SettingsError, match="Buffer Size.*Max Bitrate"):
        store.update({"maxrate": "9000k"})
    assert store.overrides == {} and not path.exists()


def test_removing_the_last_overridden_key_of_a_failing_pair_succeeds(settings, path):
    store = store_for(settings, path)
    store.update({"maxrate": "9000k", "bufsize": "9000k"})
    store.update({"bufsize": None, "maxrate": None})  # both back to the (valid) defaults
    assert store.overrides == {}


# ---- environment defaults


@pytest.mark.parametrize(
    "raw,expected",
    [("3500K", "3500k"), ("4M", "4000k"), ("4m", "4000k"), ("8000000", "8000k"), ("3.5M", "3500k")],
)
def test_default_bitrates_canonicalise(settings, raw, expected):
    store = SettingsStore(replace(settings, maxrate=raw, bufsize="20000k"), None)
    assert store.defaults["maxrate"] == expected
    assert store.overlay(settings).maxrate == expected


@pytest.mark.parametrize("raw", ["garbage", "0", "3.5", "", "0k"])
def test_bad_default_bitrates_fall_back(settings, raw, caplog):
    store = SettingsStore(replace(settings, maxrate=raw), None)
    assert store.defaults["maxrate"] == "3500k"
    assert "THEATER_MAXRATE" in caplog.text


def test_lowercase_m_default_warns(settings, caplog):
    SettingsStore(replace(settings, maxrate="4m", bufsize="9m"), None)
    assert "lowercase m" in caplog.text


def test_out_of_range_defaults_are_kept_and_reported(settings):
    store = SettingsStore(
        replace(settings, crf=10, preset="slow", maxrate="50M", bufsize="60M"), None
    )
    d = store.describe()
    assert d["values"]["crf"] == 10 and d["values"]["preset"] == "slow"
    assert d["fields"]["crf"]["default_in_range"] is False
    assert d["fields"]["preset"]["default_in_range"] is False
    assert d["fields"]["maxrate"]["default_in_range"] is False
    assert d["fields"]["width"]["default_in_range"] is True


def test_bad_preset_default_falls_back(settings):
    assert SettingsStore(replace(settings, preset="turbo"), None).defaults["preset"] == "veryfast"


def test_conflicting_defaults_report_both_keys_and_unrelated_saves_work(settings, path):
    store = store_for(settings, path, maxrate="8000k", bufsize="4000k")
    d = store.describe()
    assert d["fields"]["maxrate"]["default_in_range"] is False
    assert d["fields"]["bufsize"]["default_in_range"] is False
    store.update({"width": 854})
    assert store.overrides == {"width": 854}


def test_overlay_keeps_non_editable_fields(settings):
    custom = replace(settings, ffmpeg="my-ffmpeg", maxrate="6m", bufsize="12m")
    store = SettingsStore(settings, None)
    assert store.overlay(custom).ffmpeg == "my-ffmpeg"
    assert SettingsStore(custom, None).overlay(custom).maxrate == "6000k"


def test_non_integer_env_value_still_aborts_startup():
    with pytest.raises(ValueError):
        Settings.from_env({"THEATER_CRF": "abc"})


# ---- store: loading


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")


def test_missing_file_means_no_overrides(settings, path):
    store = store_for(settings, path)
    assert store.overrides == {} and store.describe()["writable"] is True


def test_valid_file_applies(settings, path):
    write(path, {"version": 1, "values": {"width": 854, "height": 480}})
    store = store_for(settings, path)
    assert store.overrides == {"width": 854, "height": 480}
    assert store.overlay(settings).width == 854


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        '"text"',
        '{"version": 1, "values": []}',
        '{"values": {}}',
        '{"version": "1", "values": {}}',
        '{"version": true, "values": {}}',
        '{"version": 0, "values": {}}',
        '{"version": 1, "values": {"width": NaN}}',
        '{"version": 1, "values": {"width": Infinity}}',
    ],
)
def test_garbage_is_renamed_and_ignored(settings, path, content):
    write(path, content)
    store = store_for(settings, path)
    assert store.overrides == {}
    assert not path.exists() and path.with_name("settings.json.bad").exists()
    store.update({"width": 854})  # and it still works
    assert json.loads(path.read_text())["values"] == {"width": 854}


def test_bad_rename_is_tolerated(settings, path, monkeypatch):
    write(path, "{nope")

    def boom(*a):
        raise PermissionError("no")

    monkeypatch.setattr(os, "replace", boom)
    assert store_for(settings, path).overrides == {}


def test_newer_version_is_read_only_and_left_alone(settings, path):
    text = '{"version": 2, "values": {"width": 854}}'
    write(path, text)
    store = store_for(settings, path)
    assert store.overrides == {} and path.read_text() == text
    d = store.describe()
    assert d["writable"] is False and "could not be read" in d["unwritable_reason"]
    with pytest.raises(SettingsUnavailable, match="could not be read"):
        store.update({"width": 854})
    assert path.read_text() == text


def test_unreadable_file_is_read_only(settings, path):
    path.mkdir(parents=True)  # settings.json is a directory
    store = store_for(settings, path)
    with pytest.raises(SettingsUnavailable, match="could not be read"):
        store.update({"width": 854})
    with pytest.raises(SettingsUnavailable):
        store.reset()


def test_unknown_and_bad_entries_are_inactive_but_preserved(settings, path):
    write(
        path,
        {
            "version": 1,
            "values": {"width": 854, "crf": 3, "weird": 1, "height": None, "preset": []},
        },
    )
    store = store_for(settings, path)
    assert store.overrides == {"width": 854}
    inactive = store.describe()["inactive"]
    assert set(inactive) == {"crf", "weird", "height", "preset"}
    assert inactive["weird"]["reason"] == "unknown key"
    store.update({"width": 1280})
    assert json.loads(path.read_text())["values"] == {
        "width": 1280,
        "crf": 3,
        "weird": 1,
        "height": None,
        "preset": [],
    }


def test_null_removes_an_inactive_or_unknown_key_but_not_a_stranger(settings, path):
    write(path, {"version": 1, "values": {"weird": 1, "crf": 3}})
    store = store_for(settings, path)
    store.update({"weird": None, "crf": None})
    assert json.loads(path.read_text())["values"] == {}
    with pytest.raises(SettingsError):
        store.update({"neverheard": None})


def test_null_for_known_unstored_key_is_skipped_and_writes_nothing(settings, path):
    store = store_for(settings, path)
    store.update({"width": None})
    assert not path.exists()


def test_empty_or_malformed_changes(settings, path):
    store = store_for(settings, path)
    for bad in ({}, [], "x", None, 3):
        with pytest.raises(SettingsError):
            store.update(bad)


def test_conflict_with_env_inactive_then_reactivates(settings, path):
    write(path, {"version": 1, "values": {"maxrate": "9000k"}})
    store = store_for(settings, path)  # default bufsize 7000k conflicts
    assert store.overrides == {} and "maxrate" in store.describe()["inactive"]
    again = store_for(settings, path, bufsize="12000k")
    assert again.overrides == {"maxrate": "9000k"}


def test_unrelated_save_ignores_an_inactive_stored_maxrate(settings, path):
    write(path, {"version": 1, "values": {"maxrate": "9000k"}})
    store = store_for(settings, path)
    store.update({"width": 854})
    assert store.overrides == {"width": 854}
    assert json.loads(path.read_text())["values"]["maxrate"] == "9000k"


# ---- store: saving


def test_update_precedence_null_and_reset(settings, path):
    store = store_for(settings, path)
    assert store.effective_values()["width"] == 1280
    store.update({"width": 854, "crf": 24})
    assert store.overrides == {"width": 854, "crf": 24}
    assert json.loads(path.read_text()) == {"version": 1, "values": {"width": 854, "crf": 24}}
    store.update({"width": None})
    assert store.overrides == {"crf": 24}
    store.update({"crf": 21})  # equal to the default, still an override
    assert store.overrides == {"crf": 21}
    store.reset()
    assert store.overrides == {}
    assert json.loads(path.read_text()) == {"version": 1, "values": {}}
    assert store_for(settings, path).overrides == {}  # a fresh start sees the same


def test_update_is_all_or_nothing(settings, path):
    store = store_for(settings, path)
    with pytest.raises(SettingsError):
        store.update({"width": 854, "crf": 99})
    assert store.overrides == {} and not path.exists()


def test_failed_replace_keeps_old_file_state_and_cleans_temp(settings, path, monkeypatch):
    store = store_for(settings, path)
    store.update({"width": 854})
    before = path.read_text()

    def boom(*a):
        raise OSError(5, "I/O error")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(SettingsUnavailable, match="Cannot save settings: I/O error"):
        store.update({"width": 1280})
    monkeypatch.undo()
    assert path.read_text() == before and store.overrides == {"width": 854}
    assert list(path.parent.glob("*.tmp")) == []


def test_windows_permission_error_is_retried(settings, path, monkeypatch):
    store = store_for(settings, path)
    real, calls = os.replace, []

    def flaky(src, dst):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError(13, "in use")
        real(src, dst)

    monkeypatch.setattr(os, "replace", flaky)
    monkeypatch.setattr(vs.os, "name", "nt")
    monkeypatch.setattr(vs.time, "sleep", lambda s: None)
    store.update({"width": 854})
    assert len(calls) == 3 and store.overrides == {"width": 854}


def test_unwritable_data_directory_does_not_stop_startup(settings, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where the directory should be")
    store = SettingsStore(settings, blocker / "settings.json")
    d = store.describe()
    assert d["writable"] is False and d["unwritable_reason"].startswith("Cannot save settings")
    assert str(blocker) not in json.dumps(d)
    with pytest.raises(SettingsUnavailable, match="Cannot save settings"):
        store.update({"width": 854})
    assert store.overrides == {}  # not kept in memory either


def test_stale_temp_files_are_removed_at_startup(settings, path):
    path.parent.mkdir(parents=True)
    stale = path.parent / "settings.json.abc123.tmp"
    stale.write_text("x")
    store_for(settings, path)
    assert not stale.exists()


def test_memory_only_store_never_touches_disk(settings, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = SettingsStore(settings, None)
    store.update({"width": 854})
    assert store.overrides == {"width": 854}
    store.reset()
    assert {p.name for p in tmp_path.iterdir()} == {"content"}  # only the fixture


def test_describe_shape_and_no_secrets(settings, path):
    secret = replace(settings, admin_password="very-secret-password")
    store = SettingsStore(secret, path)
    d = store.describe()
    assert set(d["values"]) == set(vs.EDITABLE) == set(d["defaults"]) == set(d["fields"])
    assert set(d) == {
        "values",
        "defaults",
        "writable",
        "unwritable_reason",
        "overridden",
        "inactive",
        "fields",
    }
    text = json.dumps(d)
    assert "very-secret-password" not in text and str(path.parent) not in text


# ---- concurrency


def test_concurrent_updates_keep_file_valid_and_rule_intact(settings, path):
    store = store_for(settings, path)
    errors = []

    def worker(n):
        for i in range(20):
            try:
                if n % 2:
                    store.update({"maxrate": f"{1000 + i * 100}k", "bufsize": f"{3000 + i * 100}k"})
                else:
                    store.update({"bufsize": f"{2000 + i * 100}k"})
            except SettingsError:
                pass
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    values = json.loads(path.read_text())["values"]
    merged = {**store.defaults, **values}
    assert vs.kbit(merged["bufsize"]) >= vs.kbit(merged["maxrate"])
    assert store_for(settings, path).overrides == store.overrides


def test_update_versus_reset_from_two_threads(settings, path):
    store = store_for(settings, path)
    stop = threading.Event()

    def resetter():
        while not stop.is_set():
            store.reset()

    t = threading.Thread(target=resetter)
    t.start()
    for i in range(30):
        store.update({"width": 160 + 2 * i})
    stop.set()
    t.join()
    assert json.loads(path.read_text())["version"] == 1
    assert store_for(settings, path).overrides == store.overrides


def test_readers_do_not_wait_for_a_save(settings, path):
    store = store_for(settings, path)
    done = threading.Event()
    with store._lock:  # a save in progress

        def read():
            store.effective_values()
            store.describe()
            store.overlay(settings)
            done.set()

        t = threading.Thread(target=read)
        t.start()
        assert done.wait(2)
    t.join()
