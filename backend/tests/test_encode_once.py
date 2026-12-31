"""An Ambient video's pictures are encoded once, from lossless copies, with
keyframes only at the loops' own starts; and the finished file is proved to
be what was made. Real ffmpeg, at a small size."""
from __future__ import annotations

import struct
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest

from app.services import renderer as r
from app.services import video_check as vc


@pytest.fixture(autouse=True)
def small(monkeypatch):
    monkeypatch.setattr(r, "_dims_for_aspect", lambda *a, **k: (320, 180))


def _clip(path: Path, src: str = "testsrc2=s=320x180:r=24:d=3") -> Path:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", src, "-pix_fmt", "yuv420p", str(path)],
                   check=True)
    return path


def _keys(path: Path) -> list[int]:
    return vc.key_pictures(path)[1]


@pytest.fixture
def compose(tmp_path, monkeypatch):
    """Render, noting every ffmpeg command."""
    commands: list[list[str]] = []
    real = r._run

    def spy(cmd, *a, **k):
        commands.append([str(x) for x in cmd])
        listed = next((c for c in cmd if str(c).endswith("_list.txt")), None)
        if listed:
            commands[-1] += ["#", Path(listed).read_text()]
        return real(cmd, *a, **k)

    monkeypatch.setattr(r, "_run", spy)

    def go(clips=1, total=14, **kw):
        made = [_clip(tmp_path / f"{i}.mp4", f"testsrc2=s=320x180:r=24:d=3,hue=h={i * 90}") for i in range(clips)]
        kw = {"crossfade_seconds": 0.5, "fade_seconds": 0.5, "transition_seconds": 0.5, **kw}
        out = r.compose_ambient(r.AmbientRenderInputs(
            project_id=1, out_dir=tmp_path / "out", clip_path=made[0], extra_clips=made[1:], total_seconds=total,
            **kw))
        return out, commands

    return go


CASES = {
    "plain": {},
    "title": {"overlay_title": "Rain", "title_seconds": 4.0},
    "opening": {"loop_in": 1.0, "loop_out": 2.5, "crossfade_seconds": 0.2, "intro": True},
    "bare_opening": {"loop_in": 1.0, "loop_out": 2.5, "crossfade_seconds": 0.2, "intro": True, "fade_seconds": 0.0},
    "takes": {"clips": 3, "variety": "takes"},
    "takes_title": {"clips": 2, "variety": "takes", "overlay_title": "Rain", "title_seconds": 4.0},
    "day_night": {"clips": 3, "variety": "day_night"},
    "timer": {"timer": "countdown", "overlay_title": "Rain", "title_seconds": 1.0},
    "timer_takes": {"clips": 2, "variety": "takes", "timer": "elapsed"},
    "short": {"total": 2},
}


@pytest.mark.parametrize("name", CASES)
def test_every_picture_is_encoded_once(compose, name):
    kw = dict(CASES[name])
    out, commands = compose(**kw)
    folder = out.final_video_path.parent
    encodes = [c for c in commands if c[0] == "ffmpeg" and "-crf" in c]
    assert encodes
    for c in encodes:
        text = " ".join(c)
        if c[-1].endswith("final.mp4"):
            assert "timer" in kw  # only a timer encodes the video as a whole
            continue
        inputs = [c[i + 1] for i, x in enumerate(c) if x == "-i" and not c[i + 1].endswith("_list.txt")]
        inputs += [x.split("'")[1] for x in text.partition(" # ")[2].splitlines() if x.startswith("file ")]
        assert inputs and all(x.endswith("_master.mp4") for x in inputs), text
    if "timer" in kw:
        assert "from the lossless pieces" in out.log
        assert all(c[-1].endswith(("final.mp4", "ambient_unit.mp4", "ambient_unit_1.mp4")) for c in encodes)
    assert not list(folder.glob("*_master*")) and not list(folder.glob("ambient_norm*"))
    assert "video check: 48 pictures" in out.log if name == "short" else "video check: 336 pictures" in out.log


