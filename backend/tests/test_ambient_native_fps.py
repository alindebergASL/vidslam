"""D1: an Ambient render keeps its take's own frame rate.

A 24 or 25 fps take was resampled to 30 fps, so every 4th or 5th frame was
shown twice (judder on slow camera moves). Now every piece, the tiling and
the final encode run at the take's rate when it is a standard one, and at
30 fps otherwise.
"""
from __future__ import annotations

import json
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest


def _clip(path: Path, rate: str, seconds: float = 4.0) -> Path:
    # A moving pattern, so frames differ and a dropped or doubled frame is real.
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                    "-i", f"testsrc2=s=320x180:r={rate}:d={seconds}",
                    "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


def _rate_and_frames(video: Path) -> tuple[Fraction, int, float]:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
                          "-show_entries", "stream=avg_frame_rate,r_frame_rate,nb_read_frames:format=duration",
                          "-of", "json", str(video)], check=True, capture_output=True, text=True).stdout
    data = json.loads(out)
    st = data["streams"][0]
    return Fraction(st["r_frame_rate"]), int(st["nb_read_frames"]), float(data["format"]["duration"])


def _compose(tmp: Path, rate: str, **kw):
    from app.services.renderer import AmbientRenderInputs, compose_ambient

    clip = _clip(tmp / f"take_{rate.replace('/', '_')}.mp4", rate)
    return compose_ambient(AmbientRenderInputs(
        project_id=1, out_dir=tmp / "out", clip_path=clip, total_seconds=8.0,
        crossfade_seconds=1.0, fade_seconds=0.5, resolution="720p", **kw,
    ))


@pytest.mark.parametrize("stated, want", [
    (24.0, Fraction(24)), (23.976, Fraction(24000, 1001)), (25.0, Fraction(25)), (29.97, Fraction(30000, 1001)),
    (30.0, Fraction(30)), (50.0, Fraction(50)), (60.0, Fraction(60)),
    (0.0, Fraction(30)), (17.3, Fraction(30)), (1000.0, Fraction(30)),
])
def test_native_rate_keeps_standard_rates_only(stated, want):
    from app.services.renderer import native_rate

    assert native_rate(stated) == want


@pytest.mark.parametrize("rate, want", [("24", Fraction(24)), ("25", Fraction(25)), ("30", Fraction(30))])
def test_an_ambient_render_keeps_the_takes_frame_rate(tmp_path, rate, want):
    out = _compose(tmp_path, rate)
    got, frames, seconds = _rate_and_frames(out.final_video_path)
    assert got == want, out.log[:400]
    # A whole number of frames at that rate fills the video: nothing doubled.
    assert abs(frames - seconds * float(want)) <= 2, (frames, seconds)
    unit_rate, _n, _s = _rate_and_frames(out.unit_path)
    assert unit_rate == want
    assert out.log.startswith(f"frame rate: {want.numerator} fps")


def test_a_slowed_take_keeps_its_rate(tmp_path):
    out = _compose(tmp_path, "25", slow_factor=1.25)
    assert _rate_and_frames(out.final_video_path)[0] == Fraction(25)


def test_a_found_loop_stretch_is_cut_on_the_takes_own_frames(tmp_path):
    out = _compose(tmp_path, "24", loop_in=0.75, loop_out=3.25)
    got, _frames, _s = _rate_and_frames(out.unit_path)
    assert got == Fraction(24)
    # 2.5 s at 24 fps: 60 frames exactly (at 30 fps it was 75 resampled ones).
    assert abs(out.unit_seconds - 2.5) < 0.05, out.unit_seconds


def test_the_rate_is_only_for_the_ambient_render(tmp_path):
    from app.services import renderer

    _compose(tmp_path, "24")
    assert renderer._fps() == float(renderer.FPS) and renderer._r() == str(renderer.FPS)


@pytest.mark.parametrize("rate, want", [("24", Fraction(24)), ("25", Fraction(25))])
def test_a_chain_of_takes_is_joined_at_their_own_rate(tmp_path, rate, want):
    from app.services import renderer

    segs = [_clip(tmp_path / f"seg{i}.mp4", rate, seconds=3.0) for i in range(3)]
    dst, length = renderer.join_segments(segs, tmp_path / "joined.mp4", aspect_ratio="16:9", crossfade=0.5,
                                         resolution="720p")
    got, frames, _s = _rate_and_frames(dst)
    assert got == want
    # Three 3 s takes, two 0.5 s dissolves: 8 s of the takes' own frames.
    assert abs(frames - 8.0 * float(want)) <= 2, frames
    assert renderer._fps() == float(renderer.FPS)
