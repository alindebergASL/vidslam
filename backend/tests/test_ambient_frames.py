"""An Ambient video holds exactly round(length x fps) pictures: its pieces
are planned in whole frames, so nothing is lost or added where two meet,
at 29.97 and 23.976 fps too. Real ffmpeg."""
from __future__ import annotations

import subprocess
from fractions import Fraction
from pathlib import Path

import pytest
from PIL import Image

from app.services import renderer as r

NTSC, FILM = Fraction(30000, 1001), Fraction(24000, 1001)


def _clip(path: Path, rate: Fraction, frames: int, color: str = "gray") -> Path:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                    "-i", f"color=c={color}:s=160x90:r={rate}", "-frames:v", str(frames),
                    "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


def _frames(path: Path) -> int:
    """Pictures decoded, not the container's own count."""
    said = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
                           "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(path)],
                          capture_output=True, text=True, check=True).stdout
    return int(said.strip().rstrip(","))


def _compose(tmp: Path, rate: Fraction, total: float, *, frames: int = 96, clips: int = 1, **kw):
    made = [_clip(tmp / f"{i}.mp4", rate, frames, c) for i, c in enumerate(("red", "green", "blue")[:clips])]
    kw = {"crossfade_seconds": 0.5, "fade_seconds": 0.5, "transition_seconds": 0.5, **kw}
    return r.compose_ambient(r.AmbientRenderInputs(
        project_id=1, out_dir=tmp / "out", clip_path=made[0], extra_clips=made[1:], total_seconds=total, **kw))


@pytest.mark.parametrize("rate,total,kw", [
    pytest.param(NTSC, 31, {"clips": 3, "variety": "day_night"}, id="day_night_29.97_31s"),
    pytest.param(NTSC, 61, {"clips": 3, "variety": "day_night"}, id="day_night_29.97_61s"),
    pytest.param(FILM, 100, {"clips": 3, "variety": "day_night"}, id="day_night_23.976_100s"),
    pytest.param(NTSC, 31, {"clips": 3, "variety": "takes"}, id="takes_29.97"),
    # One frame past the unit's boundary: used to be taken for the boundary.
    pytest.param(Fraction(24), 45, {"frames": 83, "clip_is_periodic": True}, id="one_frame_over_24"),
    pytest.param(NTSC, 20, {"overlay_title": "Rain", "title_seconds": 5}, id="title_29.97"),
    pytest.param(FILM, 20, {"slow_factor": 1.7}, id="slowed_23.976"),
    pytest.param(NTSC, 20, {"timer": "countdown"}, id="timer_29.97"),
    pytest.param(NTSC, 2, {}, id="shorter_than_a_loop"),
])
def test_the_video_holds_every_frame(tmp_path, rate, total, kw):
    out = _compose(tmp_path, rate, total, **kw)
    assert _frames(out.final_video_path) == round(total * rate)


def test_the_opening_and_a_found_loop_hold_every_frame(tmp_path):
    clip = tmp_path / "c.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc2=s=160x90:r={NTSC}:d=6",
                    "-pix_fmt", "yuv420p", str(clip)], check=True)
    out = r.compose_ambient(r.AmbientRenderInputs(
        project_id=1, out_dir=tmp_path / "out", clip_path=clip, total_seconds=20, fade_seconds=0.5,
        crossfade_seconds=0.3, loop_in=1.5, loop_out=4.5, intro=True))
    assert (tmp_path / "out" / "ambient_intro.mp4").exists()
    assert _frames(out.final_video_path) == round(20 * NTSC)


@pytest.mark.parametrize("rate,total,k", [(NTSC, 31, 3), (NTSC, 61, 3), (FILM, 100, 3), (FILM, 3601, 5)])
def test_day_night_pieces_add_up_and_share_evenly(rate, total, k):
    frames = round(total * rate)
    plan = r.variety_plan("day_night", [83, 90, 97, 101, 107][:k], frames)
    assert sum(p[-1] for p in plan) == frames
    share = [0] * k
    for p in plan:
        share[p[1] if p[0] != "trans" else p[3]] += p[-1]
    assert max(share) - min(share) <= 1


def test_a_file_with_no_picture_is_an_error(tmp_path):
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"not a video")
    with pytest.raises(RuntimeError, match="no readable picture"):
        r._frame_count(bad)


# ---------- thumbnails ----------


@pytest.mark.parametrize("make", [
    lambda src, dst: r.best_frame(src, dst, width=320, height=180),
    r._make_thumbnail,
], ids=["best_frame", "storyboard"])
def test_thumbnails_keep_the_videos_colours(tmp_path, make):
    """FFmpeg's own JPEGs came out as (194, 117, 45): BT.709 data that every
    picture viewer reads as BT.601."""
    img, clip, dst = tmp_path / "s.png", tmp_path / "c.mp4", tmp_path / "t.jpg"
    Image.new("RGB", (640, 360), (200, 120, 40)).save(img)
    r.render_image_drift_clip(img, clip, seconds=2, width=320, height=180)
    make(clip, dst)
    with Image.open(dst) as im:
        assert im.format == "JPEG"
        got = im.convert("RGB").getpixel((im.width // 2, im.height // 2))
    assert max(abs(a - b) for a, b in zip(got, (200, 120, 40), strict=True)) <= 3, got
    assert not list(tmp_path.glob(".*"))  # its working picture is gone


def test_the_ambient_thumbnail_keeps_the_videos_colours(tmp_path):
    img, clip = tmp_path / "s.png", tmp_path / "c.mp4"
    Image.new("RGB", (640, 360), (200, 120, 40)).save(img)
    r.render_image_drift_clip(img, clip, seconds=2, width=320, height=180)
    out = r.compose_ambient(r.AmbientRenderInputs(project_id=1, out_dir=tmp_path / "out", clip_path=clip,
                                                  total_seconds=4, clip_is_periodic=True, fade_seconds=0.0))
    with Image.open(out.thumbnail_path) as im:
        got = im.convert("RGB").getpixel((im.width // 2, im.height // 2))
    assert max(abs(a - b) for a, b in zip(got, (200, 120, 40), strict=True)) <= 3, got
