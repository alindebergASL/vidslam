"""D2: the Ambient audio watchdog, Cancel, real signal and loudness.

- An ffmpeg step watched for progress is killed when its output time hasn't
  moved for STALL_SECONDS (RenderStalled); a stalled final mix is tried once
  more with MP3 copies of the beds, then fails with a clear message.
- Cancel stops a running step (RenderStopped), and the render ends cancelled.
- A bed with no real sound (below -60 LUFS) is refused before the mix; a
  finished video with a silent stretch of 3 s or more fails its check.
- Each bed is levelled to -20 LUFS (raised by at most +12 dB) and limited
  on its own; the volumes set the balance and the mix is aimed at the
  target as a whole. The finished mix lands at -21.5 +/-1.5
  LUFS with a true peak at or below -1 dBTP (corrected once when not: a
  gain to the loudness target, and a limiter set low enough for the peak).
"""
from __future__ import annotations

import math
import os
import subprocess
import time
from pathlib import Path

import pytest


def _tone(path: Path, seconds: float, *, db: float = -20.0, freq: int = 330) -> Path:
    """A stereo sine peaking at `db` dBFS (lavfi's sine= peaks near -21 dBFS,
    so the amplitude is set exactly instead)."""
    amp = 10 ** (db / 20.0)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                    "-i", f"aevalsrc={amp:.6f}*sin(2*PI*{freq}*t):s=48000:d={seconds}",
                    "-ac", "2", str(path)], check=True)
    return path


def _silence(path: Path, seconds: float) -> Path:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                    "-i", f"anullsrc=r=48000:cl=stereo:d={seconds}", str(path)], check=True)
    return path


def _gapped(path: Path, tmp: Path) -> Path:
    """4 s of tone, 6 s of silence, 6 s of tone."""
    a, b, c = _tone(tmp / "g_a.wav", 4.0), _silence(tmp / "g_b.wav", 6.0), _tone(tmp / "g_c.wav", 6.0)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(a), "-i", str(b), "-i", str(c),
                    "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1[o]", "-map", "[o]", str(path)],
                   check=True)
    return path


def _peaky(path: Path, seconds: float, *, tone: float, video: bool = False) -> Path:
    """A quiet stereo tone (amplitude `tone`) with a 5 ms burst near full
    scale every 2 s: its loudness is low and its peak is near 0 dBFS, like
    a nature bed of soft wind and a snapping twig. With `video`, an
    AAC-encoded finished video of it (as the mix is)."""
    e = f"{tone}*sin(2*PI*330*t)+0.9*lt(mod(t\\,2)\\,0.005)*sin(2*PI*1500*t)"
    src = ["-f", "lavfi", "-i", f"aevalsrc={e}|{e}:s=48000:d={seconds}"]
    if video:
        cmd = ["-f", "lavfi", "-i", f"testsrc2=s=320x180:r=24:d={seconds}", *src,
               "-shortest", "-c:v", "libx264", "-c:a", "aac"]
    else:
        cmd = src
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *cmd, str(path)], check=True)
    return path


def _clip(path: Path, seconds: float = 4.0) -> Path:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                    "-i", f"testsrc2=s=320x180:r=24:d={seconds}", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


def _inputs(tmp: Path, **kw):
    from app.services.renderer import AmbientRenderInputs

    base = dict(project_id=1, out_dir=tmp / "out", clip_path=_clip(tmp / "take.mp4"), total_seconds=12.0,
                crossfade_seconds=1.0, fade_seconds=1.0, resolution="720p")
    base.update(kw)
    return AmbientRenderInputs(**base)


# ---------- the watchdog ----------


def test_a_step_with_no_progress_is_killed_as_a_stall(tmp_path):
    from app.services import renderer

    fifo = tmp_path / "never"
    os.mkfifo(fifo)
    # Held open for writing and never written to: ffmpeg waits forever.
    w = os.open(fifo, os.O_RDWR)
    try:
        t0 = time.monotonic()
        rc, log = renderer._run(["ffmpeg", "-y", "-f", "s16le", "-ar", "48000", "-ac", "2", "-i", str(fifo),
                                 str(tmp_path / "out.wav")], timeout=120, stall=2.0)
        took = time.monotonic() - t0
    finally:
        os.close(w)
    assert rc == -3 and "stalled" in log, log[-300:]
    assert took < 15, took