@pytest.mark.parametrize("name,starts", [
    ("plain", [*range(0, 336, 60)]),  # 60-picture loops: 3 s less the 0.5 s blend
    ("title", [*range(0, 336, 60)]),
    ("opening", None), ("bare_opening", None),
    ("timer", [*range(0, 336, 60)]), ("timer_takes", [*range(0, 336, 60)]),
    ("takes", [*range(0, 336, 60)]), ("takes_title", [*range(0, 336, 60)]),
])
def test_keyframes_are_only_at_the_loops_starts(compose, name, starts):
    out, _ = compose(**CASES[name])
    keys = _keys(out.final_video_path)
    if starts is None:  # after the clip's own opening
        first = keys[1]
        assert first == 26  # 1 s, and half of the 0.2 s blend
        starts = [0, *range(first, 336, 36)]
    assert keys == starts


@pytest.mark.parametrize("seconds,starts", [
    (13, [0, 300, 600]),                  # x264's own spacing would add 250 and 550
    (26.5, [0, 306, 612]),                # over 20 s: the loop's halves, 612 long
])
def test_a_timer_over_a_long_loop_adds_no_keyframes(tmp_path, seconds, starts):
    clip = _clip(tmp_path / "c.mp4", f"testsrc2=s=320x180:r=24:d={seconds}")
    out = r.compose_ambient(r.AmbientRenderInputs(
        project_id=1, out_dir=tmp_path / "out", clip_path=clip, total_seconds=30, fade_seconds=0.5,
        crossfade_seconds=0.5 if seconds == 13 else 1.0, timer="countdown"))
    assert "from the lossless pieces" in out.log
    assert _keys(out.final_video_path) == starts


def test_a_long_loop_gets_keyframes_at_equal_parts():
    token = r._RATE.set(Fraction(24))
    try:
        assert r._gop_for(420) == 420      # 17.5 s: whole
        assert r._gop_for(1440) == 480     # 60 s: thirds of 20 s
        assert r._gop_for(1441) == 131     # 11 x 131
        assert r._gop_for(1439) == 1439    # prime: no equal parts
    finally:
        r._RATE.reset(token)


def test_a_loop_with_a_keyframe_elsewhere_is_refused(tmp_path, monkeypatch):
    clip = _clip(tmp_path / "c.mp4")
    real = r._video_args
    monkeypatch.setattr(r, "_video_args", lambda *a, **k: [*real(*a, **k), "-force_key_frames", "1"])
    with pytest.raises(vc.VideoCheckFailed, match="keyframes at"):
        r._build_loop(clip, tmp_path, width=320, height=180, slow_factor=1.0, extra_vf="", crossfade=0.3, logs=[])


def test_a_grain_loop_keeps_its_grain_in_every_piece(compose, monkeypatch):
    real = vc.loop_steps
    seen: list[int] = []

    def pulse(path, slow=1.0):
        seen.append(1)
        s = real(path, slow=slow)
        s.into[0] = 9.0 if len(seen) == 1 else 2.0
        return s

    monkeypatch.setattr(vc, "loop_steps", pulse)
    _, commands = compose(overlay_title="Rain", title_seconds=1.0)
    ends = [c for c in commands if any(x.endswith(("ambient_head.mp4", "ambient_tail.mp4")) for x in c)
            and "-crf" in c]
    assert len(ends) == 2 and all("grain" in c for c in ends)


@pytest.mark.parametrize("kw", [{"slow_factor": 2.0}, {"slow_factor": 3.0}, {"clip_is_periodic": True}])
def test_slowed_and_drifting_clips_render(compose, kw):
    out, _ = compose(total=8, **kw)
    assert "video check: 192 pictures" in out.log


def test_a_still_picture_renders(tmp_path):
    clip = _clip(tmp_path / "c.mp4", "color=gray:s=320x180:r=24:d=3")
    out = r.compose_ambient(r.AmbientRenderInputs(project_id=1, out_dir=tmp_path / "out", clip_path=clip,
                                                  total_seconds=8, crossfade_seconds=0.5, fade_seconds=0.0))
    assert "video check: 192 pictures" in out.log and "colour within 0 of 255" in out.log


