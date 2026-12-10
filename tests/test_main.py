from dataclasses import replace

from theater.__main__ import build_player


def test_build_player_persists_settings_in_the_data_dir(settings):
    p = build_player(settings)
    p.store.update({"width": 854})
    assert (settings.data_dir / "settings.json").is_file()
    assert build_player(settings).store.overrides == {"width": 854}


def test_build_player_survives_an_unwritable_data_dir(settings, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("file")
    p = build_player(replace(settings, data_dir=blocker / "data"))
    assert p.store.describe()["writable"] is False


def test_build_player_does_not_write_into_the_working_directory(settings, tmp_path, monkeypatch):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    build_player(settings)
    assert not (cwd / "data").exists()
