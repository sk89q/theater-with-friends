from pathlib import Path

from theater.playlist import CsvTail, LivePlaylist


def make(tmp_path: Path, **kw) -> LivePlaylist:
    kw.setdefault("base", 1000)
    return LivePlaylist(tmp_path, **kw)


def touch(tmp_path: Path, item: str, name: str) -> Path:
    path = tmp_path / item / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"x")
    return path


def test_empty_until_first_segment(tmp_path):
    assert make(tmp_path).render() is None


def test_basic_playlist(tmp_path):
    pl = make(tmp_path)
    pl.add_segment("a-1", "s00000.ts", 2.0)
    pl.add_segment("a-1", "s00001.ts", 1.5)
    text = pl.render()
    assert text.startswith("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:3\n")
    assert "#EXT-X-MEDIA-SEQUENCE:1000\n" in text
    assert "#EXT-X-DISCONTINUITY-SEQUENCE:1000\n" in text
    assert "#EXTINF:2.000,\na-1/s00000.ts\n#EXTINF:1.500,\na-1/s00001.ts\n" in text
    assert "#EXT-X-DISCONTINUITY\n" not in text  # nothing before the first item
    assert "ENDLIST" not in text


def test_discontinuity_before_each_later_item(tmp_path):
    pl = make(tmp_path)
    pl.add_segment("a-1", "s00000.ts", 2)
    pl.add_segment("a-1", "s00001.ts", 2)
    pl.add_segment("a-2", "s00000.ts", 2)
    pl.add_segment("a-2", "s00001.ts", 2)
    lines = pl.render().splitlines()
    assert lines.count("#EXT-X-DISCONTINUITY") == 1
    assert lines[lines.index("#EXT-X-DISCONTINUITY") + 2] == "a-2/s00000.ts"


def test_window_advances_both_sequence_numbers(tmp_path):
    pl = make(tmp_path, window=3)
    for item in ("a-1", "a-2"):
        for n in range(3):
            pl.add_segment(item, f"s{n:05d}.ts", 2)
    # segments: a-1 x3 (seq 1000..1002), a-2 x3 (1003..1005, first has discontinuity)
    text = pl.render()
    assert "#EXT-X-MEDIA-SEQUENCE:1003\n" in text
    assert "#EXT-X-DISCONTINUITY-SEQUENCE:1000\n" in text  # its tag is still listed
    assert text.count("#EXT-X-DISCONTINUITY\n") == 1
    pl.add_segment("a-2", "s00003.ts", 2)
    text = pl.render()
    assert "#EXT-X-MEDIA-SEQUENCE:1004\n" in text
    assert "#EXT-X-DISCONTINUITY-SEQUENCE:1001\n" in text  # the tag scrolled out
    assert "#EXT-X-DISCONTINUITY\n" not in text


def test_discontinuity_count_survives_pruning(tmp_path):
    pl = make(tmp_path, window=2, keep_extra=1)
    for i in range(4):
        pl.add_segment(f"a-{i}", "s00000.ts", 2)  # every segment starts an item
        pl.prune()
    text = pl.render()
    assert "#EXT-X-MEDIA-SEQUENCE:1002\n" in text
    assert "#EXT-X-DISCONTINUITY-SEQUENCE:1001\n" in text  # one tag gone; first item has none


def test_prune_deletes_old_files_and_empty_item_dirs(tmp_path):
    pl = make(tmp_path, window=2, keep_extra=1)
    paths = []
    for n in range(2):
        paths.append(touch(tmp_path, "a-1", f"s{n:05d}.ts"))
        pl.add_segment("a-1", f"s{n:05d}.ts", 2)
    pl.finish_item("a-1")
    for n in range(3):
        paths.append(touch(tmp_path, "a-2", f"s{n:05d}.ts"))
        pl.add_segment("a-2", f"s{n:05d}.ts", 2)
    pl.prune()  # 5 segments, keep 3: first two (all of a-1) go
    assert not paths[0].exists() and not paths[1].exists()
    assert not (tmp_path / "a-1").exists()
    assert paths[2].exists()
    assert not pl.is_known("a-1", "s00000.ts")
    assert pl.is_known("a-2", "s00002.ts")


def test_item_without_segments_is_removed_when_finished(tmp_path):
    pl = make(tmp_path)
    (tmp_path / "a-1").mkdir()
    pl.finish_item("a-1")
    assert not (tmp_path / "a-1").exists()


def test_failed_delete_is_retried(tmp_path, monkeypatch):
    pl = make(tmp_path, window=1, keep_extra=0)
    old = touch(tmp_path, "a-1", "s00000.ts")
    pl.add_segment("a-1", "s00000.ts", 2)
    pl.add_segment("a-1", "s00001.ts", 2)
    real_unlink = Path.unlink
    locked = {"on": True}

    def flaky(self, missing_ok=False):
        if self == old and locked["on"]:
            raise PermissionError("in use")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky)
    pl.prune()
    assert old.exists()
    locked["on"] = False
    pl.prune()
    assert not old.exists()


def test_only_known_segments_are_served(tmp_path):
    pl = make(tmp_path)
    pl.add_segment("a-1", "s00000.ts", 2)
    assert pl.segment_path("a-1", "s00000.ts") == tmp_path / "a-1" / "s00000.ts"
    assert pl.segment_path("a-1", "s00009.ts") is None
    assert pl.segment_path("..", "x") is None


def test_sequence_starts_from_clock_by_default(tmp_path):
    a = LivePlaylist(tmp_path)
    a.add_segment("x-1", "s00000.ts", 2)
    assert int(a.render().split("MEDIA-SEQUENCE:")[1].split()[0]) > 1_700_000_000


def test_csv_tail_reads_only_complete_lines(tmp_path):
    csv = tmp_path / "list.csv"
    tail = CsvTail(csv)
    assert tail.read() == []  # no file yet
    csv.write_bytes(b"s00000.ts,0.000000,2.016000\ns00001.ts,2.0160")
    assert tail.read() == [("s00000.ts", 2.016)]
    assert tail.read() == []
    with open(csv, "ab") as f:
        f.write(b"00,4.000000\nsurprise.txt,1,2\n")
    assert tail.read() == [("s00001.ts", 1.984)]