def test_a_step_that_progresses_is_not_a_stall(tmp_path):
    from app.services import renderer

    rc, log = renderer._run(["ffmpeg", "-y", "-f", "lavfi", "-re", "-i", "sine=duration=4",
                             str(tmp_path / "out.wav")], timeout=60, stall=2.0)
    assert rc == 0, log[-300:]
    assert (tmp_path / "out.wav").exists()


def test_a_watched_step_stops_on_cancel(tmp_path):
    from app.services import renderer

    t0 = time.monotonic()
    rc, _log = renderer._run(["ffmpeg", "-y", "-f", "lavfi", "-re", "-i", "sine=duration=60",
                              str(tmp_path / "out.wav")], timeout=120, stall=30.0,
                             should_stop=lambda: time.monotonic() - t0 > 1.5)
    assert rc == -2 and time.monotonic() - t0 < 10


def test_a_stalled_mix_is_tried_once_with_mp3_beds(tmp_path, monkeypatch):
    from app.services import renderer

    real, calls = renderer._tile_and_mux, []

    def flaky(pieces, out, **kw):  # noqa: ANN001, ANN003
        calls.append(kw["music_unit"])
        if len(calls) == 1:
            raise renderer.RenderStalled("the final mix stalled: ffmpeg made no progress for 60 s")
        return real(pieces, out, **kw)

    monkeypatch.setattr(renderer, "_tile_and_mux", flaky)
    out = renderer.compose_ambient(_inputs(tmp_path, music_path=_tone(tmp_path / "m.wav", 6.0)))
    assert len(calls) == 2 and calls[1].suffix == ".mp3"
    assert "retrying with MP3 copies of the beds" in out.log
    assert out.final_video_path.exists()


def test_a_mix_that_stalls_twice_fails_clearly(tmp_path, monkeypatch):
    from app.services import renderer

    def stalls(*a, **kw):  # noqa: ANN002, ANN003
        raise renderer.RenderStalled("the final mix stalled")

    monkeypatch.setattr(renderer, "_tile_and_mux", stalls)
    with pytest.raises(renderer.RenderStalled, match="stalled twice"):
        renderer.compose_ambient(_inputs(tmp_path, music_path=_tone(tmp_path / "m.wav", 6.0)))


def test_cancel_stops_the_render_at_the_next_step(tmp_path):
    from app.services import renderer

    with pytest.raises(renderer.RenderStopped):
        renderer.compose_ambient(_inputs(tmp_path, should_stop=lambda: True))
    # Nothing leaks into the next render.
    assert renderer._STOP.get() is None


# ---------- real signal ----------


def test_a_silent_bed_is_refused_before_the_mix(tmp_path):
    from app.services import renderer

    with pytest.raises(renderer.NoAudioSignal, match="music has no real sound"):
        renderer.compose_ambient(_inputs(tmp_path, music_path=_silence(tmp_path / "m.wav", 6.0)))
    assert not (tmp_path / "out" / "final.mp4").exists()


def test_a_bed_heard_alone_with_a_long_gap_fails_before_the_mix(tmp_path, monkeypatch):
    from app.services import renderer

    def no_mix(*a, **kw):  # noqa: ANN002, ANN003
        raise AssertionError("mixed a bed with a gap")

    monkeypatch.setattr(renderer, "_tile_and_mux", no_mix)
    # As long as the video: never looped, so the 6 s gap plays as is.
    with pytest.raises(renderer.NoAudioSignal, match="nature sound bed goes silent for 6"):
        renderer.compose_ambient(_inputs(tmp_path, total_seconds=14.0,
                                         sound_path=_gapped(tmp_path / "s.wav", tmp_path)))


def test_a_gap_in_both_beds_fails_the_final_check(tmp_path):
    from app.services import renderer

    with pytest.raises(renderer.NoAudioSignal, match="finished video's sound goes silent"):
        renderer.compose_ambient(_inputs(tmp_path, total_seconds=14.0, music_volume=0.7,
                                         music_path=_gapped(tmp_path / "m.wav", tmp_path),
                                         sound_path=_gapped(tmp_path / "s.wav", tmp_path)))


def test_a_gap_the_other_bed_fills_is_not_a_failure(tmp_path):
    from app.services import renderer

    out = renderer.compose_ambient(_inputs(tmp_path, total_seconds=14.0, music_volume=0.7,
                                           music_path=_tone(tmp_path / "m.wav", 14.0),
                                           sound_path=_gapped(tmp_path / "s.wav", tmp_path)))
    assert out.final_video_path.exists() and out.audio["lufs"] is not None


