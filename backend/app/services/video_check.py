"""What an Ambient render measures and proves about its own picture.

Two kinds of answer, kept apart on purpose:
- facts (picture count, colour tags, damaged data, a piece that isn't the
  one that was made): VideoCheckFailed, the render fails;
- measures (steps at keyframes and joins, SSIM, colour by area, the sound's
  loop points): log lines, never a failure.

Pictures are counted and picked by their number, never by a time seek (two
seeks can land on the same picture and agree with themselves). Everything
streams through FFmpeg: a render worker has 1.5 GB of memory and no numpy.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Optional

STEP_FLOOR = 0.02  # grey levels: a frozen picture's median step is ~0
BT709 = ("bt709", "tv", "bt709", "bt709")  # as probe_colour names them


class VideoCheckFailed(RuntimeError):
    """The picture isn't what was made: the render must not be delivered."""


def _run(cmd: list[str], **kw) -> tuple[int, str]:
    from . import renderer  # it imports this module

    return renderer._run(cmd, **kw)


def key_pictures(path: Path) -> tuple[int, list[int]]:
    """(how many pictures, the numbers of the keyframes), nothing decoded."""
    rc, said = _run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts,flags",
                     "-of", "csv=p=0", str(path)])
    found = re.findall(r"^(-?\d+),(\S*)", said, re.M)
    if rc != 0 or not found:
        raise VideoCheckFailed(f"{path.name} can't be read: {said[-300:]}")
    ordered = sorted((int(pts), "K" in flags) for pts, flags in found)  # packets come in decode order
    return len(ordered), [i for i, (_, key) in enumerate(ordered) if key]


def _steps(source: list[str], frames: int, name: str) -> list[float]:
    """The mean change into each of the first `frames` pictures (0 for the
    first), in grey levels of a 320x180 copy. Any decode error, or fewer
    pictures than that, is a failure."""
    rc, said = _run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *source, "-an", "-vf",
                     "scale=320:180,format=gray,signalstats,"
                     "metadata=print:key=lavfi.signalstats.YDIF:file=-",
                     "-frames:v", str(frames), "-f", "null", "-"])
    steps = [float(x) for x in re.findall(r"signalstats\.YDIF=([\d.]+(?:e[-+]?\d+)?)", said)]
    odd = [x for x in said.splitlines() if x.strip() and not x.startswith(("frame:", "lavfi."))]
    if rc != 0 or odd or len(steps) < frames:
        raise VideoCheckFailed(f"{name} doesn't play cleanly ({len(steps)} of {frames} pictures): "
                               + " ".join(odd)[-300:])
    return steps[:frames]


@dataclass
class LoopSteps:
    """How much the picture changes into each keyframe of a loop (the first
    one is the loop's own wrap), in times its usual change."""

    frames: int
    median: float
    into: dict[int, float] = field(default_factory=dict)

    @property
    def wrap(self) -> float:
        return self.into.get(0, 0.0)

    @property
    def worst(self) -> float:
        return max(self.into.values(), default=0.0)

    def __str__(self) -> str:
        inside = [v for k, v in self.into.items() if k]
        return f"wrap {self.wrap:.2f}x" + (f", keyframes inside {max(inside):.2f}x" if inside else "")


