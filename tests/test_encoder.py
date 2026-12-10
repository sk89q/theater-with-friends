from dataclasses import replace
from pathlib import Path

from theater.encoder import (
    Job,
    Options,
    Prepared,
    build_command,
    filter_path,
    prepare,
    video_filter,
)


def job(tmp_path, **kw) -> Job:
    kw.setdefault("has_audio", True)
    return Job(src=tmp_path / "in.mp4", workdir=tmp_path / "w", **kw)


def plain(settings, tmp_path, **kw):
    j = job(tmp_path, **kw)
    return build_command(settings, j, prepare(settings, j))


def test_video_chain_squares_pixels_then_fits_and_pads(settings, tmp_path):
    chain = video_filter(settings, job(tmp_path), Prepared(None, False))
    assert chain == (
        "scale=w='iw*sar':h=ih,setsar=1,"
        "scale=1280:720:force_original_aspect_ratio=decrease:force_divisible_by=2,"
        "pad=1280:720:-1:-1,setsar=1,fps=30,format=yuv420p"
    )


def test_size_comes_from_settings(settings, tmp_path):
    s = replace(settings, width=640, height=360, fps=25)
    chain = video_filter(s, job(tmp_path), Prepared(None, False))
    assert "scale=640:360:" in chain and "pad=640:360:" in chain and "fps=25" in chain


def test_command_with_audio(settings, tmp_path):
    cmd = plain(settings, tmp_path)
    assert cmd[0] == "ffmpeg" and "-nostdin" in cmd
    assert cmd.count("-i") == 1 and cmd[cmd.index("-i") + 1] == str(tmp_path / "in.mp4")
    assert cmd[cmd.index("-readrate") + 1] == "1"
    assert "-readrate_initial_burst" not in cmd
    assert "-ss" not in cmd and "-shortest" not in cmd and "anullsrc" not in " ".join(cmd)
    assert cmd[cmd.index("-map") : cmd.index("-map") + 4] == ["-map", "0:v:0", "-map", "0:a:0"]
    assert cmd[cmd.index("-force_key_frames") + 1] == "expr:gte(t,n_forced*2)"
    assert cmd[cmd.index("-b:a") + 1] == "160k" and cmd[cmd.index("-ar") + 1] == "48000"
    assert cmd[cmd.index("-crf") + 1] == "21" and cmd[cmd.index("-preset") + 1] == "veryfast"
    assert cmd[cmd.index("-maxrate") + 1] == "3500k" and cmd[cmd.index("-bufsize") + 1] == "7000k"
    assert cmd[-1] == "s%05d.ts" and "-segment_time_delta" in cmd


def test_command_without_audio_adds_silence_and_shortest(settings, tmp_path):
    cmd = plain(settings, tmp_path, has_audio=False)
    assert cmd.count("-i") == 2
    assert "anullsrc=r=48000:cl=stereo" in cmd and "-shortest" in cmd
    maps = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-map"]
    assert maps == ["0:v:0", "1:a"]
    # the silent input is declared before any -map, which would otherwise attach to it
    assert cmd.index("anullsrc=r=48000:cl=stereo") < cmd.index("-map")


def test_burst_and_start_are_input_options(settings, tmp_path):
    cmd = plain(settings, tmp_path, burst=True, options=Options(start=90))
    first_input = cmd.index("-i")
    for flag in ("-ss", "-readrate", "-readrate_initial_burst"):
        assert cmd.index(flag) < first_input
    assert cmd[cmd.index("-ss") + 1] == "90"
    assert cmd[cmd.index("-readrate_initial_burst") + 1] == "4"


def test_volume_boost(settings, tmp_path):
    cmd = plain(settings, tmp_path, options=Options(boost=(6, -20)))
    assert (
        cmd[cmd.index("-af") + 1] == "compand=.3 .3:1 1:-90/-60 -60/-40 -40/-30 -20/-20:6:6:-20:0.2"
    )


def test_subtitles_are_copied_under_a_fixed_name(settings, tmp_path):
    src = tmp_path / "Evil [name]: 'x'.srt"
    src.write_text("1\n")
    j = job(tmp_path, subtitles=src)
    prepared = prepare(settings, j)
    assert prepared.subtitle_name == "sub.srt"
    assert (j.workdir / "sub.srt").read_text() == "1\n"
    chain = video_filter(settings, j, prepared)
    assert "subtitles=sub.srt" in chain and "setpts" not in chain


def test_subtitles_with_start_time_shift_timestamps(settings, tmp_path):
    src = tmp_path / "a.ass"
    src.write_text("x")
    j = job(tmp_path, subtitles=src, options=Options(start=90))
    chain = video_filter(settings, j, prepare(settings, j))
    assert "setpts=PTS+90/TB,subtitles=sub.ass,setpts=PTS-STARTPTS" in chain


def test_overlay_uses_textfiles_without_expansion(settings, tmp_path):
    s = replace(settings, font=Path("/usr/share/fonts/DejaVuSans.ttf"))
    j = job(tmp_path, options=Options(overlay=("Hello %{x}", "It's: 50%")))
    prepared = prepare(s, j)
    assert prepared.overlay
    assert (j.workdir / "t1.txt").read_text() == "Hello %{x}"
    chain = video_filter(s, j, prepared)
    assert chain.count("drawtext=textfile=") == 2 and chain.count("expansion=none") == 2
    assert "Hello" not in chain and "50%" not in chain  # text never enters the filter string


def test_overlay_is_skipped_without_a_font(settings, tmp_path):
    j = job(tmp_path, options=Options(overlay=("a", "b")))
    prepared = prepare(settings, j)
    assert not prepared.overlay
    assert "drawtext" not in video_filter(settings, j, prepared)


def test_filter_path_escaping():
    assert filter_path("/usr/share/fonts/a.ttf") == "/usr/share/fonts/a.ttf"
    assert filter_path("C:\\Windows\\Fonts\\arial.ttf") == "C\\\\:/Windows/Fonts/arial.ttf"
    assert filter_path("a'b,c") == "a\\\\'b\\\\,c"


def test_option_labels():
    assert Options().labels() == []
    labels = Options(start=75, overlay=("a", "b"), boost=(3, -10)).labels()
    assert labels == ["corner overlay (a / b)", "skip ahead 1:15", "volume boost (3, -10)"]
