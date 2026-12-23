"""Long loops are joined in parts, so memory doesn't grow with their clips.
The result must be the join made in one go: every frame, every dissolve."""
from __future__ import annotations

import subprocess

import pytest

from app.services import renderer as r

W, H = 320, 180


def _clips(tmp_path, n, rate=24, seconds=2.0):
    out = []
    for i in range(n):
        p = tmp_path / f"c{i}.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"testsrc2=s={W}x{H}:r={rate}:d={seconds},hue=h={i * 29},noise=alls=6:allf=t:all_seed={i}",
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12", "-pix_fmt", "yuv420p", str(p)],
                       check=True)
        out.append(p)
    return out


def _frames(args) -> list[str]:
    """A hash per frame."""
    p = subprocess.run(["ffmpeg", "-v", "error", *args, "-f", "framemd5", "-"], check=True, capture_output=True,
                       text=True)
    return [ln.rsplit(",", 1)[1].strip() for ln in p.stdout.splitlines() if not ln.startswith("#")]


def _graph_frames(clips, graph) -> list[str]:
    return _frames([x for c in clips for x in ("-i", str(c))] + ["-filter_complex", graph, "-map", "[out]"])


@pytest.fixture
def at_24():
    from fractions import Fraction

    token = r._RATE.set(Fraction(24))
    yield
    r._RATE.reset(token)


def test_the_parts_share_their_border_clips_and_never_grow():
    assert r.join_groups(1) == [(0, 0)] and r.join_groups(3) == [(0, 2)]
    assert r.join_groups(4) == [(0, 2), (2, 3)]
    assert r.join_groups(12) == [(0, 2), (2, 4), (4, 6), (6, 8), (8, 10), (10, 11)]
    for n in range(1, 40):
        g = r.join_groups(n)
        assert g[0][0] == 0 and g[-1][1] == n - 1 and all(a[1] == b[0] for a, b in zip(g, g[1:], strict=False))
        assert all(last - first < r.JOIN_GROUP for first, last in g)


@pytest.mark.parametrize("n, crossfade", [(4, 0.5), (12, 0.5), (5, 0.0)])
def test_every_frame_is_the_one_a_single_join_makes(tmp_path, at_24, n, crossfade):
    """Before encoding, the parts put end to end are the single join exactly."""
    clips = _clips(tmp_path, n)
    lengths = [2.0] * n
    whole = _graph_frames(clips, r.join_graph(lengths, crossfade=crossfade, width=W, height=H))
    parts: list[str] = []
    for first, last in r.join_groups(n):
        some = slice(first, last + 1)
        parts += _graph_frames(clips[some], r.join_graph(
            lengths[some], crossfade=crossfade, width=W, height=H,
            first_frame=r._frame_at(1.0) if first else 0, last_frame=r._frame_at(1.0) if last < n - 1 else None))
    assert len(whole) == round((2.0 * n - crossfade * (n - 1)) * 24)
    assert parts == whole


def test_the_spliced_file_plays_as_one(tmp_path, monkeypatch):
    clips = _clips(tmp_path, 7)
    seen: list[int] = []
    real = r._run

    def run(cmd, *a, **kw):
        if "-filter_complex" in cmd:
            seen.append(cmd.count("-i"))
        return real(cmd, *a, **kw)

    monkeypatch.setattr(r, "_run", run)
    out, length = r.join_segments(clips, tmp_path / "loop.mp4", aspect_ratio="16:9", crossfade=0.5)
    assert seen == [3, 3, 3]  # never more than three clips open
    want = round((2.0 * 7 - 0.5 * 6) * 24)
    # Every frame decodes, evenly spaced from 0, with none doubled or lost at the splices.
    times = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "frame=pts_time",
                            "-of", "csv=p=0", str(out)], capture_output=True, text=True, check=True).stdout.split()
    times = [float(t.strip(",")) for t in times]
    assert len(times) == want and length == pytest.approx(want / 24, abs=0.01)
    assert all(b - a == pytest.approx(1 / 24, abs=0.002) for a, b in zip(times, times[1:], strict=False))
    assert times[0] == 0
    assert sorted(p.name for p in tmp_path.glob("loop*")) == ["loop.mp4"]  # no parts left

    # As close to the unencoded join at the splices as anywhere else.
    monkeypatch.setattr(r, "JOIN_GROUP", 99)
    single, _ = r.join_segments(clips, tmp_path / "single.mp4", aspect_ratio="16:9", crossfade=0.5)
    log = subprocess.run(["ffmpeg", "-i", str(out), "-i", str(single), "-lavfi", "psnr=stats_file=-", "-f", "null",
                          "-"], capture_output=True, text=True).stdout
    psnr = [99.0 if "inf" in ln.split("psnr_y:")[1][:4] else float(ln.split("psnr_y:")[1].split()[0])
            for ln in log.splitlines() if "psnr_y:" in ln]
    assert len(psnr) == want and min(psnr) > 34


def test_a_failed_part_leaves_nothing_behind(tmp_path):
    clips = _clips(tmp_path, 5)
    (tmp_path / "shot_00_7_join3.mp4").write_bytes(b"x")  # a killed worker's
    clips[4].write_bytes(b"not a video")
    with pytest.raises(RuntimeError, match="join failed"):
        r.join_segments(clips, tmp_path / "loop.mp4", aspect_ratio="16:9", crossfade=0.5)
    assert [p.name for p in tmp_path.glob("*_join*")] == []