def test_a_muted_silent_bed_is_not_checked(tmp_path):
    from app.services import renderer

    # A silent bed at volume 0 next to a real one: neither refused nor levelled.
    out = renderer.compose_ambient(_inputs(tmp_path, music_path=_silence(tmp_path / "m.wav", 6.0), music_volume=0.0,
                                           sound_path=_tone(tmp_path / "s.wav", 5.0), sound_volume=0.8))
    assert out.final_video_path.exists() and out.audio
    assert "loudness: music bed" not in out.log and "loudness: nature sound bed" in out.log


def test_a_muted_bed_is_not_a_silence_failure(tmp_path):
    from app.services import renderer

    out = renderer.compose_ambient(_inputs(tmp_path, music_path=_tone(tmp_path / "m.wav", 6.0), music_volume=0.0))
    assert out.final_video_path.exists() and out.audio == {}


# ---------- loudness ----------


@pytest.mark.parametrize("db", [-40.0, -8.0])
def test_beds_are_levelled_and_the_mix_lands_on_target(tmp_path, db):
    from app.services import renderer

    out = renderer.compose_ambient(_inputs(tmp_path, music_path=_tone(tmp_path / "m.wav", 6.0, db=db),
                                           sound_path=_tone(tmp_path / "s.wav", 5.0, db=db, freq=520),
                                           music_volume=1.0, sound_volume=1.0))
    a = out.audio
    assert abs(a["lufs"] - renderer.MIX_TARGET_LUFS) <= renderer.MIX_TOLERANCE_LU, a
    assert a["true_peak"] <= renderer.MIX_MAX_TRUE_PEAK, a
    assert a["lra"] is not None
    assert "loudness: music bed" in out.log and "loudness: nature sound bed" in out.log
    assert "loudness: final mix" in out.log


def test_level_beds_brings_each_bed_to_the_target(tmp_path):
    from app.services import renderer

    gains, levels, logs = renderer.level_beds([("music", _tone(tmp_path / "m.wav", 6.0, db=-25.0)),
                                               ("nature sound", None)])
    level = renderer._loudness(tmp_path / "m.wav")["I"]
    assert abs(gains[0] - (renderer.BED_TARGET_LUFS - level)) < 0.01 and gains[1] == 0.0
    assert levels == [pytest.approx(renderer.BED_TARGET_LUFS), None]
    assert len(logs) == 1 and "capped" not in logs[0]


def test_a_very_quiet_bed_is_raised_by_at_most_the_cap(tmp_path):
    from app.services import renderer

    gains, levels, logs = renderer.level_beds([("nature sound", _tone(tmp_path / "s.wav", 6.0, db=-45.0))])
    level = renderer._loudness(tmp_path / "s.wav")["I"]
    assert level < renderer.BED_TARGET_LUFS - renderer.BED_MAX_GAIN_DB
    assert gains == [renderer.BED_MAX_GAIN_DB]
    assert levels[0] == pytest.approx(level + renderer.BED_MAX_GAIN_DB)
    assert "capped at +12 dB" in logs[0]


def test_aim_mix_takes_the_volumes_as_the_balance():
    from app.services import renderer

    # One bed at 0.7: -23.1 LUFS before the make-up, +1.6 dB to the target.
    gain, line = renderer.aim_mix([(-20.0, 0.7), (None, 0.6)])
    assert gain == pytest.approx(renderer.MIX_TARGET_LUFS - (-20.0 + 20 * math.log10(0.7)), abs=0.01)
    assert "mix to about -23.1 LUFS" in line
    # Two beds at -20 LUFS, full volume: their powers add (-17 LUFS).
    gain, _ = renderer.aim_mix([(-20.0, 1.0), (-20.0, 1.0)])
    assert gain == pytest.approx(renderer.MIX_TARGET_LUFS + 20 - 10 * math.log10(2), abs=0.01)
    # Very low volumes: never more than the cap; nothing heard: nothing.
    assert renderer.aim_mix([(-20.0, 0.01)])[0] == renderer.MIX_MAX_MAKEUP_DB
    assert renderer.aim_mix([(None, 1.0), (-20.0, 0.0)]) == (0.0, None)


