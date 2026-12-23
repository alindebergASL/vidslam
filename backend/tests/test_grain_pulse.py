"""Grain pulse: a loop that steps into one of its keyframes (its own wrap
included) far more than it usually changes is encoded again with grain kept;
others keep the standard (smaller) encode."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.services import renderer as r
from app.services import video_check as vc


def _clip(path: Path, src: str, *args: str) -> Path:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", src, "-c:v", "libx264", "-crf", "12",
                    "-preset", "veryfast", "-pix_fmt", "yuv420p", *args, str(path)], check=True)
    return path


def test_the_wrap_is_measured(tmp_path):
    # Still picture whose last 5 frames are brighter: every repeat jumps.
    jump = _clip(tmp_path / "jump.mp4",
                 "color=c=gray:s=320x180:r=30:d=2,geq=lum='if(gte(N,55),140,100)':cb=128:cr=128")
    assert vc.loop_steps(jump).wrap > 50
    # Steady motion that wraps onto itself (a 2 s period): no jump.
    smooth = _clip(tmp_path / "smooth.mp4",
                   "nullsrc=s=320x180:r=30:d=2,geq=lum='128+60*sin(2*PI*(X/W+T/2))':cb=128:cr=128")
    assert vc.loop_steps(smooth).worst < 3


def test_a_step_into_a_keyframe_inside_the_loop_is_measured(tmp_path):
    """The old check read only the wrap: a keyframe 250 pictures in could
    step 3.7x and nothing saw it."""
    clip = _clip(tmp_path / "c.mp4",
                 "color=c=gray:s=320x180:r=30:d=2,geq=lum='100+mod(N,2)+20*between(N,30,59)*(60-N)/30':cb=128:cr=128",
                 "-g", "30", "-sc_threshold", "0")
    steps = vc.loop_steps(clip)
    assert sorted(steps.into) == [0, 30] and steps.frames == 60
    assert steps.wrap < 3 < steps.into[30] == steps.worst
    assert "keyframes inside" in str(steps)


def test_a_slowed_clips_repeats_dont_inflate_the_step(tmp_path):
    """At 2x slower every picture is shown twice: half the steps are 0."""
    clip = _clip(tmp_path / "c.mp4", "testsrc2=s=320x180:r=15:d=4,fps=30", "-g", "999")
    assert vc.loop_steps(clip, slow=2.0).median > 10 * vc.STEP_FLOOR
    assert vc.loop_steps(clip, slow=2.0).wrap < 3


def test_a_damaged_loop_is_never_passed(tmp_path):
    """It used to read 0.0x and count as fine."""
    clip = _clip(tmp_path / "c.mp4", "testsrc2=s=320x180:r=30:d=2")
    data = bytearray(clip.read_bytes())
    at = data.index(b"mdat") + len(data) // 3
    data[at:at + 3000] = bytes(3000)
    clip.write_bytes(data)
    with pytest.raises(vc.VideoCheckFailed):
        vc.loop_steps(clip)


def _build(tmp_path, monkeypatch, worst: list[float], *, width=320, height=180):
    clip = _clip(tmp_path / "c.mp4", "testsrc2=s=320x180:r=30:d=2")
    encodes: list[list[str]] = []
    real, it = r._run, iter(worst)

    def spy(cmd, *a, **k):
        if cmd[0] == "ffmpeg" and "-crf" in cmd:
            encodes.append(list(cmd))
        return real(cmd, *a, **k)

    monkeypatch.setattr(r, "_run", spy)
    monkeypatch.setattr(vc, "loop_steps", lambda p, slow=1.0: vc.LoopSteps(60, 1.0, {0: next(it)}))
    logs: list[str] = []
    loop = r._build_loop(clip, tmp_path, width=width, height=height, slow_factor=1.0, extra_vf="",
                         crossfade=0.3, logs=logs)
    return encodes, logs, loop


def test_no_pulse_keeps_the_standard_encode(tmp_path, monkeypatch):
    encodes, logs, loop = _build(tmp_path, monkeypatch, [1.2])
    assert len(encodes) == 1 and not loop.grain
    assert any("1.20x" in x and "kept standard" in x for x in logs)


def test_a_pulse_is_encoded_again_with_grain_kept_from_the_lossless_copy(tmp_path, monkeypatch):
    encodes, logs, loop = _build(tmp_path, monkeypatch, [16.0, 4.4])
    assert loop.grain and len(encodes) == 2
    assert [c[c.index("-i") + 1] for c in encodes] == [str(loop.master)] * 2
    assert "grain" in encodes[1] and "grain" not in encodes[0]
    # Still over 3x: that's when to try, not a mark to pass.
    assert any("16.00x" in x and "4.40x" in x and "grain kept" in x for x in logs)
    assert loop.path.exists() and not list(tmp_path.glob("*_grain*"))
    assert not (tmp_path / "ambient_norm.mp4").exists()


@pytest.mark.parametrize("side,crf", [(1080, "16"), (720, "21"), (2160, "21")])
def test_the_grain_quality_follows_the_size(side, crf):
    args = r._video_args(side, grain=True, gop=100)
    assert args[args.index("-crf") + 1] == crf and args[args.index("-tune") + 1] == "grain"


def test_a_grain_encode_that_does_not_help_is_dropped(tmp_path, monkeypatch):
    """A jump that is the clip's own seam, not the encoder: the smaller
    standard encode stays."""
    encodes, logs, loop = _build(tmp_path, monkeypatch, [7.0, 6.8])
    assert not loop.grain and len(encodes) == 2
    assert any("did not help" in x for x in logs)
    assert loop.path.exists() and not list(tmp_path.glob("*_grain*"))


def test_the_checks_survive_a_long_render_log(tmp_path, monkeypatch):
    """They are kept at the head of the stored log even when the tile/mux
    output fills the 8000-character tail."""
    clip = _clip(tmp_path / "c.mp4", "testsrc2=s=320x180:r=30:d=2")
    real = r._tile_and_mux
    monkeypatch.setattr(r, "_tile_and_mux", lambda *a, **k: real(*a, **k) + "\n" + "x" * 20000)
    res = r.compose_ambient(r.AmbientRenderInputs(project_id=1, out_dir=tmp_path / "out", clip_path=clip,
                                                  total_seconds=4, fade_seconds=0, crossfade_seconds=0.3))
    assert "grain check" in res.log and "video check: 120 pictures" in res.log
