"""Light that follows the voice, second try. Built on the lab (story_video_lab): masters, GOP splitting and splicing are its own.

What is different from the lab:
  lamps     lamps.find_lamps: several lamps, or none (then the picture is left alone, no mask at all)
  falls     only on what the lamps light (lamps.light_map); the rest of the picture does not change by one bit of mask
  strength  S = how much of the lamp's light (linear) goes away in a silence, 0..1; the lab's `depth` had no unit
  path      from the story's own voice events, not from the loudness of the mix (music and wind are loud too); silences
            shorter than `bridge` do not count; one eased move of `ramp` seconds, not one step per GOP
"""
from __future__ import annotations

import json
import math
import resource
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

import lamps as lampfinder
import story_video_lab as lab
from PIL import Image, ImageChops, ImageFilter

W, H, FPS, MAP = lab.W, lab.H, lab.FPS, lab.MAP


# ---------- the path ----------


@dataclass(frozen=True)
class Manner:
    bridge: float  # silences shorter than this do not count
    up: int  # seconds the light takes to rise
    down: int
    early: float = 0.5  # the rise is this part over when the voice starts


MANNERS = {"quick": Manner(1.5, 1, 1), "sentence": Manner(2.5, 2, 2), "slow": Manner(4.5, 3, 3), "passage": Manner(10.0, 6, 6)}


def phrases(voices: Sequence[tuple[float, float]], bridge: float) -> list[tuple[float, float]]:
    out: list[list[float]] = []
    for a, b in sorted(voices):
        if out and a - out[-1][1] < bridge:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def voice_path(voices: Sequence[tuple[float, float]], total: float, m: Manner, gop_s: float = 1.0) -> list[float]:
    """The place on the ramp (0 low, 1 high) at every GOP boundary. Inside a move it goes up evenly and `ease` bends the
    whole move, so the light never stops half way."""
    gops = math.ceil(total / gop_s - 1e-6)
    up, down = round(m.up / gop_s), round(m.down / gop_s)
    path = [0.0] * (gops + 1)
    rows = phrases(voices, m.bridge)
    marks = []
    for a, b in rows:
        g0 = round(a / gop_s - m.early * up)
        g1 = max(round(b / gop_s), g0 + up)
        if marks and g0 < marks[-1][1] + down:  # no room to go down and up again: stay
            marks[-1][1] = g1
        else:
            marks.append([g0, g1])
    for g0, g1 in marks:
        for g in range(gops + 1):
            path[g] = max(path[g], min(1.0, max(0.0, (g - g0) / up if g <= g1 else 1 - (g - g1) / down)))
    return [round(x, 4) for x in path]


def ease(u: float) -> float:
    return u * u * (3 - 2 * u)


# ---------- the light ----------


@dataclass
class Lit:
    falls: Image.Image  # MAP: the share of each place's light that is the lamps', times what it may lose