@pytest.mark.parametrize("music_volume", [0.3, 1.0])
def test_the_volumes_set_the_balance_and_the_first_mix_is_on_target(tmp_path, music_volume):
    from app.services import renderer

    out = renderer.compose_ambient(_inputs(tmp_path, music_path=_tone(tmp_path / "m.wav", 6.0, db=-30.0),
                                           sound_path=_tone(tmp_path / "s.wav", 5.0, db=-12.0, freq=520),
                                           music_volume=music_volume, sound_volume=0.4))
    a = out.audio
    # No correction pass: the first mix lands on the target whatever the volumes.
    assert a["corrected_db"] == 0.0, (a, out.log)
    assert abs(a["lufs"] - renderer.MIX_TARGET_LUFS) <= renderer.MIX_TOLERANCE_LU, a


def test_each_bed_is_limited_on_its_own_before_the_mix(tmp_path, monkeypatch):
    from app.services import renderer

    graphs: list[str] = []
    real = renderer._run

    def spy(cmd, timeout=None, should_stop=None, stall=None):  # noqa: ANN001
        if "-stream_loop" in cmd and "-filter_complex" in cmd:
            graphs.append(cmd[cmd.index("-filter_complex") + 1])
        return real(cmd, timeout=timeout, should_stop=should_stop, stall=stall)

    monkeypatch.setattr(renderer, "_run", spy)
    renderer.compose_ambient(_inputs(tmp_path, music_path=_tone(tmp_path / "m.wav", 6.0, db=-30.0),
                                     sound_path=_peaky(tmp_path / "s.wav", 6.0, tone=0.004),
                                     music_volume=0.7, sound_volume=0.6))
    bed_limit = f"alimiter=limit={10 ** (renderer.BED_LIMIT_DB / 20):.4f}"
    (graph,) = graphs
    # Levelled, limited, then at its volume: for each bed, before amix.
    for i in (1, 2):
        chain = graph.split(";")[i - 1]
        assert chain.startswith(f"[{i}:a]volume=") and bed_limit in chain, chain
        assert chain.index(bed_limit) < chain.rindex("volume=")
    assert "amix" in graph and graph.index("amix") > graph.index(bed_limit)


def _quiet_video(path: Path, amp: float) -> Path:
    """A finished video with a quiet mono tone (no limiter, no levelling)."""
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=8",
                    "-f", "lavfi", "-i", f"aevalsrc={amp}*sin(2*PI*330*t):s=48000:d=8",
                    "-shortest", "-c:v", "libx264", "-c:a", "aac", str(path)], check=True)
    return path


def test_a_mix_off_target_is_corrected_once(tmp_path):
    from app.services import renderer

    video = _quiet_video(tmp_path / "quiet.mp4", 0.06)
    assert renderer._loudness(video)["I"] < renderer.MIX_TARGET_LUFS - 4
    report, logs = renderer.check_final_audio(video, 8.0)
    assert report["corrected_db"] > 4 and report["warning"] is None
    assert abs(report["lufs"] - renderer.MIX_TARGET_LUFS) <= renderer.MIX_TOLERANCE_LU, report
    assert any("corrected by" in line for line in logs)


def test_a_very_quiet_mix_is_raised_12_db_and_kept_with_a_warning(tmp_path):
    from app.services import renderer

    video = _quiet_video(tmp_path / "quieter.mp4", 0.01)
    before = renderer._loudness(video)["I"]
    report, logs = renderer.check_final_audio(video, 8.0)
    assert report["corrected_db"] == pytest.approx(renderer.MIX_MAX_MAKEUP_DB)
    assert report["lufs"] == pytest.approx(before + renderer.MIX_MAX_MAKEUP_DB, abs=0.5)
    assert report["warning"] == "quiet" and any("left at" in line for line in logs)
    assert any("raised by +12.0 dB (at most +12)" in line for line in logs)


def test_a_peak_only_miss_is_limited_not_turned_up(tmp_path):
    from app.services import renderer

    video = _peaky(tmp_path / "peaky.mp4", 8.0, tone=0.075, video=True)
    before = renderer._loudness(video)
    assert before["TP"] > renderer.MIX_MAX_TRUE_PEAK
    assert abs(before["I"] - renderer.MIX_TARGET_LUFS) <= renderer.MIX_TOLERANCE_LU, before
    report, logs = renderer.check_final_audio(video, 8.0)
    assert report["corrected_db"] == 0.0, report
    assert report["true_peak"] <= renderer.MIX_MAX_TRUE_PEAK, report
    assert abs(report["lufs"] - renderer.MIX_TARGET_LUFS) <= renderer.MIX_TOLERANCE_LU, report
    assert any("limited at" in line for line in logs)