def loop_steps(path: Path, *, slow: float = 1.0) -> LoopSteps:
    """`slow`: how much the clip was slowed. Its pictures are then shown more
    than once, and the usual change is taken over the share that moves (all
    of them at 1x), or the repeats would pull it to nothing."""
    n, keys = key_pictures(path)
    steps = _steps(["-stream_loop", "1", "-i", str(path)], n + 1, path.name)
    moves = sorted(steps[1:n], reverse=True)
    moves = moves[:max(1, round(len(moves) / max(1.0, slow)))]
    median = max(moves[len(moves) // 2], STEP_FLOOR) if moves else STEP_FLOOR
    return LoopSteps(n, median, {k: steps[k or n] / median for k in sorted({0, *keys})})


def ssim(a: Path, b: Path) -> Optional[float]:
    """Likeness of two videos of the same length, 1 = identical."""
    rc, said = _run(["ffmpeg", "-nostdin", "-i", str(a), "-i", str(b), "-lavfi", "[0:v][1:v]ssim", "-an",
                     "-f", "null", "-"])
    m = re.search(r"SSIM .*All:([\d.]+)", said)
    return float(m.group(1)) if rc == 0 and m else None


AREAS = (16, 9)


def area_colours(path: Path, pictures: list[int], *, vf: str = "null") -> list[bytes]:
    """The mean RGB of each of 16x9 areas in the given pictures, decoded by
    the video's own colour tag."""
    raw = path.with_name(f"ambient_{path.stem}_areas.raw")
    wanted = "+".join(f"eq(n\\,{n})" for n in sorted(set(pictures)))
    size = AREAS[0] * AREAS[1] * 3
    try:
        rc, said = _run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(path), "-an", "-vf",
                         f"select='{wanted}',{vf},scale={AREAS[0]}:{AREAS[1]}:flags=area,format=rgb24",
                         "-fps_mode", "passthrough", "-frames:v", str(len(set(pictures))), "-f", "rawvideo",
                         str(raw)])
        data = raw.read_bytes() if rc == 0 and raw.is_file() else b""
    finally:
        raw.unlink(missing_ok=True)
    if len(data) != size * len(set(pictures)):
        raise VideoCheckFailed(f"{path.name}: pictures {pictures} can't be read: {said[-300:]}")
    return [data[i:i + size] for i in range(0, len(data), size)]


def largest_area_difference(a: list[bytes], b: list[bytes]) -> int:
    """The largest difference of any one area in any one channel (0-255):
    an average over the whole picture hides a wrong colour in a part."""
    return max((abs(x - y) for p, q in zip(a, b, strict=True) for x, y in zip(p, q, strict=True)), default=0)


def sound_wrap(unit: Path) -> Optional[tuple[float, float]]:
    """(change of level across a bed's loop point, its usual change), in dB
    between stretches of 50 ms."""
    rc, said = _run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(unit), "-af",
                     "aresample=48000,asetnsamples=n=2400:p=0,astats=metadata=1:reset=1,"
                     "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-", "-f", "null", "-"])
    levels = [max(-90.0, float(x)) for x in re.findall(r"RMS_level=(-?[\d.]+|-inf)", said)]
    levels = levels[:-1]  # the last stretch is shorter
    if rc != 0 or len(levels) < 3:
        return None
    usual = sorted(abs(a - b) for a, b in zip(levels, levels[1:], strict=False))
    return abs(levels[0] - levels[-1]), usual[len(usual) // 2]


# ---------- the finished file ----------


def picture_colour(path: Path) -> tuple[str, ...]:
    """The first picture's own colour tags, in BT709's order. The file names
    them a second time, and from FFmpeg 8.1 ffprobe's stream entries are the
    file's: a player that goes by the picture would show other colours."""
    rc, said = _run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1", "-show_entries",
                     "frame=color_space,color_range,color_transfer,color_primaries", "-of", "default=nw=1",
                     str(path)])
    found = dict(re.findall(r"^(color_\w+)=(\S+)", said, re.M)) if rc == 0 else {}
    return tuple(found.get(k, "") for k in ("color_space", "color_range", "color_transfer", "color_primaries"))


def same_headers(pieces: list[Path]) -> None:
    """Raise VideoCheckFailed unless the pieces share one H.264 header (SPS
    and PPS). A video joined from them by copying names only the first
    piece's, and a player that reads just that would decode the others
    wrongly."""
    first = None
    for p in dict.fromkeys(pieces):
        rc, said = _run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_data_hash", "md5",
                         "-show_entries", "stream=extradata_hash", "-of", "csv=p=0", str(p)])
        header = said.strip().strip(",")
        if rc != 0 or not header:
            raise VideoCheckFailed(f"{p.name} has no readable video header: {said[-300:]}")
        if first is not None and header != first:
            raise VideoCheckFailed(f"{p.name} was encoded with a different video header, so it can't be joined")
        first = header