# ---------- memory at 4K ----------


@pytest.mark.parametrize("b_frames,dissolve,offset", [(72, 1.0, 0), (72, 0.7, 60), (30, 0.625, 5), (12, 3.0, 0)])
def test_a_change_of_take_reads_the_old_take_only_for_the_dissolve(tmp_path, b_frames, dissolve, offset):
    """Same pictures as mixing the two takes all the way through."""
    a, b = _clip(tmp_path / "a.mp4"), _clip(tmp_path / "b.mp4", "testsrc=s=320x180:r=24:d=3")
    token = r._RATE.set(Fraction(24))
    try:
        r._transition_piece(a, b, tmp_path / "t.mp4", b_frames=b_frames, dissolve=dissolve, a_offset=offset,
                            x264=r._lossless_args())
        whole = (f"[0:v]trim=start_frame={offset}:end_frame={offset + b_frames},setpts=PTS-STARTPTS[a];"
                 f"[1:v]trim=end_frame={b_frames},setpts=PTS-STARTPTS[b];"
                 f"[a][b]blend=all_expr='{r._dissolve_expr(dissolve)}':shortest=1,format=yuv420p[v]")
    finally:
        r._RATE.reset(token)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-stream_loop", "-1", "-i", str(a), "-i", str(b),
                    "-filter_complex", whole, "-map", "[v]", *r._LOSSLESS, "-r", "24", str(tmp_path / "w.mp4")],
                   check=True)
    made = _pictures(tmp_path / "t.mp4")
    assert len(made) == b_frames + 1 and made == _pictures(tmp_path / "w.mp4")


def test_only_4k_is_held_to_few_threads():
    big, usual = r._video_args(2160, grain=False, gop=48), r._video_args(1080, grain=False, gop=48)
    assert big[big.index("-threads") + 1] == "2" and "stitchable=1:sync-lookahead=0" in big
    assert "-threads" not in usual and "stitchable=1" in usual
    assert r._reading(2160) == ["-threads", "1"] and r._reading(1080) == []


# ---------- one header for all the pieces ----------


def _pictures(path: Path) -> list[str]:
    said = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0", "-f", "framemd5", "-"],
                          capture_output=True, text=True)
    return [x.split(",")[-1].strip() for x in said.stdout.splitlines() if not x.startswith("#")] + [said.stderr]


def _header_only(path: Path) -> Path:
    """The video as a player sees it that reads only the MP4's own header."""
    dst = path.with_name("header_only.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(path), "-map", "0:v:0", "-c", "copy",
                    "-bsf:v", "filter_units=remove_types=7-8", str(dst)], check=True)
    return dst


def _grain_on_the_second_loop(monkeypatch):
    real = vc.loop_steps
    seen: list[str] = []

    def pulse(path, slow=1.0):
        steps = real(path, slow=slow)
        if path.stem.startswith("ambient_unit_1"):
            seen.append(path.name)
            steps.into[0] = 9.0 if len(seen) == 1 else 2.0
        return steps

    monkeypatch.setattr(vc, "loop_steps", pulse)


@pytest.mark.parametrize("variety", ["takes", "day_night"])
def test_grain_and_standard_pieces_play_from_one_header(compose, monkeypatch, variety):
    _grain_on_the_second_loop(monkeypatch)
    out, commands = compose(clips=2, variety=variety)
    assert {"grain" in c for c in commands if c[0] == "ffmpeg" and "-crf" in c} == {True, False}
    whole = _pictures(out.final_video_path)
    assert len(whole) == 337 and whole[-1] == ""
    assert _pictures(_header_only(out.final_video_path)) == whole


def test_pieces_with_different_headers_are_refused(compose, monkeypatch):
    _grain_on_the_second_loop(monkeypatch)
    real = r._video_args
    monkeypatch.setattr(r, "_video_args",
                        lambda *a, **k: [x.replace("stitchable=1", "stitchable=0") for x in real(*a, **k)])
    with pytest.raises(vc.VideoCheckFailed, match="different video header"):
        compose(clips=2, variety="takes")