def test_a_quiet_peaky_mix_is_raised_without_raising_its_peak(tmp_path):
    from app.services import renderer

    # Too quiet and already peaking: a gain to the loudness target alone
    # pushes the peak over (the host's re-render: -0.3 dBTP).
    video = _peaky(tmp_path / "quiet_peaky.mp4", 8.0, tone=0.03, video=True)
    before = renderer._loudness(video)
    assert before["I"] < renderer.MIX_TARGET_LUFS - renderer.MIX_TOLERANCE_LU, before
    report, _ = renderer.check_final_audio(video, 8.0)
    assert report["corrected_db"] > 3, report
    assert report["true_peak"] <= renderer.MIX_MAX_TRUE_PEAK, report
    assert abs(report["lufs"] - renderer.MIX_TARGET_LUFS) <= renderer.MIX_TOLERANCE_LU, report


def test_a_peaky_bed_renders_on_target_under_the_peak(tmp_path):
    from app.services import renderer

    out = renderer.compose_ambient(_inputs(tmp_path, sound_path=_peaky(tmp_path / "s.wav", 6.0, tone=0.004),
                                           sound_volume=1.0))
    a = out.audio
    assert a["true_peak"] <= renderer.MIX_MAX_TRUE_PEAK, a
    assert abs(a["lufs"] - renderer.MIX_TARGET_LUFS) <= renderer.MIX_TOLERANCE_LU, a


def _snappy(path: Path, seconds: float) -> Path:
    """A bed whose loudness is in rare snaps: a soft tone with a 1 ms
    burst near full scale every 3 s (about -26 LUFS, -1 dBTP); after its
    own limiter, far quieter (the host's nature bed: -41 LUFS)."""
    e = "0.005*sin(2*PI*330*t)+0.9*lt(mod(t\\,3)\\,0.001)*sin(2*PI*1500*t)"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                    "-i", f"aevalsrc={e}|{e}:s=48000:d={seconds}", str(path)], check=True)
    return path


def test_a_snappy_bed_alone_is_raised_at_most_12_db_and_kept_with_a_warning(tmp_path):
    from app.services import renderer

    out = renderer.compose_ambient(_inputs(tmp_path, total_seconds=20.0, sound_volume=0.6,
                                           sound_path=_snappy(tmp_path / "s.wav", 12.0)))
    a = out.audio
    # Under the target, kept, with its peak in range and the warning set.
    assert a["lufs"] < renderer.MIX_TARGET_LUFS - renderer.MIX_TOLERANCE_LU, a
    assert a["true_peak"] <= renderer.MIX_MAX_TRUE_PEAK, a
    assert a["warning"] == "quiet"
    # The make-up and the correction together: at most +12 dB.
    makeup = float(out.log.split("dB to the target")[0].rsplit(";", 1)[1].strip())
    assert makeup + a["corrected_db"] <= renderer.MIX_MAX_MAKEUP_DB + 0.01, (makeup, a)
    assert "limited at -6 dBFS" in out.log and "left at" in out.log


def test_level_beds_measures_a_bed_after_its_own_limiter(tmp_path):
    from app.services import renderer

    gains, levels, _ = renderer.level_beds([("nature sound", _snappy(tmp_path / "s.wav", 12.0))])
    raw = renderer._loudness(tmp_path / "s.wav")["I"]
    # Most of its loudness is in the snaps the limiter takes off.
    assert levels[0] < raw + gains[0] - 3, (raw, gains, levels)
    assert gains == [renderer.BED_MAX_GAIN_DB]


def _fake_correction(monkeypatch, peaks: list[float]):
    """check_final_audio with ffmpeg stood in: the mix measures -26 LUFS
    and -2 dBTP; each correction's file measures on target with the next
    of `peaks`. Returns the -af chains the corrections ran."""
    from app.services import renderer

    chains: list[str] = []
    left = list(peaks)

    def run(cmd, timeout=None, should_stop=None, stall=None):  # noqa: ANN001
        chains.append(cmd[cmd.index("-af") + 1])
        Path(cmd[-1]).write_bytes(b"x")
        return 0, ""

    def loudness(src, *, silence=False, timeout=None, pre=""):  # noqa: ANN001
        if pre:
            return {"I": renderer.MIX_TARGET_LUFS, "LRA": 1.0, "TP": -3.0}
        if "_level" in Path(src).name:
            return {"I": renderer.MIX_TARGET_LUFS, "LRA": 1.0, "TP": left.pop(0)}
        return {"I": -26.0, "LRA": 1.0, "TP": -2.0, **({"silences": []} if silence else {})}

    monkeypatch.setattr(renderer, "_run", run)
    monkeypatch.setattr(renderer, "_loudness", loudness)
    return chains