def _packets(path: Path, listing: Path) -> Iterator[tuple[int, str]]:
    """(decode time, hash) of each picture's data, without the headers a
    join may repeat. The listing goes to a file: hours of video make tens of
    megabytes of it."""
    rc, said = _run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(path), "-map", "0:v:0", "-c", "copy",
                     "-bsf:v", "h264_mp4toannexb,filter_units=remove_types=6-9", "-f", "framehash",
                     "-hash", "md5", str(listing)])
    if rc != 0:
        raise VideoCheckFailed(f"{path.name} can't be read: {said[-300:]}")
    with listing.open(encoding="ascii") as fh:
        for line in fh:
            if not line.startswith("#"):
                part = [x.strip() for x in line.split(",")]
                yield int(part[1]), part[5]


def _joins(pieces: list[Path]) -> list[list[Path]]:
    """Short runs of the pieces in which every pair of neighbours the video
    has comes up once."""
    runs, seen = [[pieces[0]]], set()
    for a, b in zip(pieces, pieces[1:], strict=False):
        if (a, b) in seen:
            continue
        seen.add((a, b))
        if runs[-1][-1] == a:
            runs[-1].append(b)
        else:
            runs.append([a, b])
    return runs


def check_delivered(final: Path, pieces: list[Path], *, frames: int, fps: float, copied: bool) -> list[str]:
    """Prove the finished file, or raise VideoCheckFailed: exactly `frames`
    pictures, evenly spaced, tagged BT.709; and, when the pieces were copied
    into it (`copied`), every picture's data is the piece's own, in order,
    and each piece and each join between two of them decodes cleanly.
    Decoding hours of it in full would show no more than that. A video that
    was encoded as a whole (a timer) has no pieces to compare: it is decoded
    around each kind of join. Returns log lines."""
    from . import renderer

    for tags in (renderer.probe_colour(final), picture_colour(final)):
        if tags != BT709:
            raise VideoCheckFailed(f"the finished video's colour tags are {tags}, not BT.709")
    listing = final.with_name("ambient_check.txt")
    try:
        data: dict[Path, list[str]] = {}
        lengths: dict[Path, int] = {}
        for p in dict.fromkeys(pieces):
            if copied:
                data[p] = [h for _, h in _packets(p, listing)]
                lengths[p] = len(data[p])
            else:
                lengths[p] = renderer._frame_count(p)
        made = (h for p in pieces for h in data[p]) if copied else None
        n, before, gap = 0, 0, 0
        for t, h in _packets(final, listing):
            if n == 1:
                gap = t - before
            elif n and abs((t - before) - gap) > max(1, gap // 100):
                raise VideoCheckFailed(f"the finished video isn't evenly spaced at picture {n}")
            if made is not None and h != next(made, None):
                raise VideoCheckFailed(f"the finished video's picture {n} isn't the one that was made")
            before = t
            n += 1
        if n != frames:
            raise VideoCheckFailed(f"the finished video has {n} pictures instead of {frames}")
        if copied:
            worst, runs = 0.0, _joins(pieces)
            for run in runs:
                listing.write_text("".join(f"file '{p.as_posix()}'\n" for p in run), encoding="utf-8")
                steps = _steps(["-f", "concat", "-safe", "0", "-i", str(listing)],
                               sum(lengths[p] for p in run), "the finished video")
                usual = max(sorted(steps[1:])[len(steps[1:]) // 2], STEP_FLOOR) if len(steps) > 1 else STEP_FLOOR
                at = 0
                for p in run[:-1]:
                    at += lengths[p]
                    worst = max(worst, steps[at] / usual)
            return [f"video check: {n} pictures, BT.709, every one as made; largest step at a join {worst:.2f}x"]
        starts, at = {}, 0
        for a, b in zip(pieces, pieces[1:], strict=False):
            at += lengths[a]
            starts.setdefault((a, b), at)
        for at in [0, *starts.values()]:
            # Only asks whether it decodes, so a seek by time is fine here.
            rc, said = _run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-ss", f"{max(0.0, at / fps - 0.5):.3f}",
                             "-i", str(final), "-map", "0:v:0", "-frames:v", str(max(1, round(fps))),
                             "-f", "null", "-"])
            if rc != 0 or said.strip():
                raise VideoCheckFailed(f"the finished video doesn't play cleanly near {at / fps:.1f} s: {said[-300:]}")
        return [f"video check: {n} pictures, BT.709, clean at {len(starts)} kinds of join"]
    finally:
        listing.unlink(missing_ok=True)