# ---------- the finished file's proof ----------


@pytest.fixture
def made(tmp_path):
    """Two pieces, and the video tiled from them: a, b, b, a."""
    args = r._video_args(180, grain=False, gop=48)
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    for p, src in ((a, "testsrc2=s=320x180:r=24:d=2"), (b, "testsrc=s=320x180:r=24:d=2")):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", src,
                        "-vf", r.TAG_709,  # as the app's own: FFmpeg 7 takes the tags from the pictures
                        *args, str(p)], check=True)

    def tile(name, pieces, *extra):
        (tmp_path / "l.txt").write_text("".join(f"file '{p}'\n" for p in pieces))
        dst = tmp_path / name
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(tmp_path / "l.txt"),
                        "-c", "copy", *extra, str(dst)], check=True)
        return dst

    return a, b, tile


def _check(final, pieces, frames=192):
    return vc.check_delivered(final, pieces, frames=frames, fps=24.0, copied=True)


def test_a_good_video_passes(made):
    a, b, tile = made
    said = _check(tile("f.mp4", [a, b, b, a]), [a, b, b, a])
    assert "192 pictures, BT.709, every one as made" in said[0]


@pytest.mark.parametrize("rate", r.NATIVE_RATES, ids=str)
def test_a_piece_states_its_exact_length_and_plays_whole(tmp_path, rate):
    """A length in milliseconds lost a part of a picture, and FFmpeg after
    9.1 joins the next piece there."""
    p = tmp_path / "p.mp4"
    for args in (r._X264, r._video_args(180, grain=False, gop=48), r._lossless_args()):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=320x180:r={rate}",
                        "-frames:v", "10", *args, "-r", str(rate), str(p)], check=True)
        data = p.read_bytes()
        at = data.index(b"mvhd") + 4
        assert data[at] == 0, "the short form"
        unit, length = struct.unpack(">II", data[at + 12:at + 20])
        assert Fraction(length, unit) == 10 / rate
        assert len([x for x in _pictures(p) if x]) == 10


def test_a_piece_out_of_place_fails(made):
    a, b, tile = made
    with pytest.raises(vc.VideoCheckFailed, match="picture 48 isn't the one"):
        _check(tile("f.mp4", [a, a, b, b]), [a, b, b, a])


def test_a_missing_picture_fails(made):
    a, b, tile = made
    with pytest.raises(vc.VideoCheckFailed, match="191 pictures instead of 192|evenly spaced|isn't the one"):
        _check(tile("f.mp4", [a, b, b, a], "-frames:v", "191"), [a, b, b, a])