def relight(img: Image.Image, found: lampfinder.Found, strength: float) -> tuple[Image.Image, Optional[Lit]]:
    """(the picture with its lamps high, its map). High is a third of the strength above the picture as it was made, low
    two thirds under: its own look stays in the middle of the movement."""
    if not found or strength <= 0:
        return img, None
    small = lampfinder.light_map(img, found.lamps, MAP)
    # What shines itself is nearly white: it may not grey, so it changes a third as much.
    core = img.convert("L").resize(MAP, Image.BOX).point(lambda v: min(255, max(0, int((v - 150) * 3)))).filter(ImageFilter.GaussianBlur(1.2))
    small = ImageChops.multiply(small, core.point(lambda v: 255 - v * 2 // 3))
    k = (1 + strength / 3) ** (1 / 2.2) - 1

    def lift(v: int) -> int:
        u = v / 255
        return min(255, int(255 * (u + k * 1.3 * u * (1 - u) ** 0.5) + 0.5))

    lit = img.point([lift(v) for v in range(256)] * 3)
    return Image.composite(lit, img, small.resize(img.size, Image.BICUBIC)), Lit(small)


WARMER = 0.35  # a lamp turned down grows warmer, not grey: its colour goes down by this much of the exponent


def mask_frame(lit: Lit, strength: float, w: float, d: float) -> bytes:
    """Two small pictures one over the other: how much of the brightness shows (255 all), and how much of the colour."""
    g = [max(0.0, 1 - strength * (v / 255) * (1 - w)) ** (1 / 2.2) for v in range(256)]
    return lit.falls.point([int(255 * x * d + 0.5) for x in g]).tobytes() + lit.falls.point([int(255 * x**WARMER * d + 0.5) for x in g]).tobytes()


# ---------- encode: as lab._encode_batch for one look, with this mask ----------


def encode(rs: list[lab.Recipe], master: lab.Master, lit: Optional[Lit], strength: float, out: Path, phases: int, gop: int, codec: lab.Codec,
           flicker: float = 0.0, dither: bool = False) -> dict[lab.Recipe, bytes]:
    out.mkdir(parents=True, exist_ok=True)
    rs = sorted(rs, key=lambda r: (r.light, r.dim, r.phase))
    lst = out / "in.txt"
    lst.write_text("".join(f"file '{master.loop[r.phase].resolve().as_posix()}'\nduration {gop / FPS:.6f}\n" for r in rs))

    def masks():  # noqa: ANN202
        for r in rs:
            for n in range(gop):
                f = n / gop
                w = ease(r.light[0] + (r.light[1] - r.light[0]) * f)
                if flicker:
                    w = min(1.0, max(0.0, flicker + (1 - 2 * flicker) * w + flicker / 0.077 * lab._flicker((r.phase + f) / phases)))
                d = r.dim[0] + (r.dim[1] - r.dim[0]) * f
                yield mask_frame(lit, strength, w, d) if lit else Image.new("L", (MAP[0], 2 * MAP[1]), int(255 * d + 0.5)).tobytes()

    stamp = f"settb=1/{FPS},setpts=N"
    graph = f"[0:v]{stamp}[p];"
    if dither:  # merged in 10 bits, back to 8 with a still pattern: no contour can crawl
        graph += (f"[1:v]{stamp},format=gray10,split=2[a][b];[a]crop={MAP[0]}:{MAP[1]}:0:0,scale={W}:{H}:flags=bicubic[y];[b]crop={MAP[0]}:{MAP[1]}:0:{MAP[1]},scale={W // 2}:{H // 2}:flags=bilinear,split=2[u][v];"
                  f"[y][u][v]mergeplanes=0x001020:yuv420p10[k];color=black:s={W}x{H}:r={FPS},format=yuv420p10,trim=end_frame=1,loop=-1:1:0,{stamp}[z];"
                  f"[p]format=yuv420p10[q];[z][q][k]maskedmerge,scale=sws_dither=bayer,format=yuv420p,{lab.TAG_709}[v]")
    else:
        graph += (f"[1:v]{stamp},split=2[a][b];[a]crop={MAP[0]}:{MAP[1]}:0:0,scale={W}:{H}:flags=bilinear[y];[b]crop={MAP[0]}:{MAP[1]}:0:{MAP[1]},scale={W // 2}:{H // 2}:flags=bilinear,split=2[u][v];"
                  f"[y][u][v]mergeplanes=0x001020:yuv420p[k];color=black:s={W}x{H}:r={FPS},format=yuv420p,trim=end_frame=1,loop=-1:1:0,{stamp}[z];"
                  f"[z][p][k]maskedmerge,{lab.TAG_709}[v]")
    dst = out / "batch.h264"
    lab.ff(["-threads", "2", "-f", "concat", "-safe", "0", "-i", str(lst), "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{MAP[0]}x{2 * MAP[1]}", "-r", str(FPS),
            "-i", "-", "-filter_complex", graph, "-map", "[v]", "-frames:v", str(len(rs) * gop), *codec.args(gop), "-f", "h264", str(dst)], feed=masks())
    gops = lab.split_gops(dst.read_bytes())
    dst.unlink()
    if len(gops) != len(rs) or any(n != gop for n, _ in gops):
        raise RuntimeError(f"{len(gops)} GOPs of {len(rs)}")
    return {r: b for r, (_, b) in zip(rs, gops)}


def cpu() -> float:
    a, b = resource.getrusage(resource.RUSAGE_CHILDREN), resource.getrusage(resource.RUSAGE_SELF)
    return a.ru_utime + a.ru_stime + b.ru_utime + b.ru_stime


def render(picture: Path, path: list[float], total: float, audio: Optional[Path], dst: Path, work: Path, *, strength: float, loop_seconds: int = 16,
           sway: float = 0.6, air: str = "none", codec: lab.Codec = lab.Codec(), flicker: float = 0.0, dither: bool = False, fades: bool = True,
           clean: float = 4.0) -> dict:
    gop = FPS
    c0, t0 = cpu(), time.monotonic()
    img = Image.open(picture).convert("RGB").resize((W, H), Image.LANCZOS)
    found = lampfinder.find_lamps(img)
    high, lit = relight(img, found, strength)
    work.mkdir(parents=True, exist_ok=True)
    high.save(work / "lit.png")
    at = lab.Light(found.lamps[0].x, found.lamps[0].y, found.lamps[0].r) if found else lab.Light(0.5, 0.5, 0.4)
    look = lab.Look("one", work / "lit.png", air, sway=sway, light=at, depth=0.0, clean=clean)
    still = sway == 0 and air == "none"
    phases = 1 if still and not flicker else loop_seconds
    master = lab.make_master(look, work / "m", phases=phases, gop=gop)
    c1 = cpu()
    gops = math.ceil(total)
    dims = lab.dim_path(lab.Night(fade_in=2.0, dark_at=total - 3.0, dark_seconds=3.0), 1.0, gops, total) if fades else [1.0] * (gops + 1)
    light = path if lit else [1.0] * (gops + 1)
    plan = [lab.Recipe(0, g % phases, (light[g], light[g + 1]), (dims[g], dims[g + 1])) for g in range(gops)]
    todo = list(dict.fromkeys(plan))
    done = encode(todo, master, lit, strength, work / "enc", phases, gop, codec, flicker, dither)
    c2 = cpu()
    lab.splice(plan, done, audio, total, dst)
    for p in master.loop:
        p.unlink()
    return {"dst": dst.name, "lamps": len(found.lamps), "why": found.why, "S": strength, "gops": gops, "distinct": len(todo), "phases": phases,
            "cpu_master": round(c1 - c0, 1), "cpu_encode": round(c2 - c1, 1), "cpu_per_gop": round((c2 - c1) / len(todo), 2), "wall": round(time.monotonic() - t0, 1),
            "MB": round(dst.stat().st_size / 1e6, 2), "kbit_s": round(dst.stat().st_size * 8 / total / 1000),
            "child_peak_mb": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024}