def test_a_correction_that_still_misses_the_peak_is_tried_again_lower(tmp_path, monkeypatch):
    from app.services import renderer

    final = tmp_path / "final.mp4"
    final.write_bytes(b"x")
    chains = _fake_correction(monkeypatch, [1.8, -1.6])
    report, logs = renderer.check_final_audio(final, 10.0)
    assert len(chains) == 2 and report["true_peak"] == -1.6 and report["warning"] is None
    limits = [float(c.split("limit=")[1].split(":")[0]) for c in chains]
    # The second try's ceiling: -1 dBTP less the 4.8 dB overshoot, less 0.5.
    assert limits[0] == pytest.approx(10 ** (renderer.MIX_LIMIT_DB / 20), abs=1e-4)
    assert limits[1] == pytest.approx(10 ** ((renderer.MIX_MAX_TRUE_PEAK - 4.8 - 0.5) / 20), abs=1e-4)
    assert any("tried again" in line for line in logs)


def test_a_peak_that_still_misses_is_turned_down_never_kept(tmp_path, monkeypatch):
    from app.services import renderer

    final = tmp_path / "final.mp4"
    final.write_bytes(b"x")
    chains = _fake_correction(monkeypatch, [1.8, 0.5, 0.2, -1.2])
    report, _ = renderer.check_final_audio(final, 10.0)
    assert len(chains) == renderer.CORRECTION_RETRIES + 2
    gains = [float(c.split("volume=")[1].split("dB")[0]) for c in chains]
    # The last try is the same correction turned down by the overshoot.
    assert gains[-1] == pytest.approx(gains[-2] - (0.2 - renderer.MIX_MAX_TRUE_PEAK + 0.5), abs=0.01)
    assert report["true_peak"] <= renderer.MIX_MAX_TRUE_PEAK


def test_a_peak_never_brought_in_range_fails_the_render(tmp_path, monkeypatch):
    from app.services import renderer

    final = tmp_path / "final.mp4"
    final.write_bytes(b"mix")
    tries = renderer.CORRECTION_RETRIES + renderer.TURN_DOWN_TRIES + 1
    chains = _fake_correction(monkeypatch, [0.5] * tries)
    with pytest.raises(RuntimeError, match="never|not kept"):
        renderer.check_final_audio(final, 10.0)
    assert len(chains) == tries
    gains = [float(c.split("volume=")[1].split("dB")[0]) for c in chains]
    # Each turn-down goes further than the one before.
    assert gains[-1] < gains[-2] < gains[-3]
    # The mix is left as it was, and no corrected copy is left behind.
    assert final.read_bytes() == b"mix" and not (tmp_path / "final_level.mp4").exists()


def test_the_correction_raises_by_no_more_than_the_room_left(tmp_path, monkeypatch):
    from app.services import renderer

    final = tmp_path / "final.mp4"
    final.write_bytes(b"x")
    chains = _fake_correction(monkeypatch, [-2.0])
    renderer.check_final_audio(final, 10.0, raised_db=9.0)
    (chain,) = chains
    assert float(chain.split("volume=")[1].split("dB")[0]) == pytest.approx(3.0)


# ---------- the scene's render ----------


def test_cancel_during_the_compose_ends_the_render_cancelled(auth_client, monkeypatch):
    from app import models
    from app.db import SessionLocal
    from app.services import ambient

    from .test_ambient_seam_gate import _scene

    scene = _scene(auth_client)
    sid = scene["id"]
    real = ambient.compose_ambient

    def cancel_then_compose(inputs):  # noqa: ANN001
        db = SessionLocal()
        try:
            db.query(models.Render).filter(models.Render.project_id == sid,
                                           models.Render.status == "rendering").update(
                {"status": "cancelled"}, synchronize_session=False)
            # As POST /projects/{id}/cancel, which writes both together.
            db.query(models.VideoProject).filter(models.VideoProject.id == sid).update(
                {"status": "cancelled"}, synchronize_session=False)
            db.commit()
        finally:
            db.close()
        return real(inputs)

    monkeypatch.setattr(ambient, "compose_ambient", cancel_then_compose)
    db = SessionLocal()
    try:
        render = ambient.render_scene(db, sid, accept_seam=True)
        assert render.status == "cancelled" and render.error == ""
    finally:
        db.close()
    assert auth_client.get(f"/api/ambient/{sid}").json()["status"] == "cancelled"