def test_one_wrong_byte_fails(made):
    a, b, tile = made
    final = tile("f.mp4", [a, b, b, a])
    data = bytearray(final.read_bytes())
    data[len(data) // 2] ^= 0x10
    final.write_bytes(data)
    with pytest.raises(vc.VideoCheckFailed):
        _check(final, [a, b, b, a])


def test_wrong_colour_tags_fail(made):
    a, _b, tile = made
    other = tile("f.mp4", [a], "-bsf:v", "h264_metadata=matrix_coefficients=6")
    with pytest.raises(vc.VideoCheckFailed, match="colour tags"):
        _check(other, [a], frames=48)


def test_pictures_tagged_otherwise_than_the_file_fail(made, monkeypatch):
    """The file says BT.709 and its pictures don't. FFmpeg before 8.1 answers
    for the pictures in both places, later ones for the file in the first, so
    the first is told here: only the check of the pictures can find it."""
    a, _b, tile = made
    other = tile("f.mp4", [a], "-bsf:v", "h264_metadata=matrix_coefficients=6")
    monkeypatch.setattr(r, "probe_colour", lambda *args, **kw: vc.BT709)
    assert vc.picture_colour(a) == vc.BT709
    assert vc.picture_colour(other) == ("smpte170m", *vc.BT709[1:])
    with pytest.raises(vc.VideoCheckFailed, match="colour tags.*smpte170m"):
        _check(other, [a], frames=48)


def test_a_piece_that_does_not_decode_fails(made):
    """The copy is faithful, so only decoding shows it."""
    a, b, tile = made
    data = bytearray(b.read_bytes())
    at = data.index(b"mdat") + 1500
    data[at:at + 3000] = b"\xa5" * 3000
    b.write_bytes(data)
    with pytest.raises(vc.VideoCheckFailed):
        _check(tile("f.mp4", [a, b]), [a, b], frames=96)


def test_a_wrong_colour_in_one_part_is_found():
    """The mean over the picture would be off by less than 1."""
    right = [bytes([100] * 16 * 9 * 3)]
    wrong = [bytes([100] * (16 * 9 * 3 - 3) + [130, 100, 100])]
    assert vc.largest_area_difference(right, wrong) == 30


# ---------- how long a timer takes ----------


@pytest.mark.parametrize("hours,fps,side,grain,want", [
    (1, 30, 1080, False, "lossless"), (1, 30, 1080, True, "lossless"),
    (2, 30, 1080, True, "finished"),   # grain and a lossless source: 3.2 h of the 3.4 there are
    (4, 24, 1080, False, "finished"),
])
def test_a_timer_uses_the_best_source_that_ends_in_time(hours, fps, side, grain, want):
    if (hours, grain) == (2, True):
        hours = 2.2
    assert r.timer_source(hours * 3600, fps, side=side, grain=grain) == want


def test_a_4k_hour_with_a_timer_is_refused_before_it_starts():
    with pytest.raises(r.RenderTooLong, match=r"about 4\.6 hours.*Use 1080p"):
        r.timer_source(3600, 30, side=2160)
    assert r.timer_source(300, 30, side=2160) == "lossless"


def test_the_page_says_so(auth_client, monkeypatch):
    from app import models
    from app.db import SessionLocal
    from app.services import ambient

    from .test_ambient import SHORT

    monkeypatch.undo()
    sid = auth_client.post("/api/ambient", json={"config": {**SHORT, "timer": "countdown"},
                                                 "generate": True}).json()["id"]
    monkeypatch.setattr(ambient, "timer_source", lambda *a, **k: r.timer_source(3600, 30, side=2160))
    said = auth_client.post(f"/api/ambient/{sid}/render")
    assert said.status_code == 409 and "4.6 hours" in said.json()["detail"]
    with SessionLocal() as db:
        assert db.get(models.VideoProject, sid).status != "generating"


# ---------- uploads and thumbnails ----------


@pytest.mark.parametrize("stored,kept", [(5, True), (4, False), (None, True)])
def test_an_upload_of_the_wrong_size_is_dropped(tmp_path, monkeypatch, stored, kept):
    from app.services import alerts, s3

    f = tmp_path / "v.mp4"
    f.write_bytes(b"12345")
    calls: list[str] = []

    class Fake:
        def put_object(self, **k):
            calls.append("put")

        def head_object(self, **k):
            return {"ContentLength": stored} if stored is not None else {}

        def delete_object(self, **k):
            calls.append("delete")

    monkeypatch.setattr(s3, "_client_or_none", lambda: Fake())
    monkeypatch.setattr(alerts, "send", lambda key, *a, **k: calls.append(key))
    assert s3.mirror_to_s3(f, "video/mp4") is kept
    assert calls == (["put"] if kept else ["put", "delete", "s3-mirror-size"])
    assert f.read_bytes() == b"12345"  # the good file stays


def test_a_noisy_thumbnail_stays_small_enough_for_youtube(tmp_path):
    clip = _clip(tmp_path / "n.mp4", "color=gray:s=1080x1920:r=24:d=1.5,noise=alls=100:allf=t")
    r._make_thumbnail(clip, tmp_path / "t.jpg")
    assert 0 < (tmp_path / "t.jpg").stat().st_size < 2_000_000
