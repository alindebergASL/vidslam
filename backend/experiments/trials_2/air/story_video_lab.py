"""SPIKE, not production code: a picture for a finished audio story.

The idea that makes an hour cheap: the video is a list of short closed
groups of pictures (GOPs, `gop` seconds each), and every one is described by
a Recipe: which picture, which moment of its loop, how bright the light is
at its start and end, how far the night has dimmed, which words are on it.
Equal recipes are the same pixels, so each is encoded once and copied
wherever it is needed. The light can then follow the narration for 90
minutes while only a few minutes of pictures are ever encoded:

    masters    per picture: one near-lossless loop with the light high, and
               a small map of where that light falls
    plan       the story's timeline -> one Recipe per GOP
    encode     every distinct Recipe once. Light, dimming and dissolves are one
               small grey mask per frame, drawn here (240x135) and laid
               over the loop by `maskedmerge`, FFmpeg's cheapest filter
    splice     the GOPs' own bytes one after the other, then a stream copy
               under the story's m4a

Everything unusual (chapter dissolves, title cards, words on screen, dimming,
fades, the dark ending) is only a different Recipe: it costs its own length.
"""
from __future__ import annotations

import bisect
import math
import random
import re
import resource
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageStat

from app.services.renderer import BT709_TAGS, TAG_709

W, H, FPS = 1920, 1080, 30
THREADS = 2
SERIF = "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf"
SERIF_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"


def ff(args: list[str], *, feed: Optional[Iterator[bytes]] = None) -> str:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-nostdin" if feed is None else "-stats_period", *([] if feed is None else ["60"]),
           "-v", "warning", "-filter_threads", str(THREADS), "-filter_complex_threads", str(THREADS), *args]
    if feed is None:
        p = subprocess.run(cmd, capture_output=True, text=True)
        rc, said = p.returncode, p.stderr
    else:
        q = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            for b in feed:
                q.stdin.write(b)
            q.stdin.close()
        except BrokenPipeError:
            pass
        said = q.stderr.read().decode(errors="replace")
        rc = q.wait()
    if rc != 0:
        raise RuntimeError(said[-1500:])
    return said


# ---------- the light in a picture ----------


@dataclass
class Light:
    x: float  # 0..1 of the frame
    y: float
    r: float  # of the frame's width
    tint: tuple[float, float, float] = (1.0, 0.82, 0.6)


def find_light(img: Image.Image) -> Light:
    """The warm light a story picture nearly always has (a window, a candle,
    a lantern): the brightest warm spot; with none, the brightest spot."""
    small = img.convert("RGB").resize((96, 54), Image.BOX).filter(ImageFilter.GaussianBlur(1.2))
    px = small.load()

    def score(x: int, y: int) -> float:
        r, g, b = px[x, y]
        return 0.3 * r + 0.6 * g + 0.1 * b + 2.2 * max(0, r - b)

    best = max(((x, y) for y in range(54) for x in range(96)), key=lambda p: score(*p))
    r, g, b = px[best]
    warm = r - b > 25
    return Light((best[0] + 0.5) / 96, (best[1] + 0.5) / 54, 0.42, (1.0, 0.80, 0.56) if warm else (0.86, 0.93, 1.0))


MAP = (W // 8, H // 8)


@dataclass
class Maps:
    """Small pictures (MAP) of one look's light."""

    falls: Image.Image  # where the light falls: 255 at the light, 0 far off
    core: Image.Image  # what shines itself (the flame, the window)


def light_up(img: Image.Image, light: Light, depth: float = 1.0) -> tuple[Image.Image, Maps]:
    """The picture with its light high, and its maps. The light multiplies
    the picture's own colours, so it falls on things instead of fogging
    them, with a soft shoulder: clipped colours turn green when dimmed."""
    w, h = img.size
    r = int(light.r * w)
    rad = Image.radial_gradient("L").point(lambda v: int(255 * max(0.0, 1 - v / 178) ** 1.5)).resize((2 * r, 2 * r), Image.BICUBIC)
    falls = Image.new("L", (w, h))
    falls.paste(rad, (int(light.x * w) - r, int(light.y * h) - r))
    img = img.convert("RGB")

    def lift(v: int, g: float) -> int:
        u = v / 255
        return min(255, int(255 * (u + (g - 1) * u * (1 - u) ** 1.5) + 0.5))

    lit = Image.merge("RGB", [c.point(lambda v, g=1 + 0.85 * depth * t: lift(v, g)) for c, t in zip(img.split(), light.tint)])
    near = falls.point(lambda v: min(255, int(v * 1.6))).resize(MAP, Image.BICUBIC)
    core = img.convert("L").resize(MAP, Image.BOX).point(lambda v: min(255, max(0, int((v - 120) * 2.6)))).filter(ImageFilter.GaussianBlur(1.2))
    return Image.composite(lit, img, falls), Maps(falls.resize(MAP, Image.BICUBIC), ImageChops.multiply(core, near))


def shade(maps: Maps, w: float, d: float, depth: float, move: tuple[float, float] = (0.0, 0.0)) -> Image.Image:
    """How much of the picture shows (255: all): light `w` 0..1, night `d`
    1..0. The night closes in from the edges and leaves the light for last;
    what shines itself keeps most of its brightness when the light is low."""
    lut = []
    for v in range(256):
        f = v / 255
        lut.append(int(255 * (1 - depth * (1 - w) * (0.10 + 0.52 * f)) * (d ** (1 + 2.6 * (1 - f)) if d > 0 else 0.0) + 0.5))
    glow = round(255 * (0.82 + 0.18 * w) * d**0.8) if d > 0 else 0
    im = Image.composite(Image.new("L", MAP, glow), maps.falls.point(lut), maps.core)
    if move != (0.0, 0.0):  # the light stays on its lamp when the camera moves
        im = im.transform(MAP, Image.AFFINE, (1, 0, -move[0] * MAP[0] / W, 0, 1, -move[1] * MAP[1] / H), Image.BILINEAR,
                          fillcolor=im.getpixel((0, 0)))
    return im


# ---------- things in the air (periodic, so the loop has no seam) ----------


class Air:
    """Frames of light on black, `kind`: none | dust | snow | fireflies
    | stars. Every movement makes a whole number of turns in the loop."""

    TINT = {"dust": (1.0, 0.80, 0.55), "snow": (0.85, 0.92, 1.0), "fireflies": (0.95, 1.0, 0.45), "stars": (0.9, 0.95, 1.0)}

    def __init__(self, kind: str, frames: int, light: Light, seed: int = 1, amount: float = 1.0) -> None:
        self.kind, self.frames, self.light = kind, frames, light
        rng = random.Random(seed)
        n = int({"dust": 70, "snow": 230, "fireflies": 16, "stars": 40}.get(kind, 0) * amount)
        self.p = [dict(x=rng.random(), y=rng.random(), z=rng.random(), a=rng.uniform(0, 6.283), b=rng.uniform(0, 6.283),
                       k=rng.choice((1, 1, 2)), m=rng.choice((1, 2, 3)), s=rng.random()) for _ in range(n)]
        self.sprites: dict[tuple, Image.Image] = {}

    def _dot(self, r: float, fx: int, fy: int) -> Image.Image:
        """A soft dot, drawn at a quarter-pixel position so slow ones glide."""
        r = round(r * 2) / 2
        key = (r, fx, fy)
        if key not in self.sprites:
            c = int(r * 3) + 2
            size = 2 * c + 1
            sp = Image.new("L", (size, size))
            for y in range(size):
                for x in range(size):
                    d2 = (x - c - fx / 4) ** 2 + (y - c - fy / 4) ** 2
                    sp.putpixel((x, y), int(255 * math.exp(-d2 / (2 * (0.62 * r) ** 2))))
            self.sprites[key] = sp
        return self.sprites[key]

    def _put(self, im: Image.Image, x: float, y: float, r: float, level: float) -> None:
        if level < 0.012:
            return
        ix, iy = math.floor(x * 4 + 0.5), math.floor(y * 4 + 0.5)
        sp = self._dot(r, ix % 4, iy % 4)
        c = sp.size[0] // 2
        k = round(level * 64) / 64
        key = (id(sp), k)
        if key not in self.sprites:
            self.sprites[key] = sp.point(lambda v: int(v * k))
        im.paste(255, (ix // 4 - c, iy // 4 - c), self.sprites[key])

    def frame(self, n: int) -> Image.Image:
        im = Image.new("L", (W, H))
        u = n / self.frames
        t = 2 * math.pi * u
        for p in self.p:
            z = p["z"]
            if self.kind == "dust":
                x = p["x"] + 0.045 * math.sin(p["k"] * t + p["a"]) + 0.02 * math.sin(2 * t + p["b"])
                y = p["y"] + 0.05 * math.sin(t + p["b"]) + 0.012 * math.cos(3 * t + p["a"])
                d = math.hypot((x - self.light.x), (y - self.light.y) * H / W) / (self.light.r * 0.9)
                lit = max(0.0, 1 - d) ** 1.3
                tw = 0.6 + 0.4 * math.sin(p["m"] * t + p["b"])
                self._put(im, x * W, y * H, 1.5 + 5.5 * z**3, (0.55 - 0.3 * z) * lit * tw)
            elif self.kind == "snow":
                falls = 1 + int(z * 2.99)  # nearer flakes are larger and faster
                y = (p["y"] + falls * u) % 1.0
                x = (p["x"] + 0.02 * (1 + z) * math.sin(p["k"] * t + p["a"])) % 1.0
                self._put(im, x * (W + 60) - 30, y * (H + 60) - 30, (1.0, 1.5, 2.5)[falls - 1] + p["s"], (0.35, 0.45, 0.4)[falls - 1])
            elif self.kind == "fireflies":
                x = p["x"] + 0.05 * math.sin(t + p["a"]) + 0.025 * math.sin(2 * t + p["b"])
                y = 0.5 + 0.38 * p["y"] + 0.04 * math.sin(t + p["b"]) + 0.02 * math.sin(3 * t + p["a"])
                on = max(0.0, math.sin(p["m"] * t + p["a"])) ** 2
                self._put(im, x * W, y * H, 7 + 5 * z, 0.16 * on)
                self._put(im, x * W, y * H, 1.5 + 1.5 * z, 0.95 * on)
            elif self.kind == "stars":
                on = 0.35 + 0.65 * max(0.0, math.sin((p["m"] + 1) * t + p["a"])) ** 2
                self._put(im, p["x"] * W, p["y"] ** 1.4 * 0.42 * H, 1.0 + z, 0.6 * on * (1 - p["y"]) ** 0.5)
        return im

    def bytes(self) -> Iterator[bytes]:
        for n in range(self.frames):
            yield self.frame(n).tobytes()


# ---------- masters ----------


@dataclass
class Look:
    """One picture of the story and how it moves."""

    name: str
    picture: Path
    air: str = "none"
    amount: float = 1.0
    sway: float = 1.0  # 0: a locked camera
    light: Optional[Light] = None
    depth: float = 1.0  # how much the light changes
    clean: float = 4.0  # denoise the still (0: as it is)


FAR, NEAR, ZOOM, EDGE_Y = 7.0, 26.0, 22.0, 6.0  # pixels


def _reach(amount: float) -> tuple[float, float, float]:
    """(AIR TRIAL, the one change to this copy) a negative amount slides top and bottom alike: upright things
    (a window frame, a photo's own edge) stay upright, where the ground-plane move leans them by up to a degree."""
    if amount < 0:
        return FLAT * -amount, FLAT * -amount, ZOOM * -amount
    return FAR * amount, NEAR * amount, ZOOM * amount


FLAT = 15.0


def sway_filter(frames: int, amount: float) -> str:
    """A slow move over a ground plane: the bottom of the frame (near) slides
    further than the top (far), and the picture leans in and out. Corners are
    moved by `perspective`, which interpolates at 1/256 pixel; the app's
    zoompan drift steps by half pixels."""
    if amount == 0:
        return "null"
    s, c = f"sin(2*PI*on/{frames})", f"(1-cos(2*PI*on/{frames}))/2"
    far, near, zoom = _reach(amount)
    mx, my, zy = near + 4, EDGE_Y, zoom * H / W
    return (f"perspective=x0='{mx}+{far}*{s}+{zoom}*{c}':y0='{my}+{zy}*{c}':x1='W-{mx}+{far}*{s}-{zoom}*{c}':y1='{my}+{zy}*{c}'"
            f":x2='{mx}+{near}*{s}+{zoom}*{c}':y2='H-{my}-{zy}*{c}':x3='W-{mx}+{near}*{s}-{zoom}*{c}':y3='H-{my}-{zy}*{c}'"
            ":interpolation=cubic:sense=source:eval=frame")


def sway_shift(n: int, frames: int, amount: float, at: Light) -> tuple[float, float]:
    """How far sway_filter has moved the light at picture `n`, in pixels."""
    if amount == 0:
        return 0.0, 0.0
    far, near, zoom = _reach(amount)
    s, c = math.sin(2 * math.pi * n / frames), (1 - math.cos(2 * math.pi * n / frames)) / 2
    my = EDGE_Y + zoom * H / W * c
    v = (at.y * H - my) / (H - 2 * my)
    side, slide = near + 4 + zoom * c, (far + (near - far) * v) * s
    u = (at.x * W - side - slide) / (W - 2 * side)
    return (u - at.x) * W, (v - at.y) * H


@dataclass
class Master:
    look: Look
    loop: list[Path]  # the light high, one file per phase
    maps: Maps
    light: Light
    seconds: float = 0.0  # what it took


def make_master(look: Look, out: Path, *, phases: int, gop: int) -> Master:
    """The loop of a look, cut at every GOP."""
    began = time.monotonic()
    out.mkdir(parents=True, exist_ok=True)
    frames = phases * gop
    img = Image.open(look.picture).convert("RGB")
    img = img.resize((W, H), Image.LANCZOS)
    light = look.light or find_light(img)
    high, maps = light_up(img, light, look.depth)
    high.save(out / "high.png")
    inputs = ["-framerate", str(FPS), "-i", str(out / "high.png")]
    # Grain that moves with the camera costs most of the bits and pulses at
    # every keyframe: taken out of the still once (1-2 s).
    clean = f"format=gbrp16,nlmeans=s={look.clean}:p=5:r=11,format=rgb48," if look.clean else ""
    still = (f"{clean}scale={W}:{H}:out_color_matrix=bt709:out_range=tv,format=yuv420p,loop=-1:1:0,settb=1/{FPS},setpts=N,"
             f"{sway_filter(frames, look.sway)}")
    air = Air(look.air, frames, light, amount=look.amount)
    feed, graph = None, f"[0:v]{still}[v]"
    if look.air != "none":
        inputs += ["-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-"]
        r, g, b = Air.TINT[look.air]
        ky = 0.2126 * r + 0.7152 * g + 0.0722 * b
        ku, kv = (b - ky) / 1.8556 * 0.88, (r - ky) / 1.5748 * 0.88
        graph = (f"[0:v]{still}[h];[1:v]split=2[y][c];[y]lut=c0='val*{ky * 0.86:.4f}'[y];"
                 f"[c]scale={W // 2}:{H // 2}:flags=area,split=2[u][v];[u]lut=c0='128+val*{ku:.4f}'[u];[v]lut=c0='128+val*{kv:.4f}'[v];"
                 "[y][u][v]mergeplanes=0x001020:yuv420p[a];"
                 "[h][a]blend=c0_mode=addition:c1_mode=grainmerge:c2_mode=grainmerge:shortest=1[v]")
        feed = air.bytes()
    ff([*inputs, "-filter_complex", graph, "-map", "[v]", "-frames:v", str(frames), "-c:v", "libx264", "-preset", "ultrafast", "-crf", "6",
        "-pix_fmt", "yuv420p", *BT709_TAGS, "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0", "-threads", str(THREADS), "-f",
        "segment", "-segment_frames", ",".join(str(gop * k) for k in range(1, phases)) or str(frames), "-reset_timestamps", "1",
        str(out / "loop_%03d.mkv")], feed=feed)
    m = Master(look, [out / f"loop_{k:03d}.mkv" for k in range(phases)], maps, light)
    missing = [p for p in m.loop if not p.exists()]
    if missing:
        raise RuntimeError(f"master cut wrongly: {missing[:3]}")
    m.seconds = time.monotonic() - began
    return m


# ---------- the plan ----------


@dataclass(frozen=True)
class Recipe:
    """One GOP. Two equal recipes are the same pictures."""

    look: int
    phase: int
    light: tuple[float, float]  # at its start and end, 0..1
    dim: tuple[float, float] = (1.0, 1.0)
    to: Optional[int] = None  # the look it dissolves to
    cross: tuple[float, float] = (0.0, 0.0)
    words: int = -1  # the GOP's number when words are on it (never shared)


@dataclass
class Words:
    start: float
    end: float
    text: str
    kind: str = "line"  # line | title | small
    speaker: str = ""
    colour: str = "&HE6EEF2&"


def loudness(audio: Path, step: float) -> list[float]:
    """RMS level (dB) of the story in every `step` seconds."""
    rate = 8000
    said = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(audio), "-af",
                           f"aresample={rate},pan=mono|c0=0.5*c0+0.5*c1,highpass=f=120,asetnsamples=n={int(rate * step)}:p=1,"
                           "astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=RMS_level,"
                           "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-", "-f", "null", "-"], capture_output=True, text=True)
    if said.returncode:
        raise RuntimeError(said.stderr[-500:])
    return [max(-90.0, float(x)) if x not in ("-inf", "nan") else -90.0
            for x in re.findall(r"RMS_level=(\S+)", said.stdout)]


def light_path(levels_db: list[float], gop_s: float, step: float, gops: int, steps: int) -> list[float]:
    """The light at every GOP boundary: high while somebody speaks, low in
    the silences, in `steps` levels, one step at a time (so few recipes)."""
    ranked = sorted(x for x in levels_db if x > -60) or [-60.0]
    loud, quiet = ranked[int(0.8 * (len(ranked) - 1))], ranked[int(0.1 * (len(ranked) - 1))]
    if loud - quiet < 8:
        quiet = loud - 8
    out, at = [], 0
    for g in range(gops + 1):
        a, b = int((g - 0.5) * gop_s / step), int((g + 0.5) * gop_s / step)
        win = levels_db[max(0, a):max(1, b)] or [quiet]
        want = min(1.0, max(0.0, (sum(win) / len(win) - quiet) / (loud - quiet)))
        goal = round(want * (steps - 1))
        at += max(-1, min(1, goal - at))
        out.append(at / (steps - 1))
    return out


@dataclass
class Night:
    """How the picture ends the day. Times in seconds from the start."""

    fade_in: float = 2.0
    dim_from: Optional[float] = None
    dim_to_at: Optional[float] = None
    dim_level: float = 0.35
    dim_steps: int = 6
    dark_at: Optional[float] = None  # the screen goes dark from here
    dark_level: float = 0.0
    dark_seconds: float = 20.0
    breathe_until: Optional[float] = None  # the light holds still after this


def dim_path(night: Night, gop_s: float, gops: int, total: float) -> list[float]:
    """Brightness at every GOP boundary. The slow dimming goes down in a few
    one-GOP ramps with long holds between them: only the ramps are new."""
    out = []
    for g in range(gops + 1):
        t, d = g * gop_s, 1.0
        if night.dim_from is not None and night.dim_to_at:
            u = min(1.0, max(0.0, (t - night.dim_from) / max(1e-6, night.dim_to_at - night.dim_from)))
            d = night.dim_level ** (math.floor(u * night.dim_steps + 1e-9) / night.dim_steps)
        if night.dark_at is not None and t > night.dark_at:
            u = min(1.0, (t - night.dark_at) / night.dark_seconds)
            d = d + (night.dark_level - d) * u * u * (3 - 2 * u)
        if t < night.fade_in:
            d *= t / night.fade_in
        out.append(round(d, 4))
    return out


def make_plan(*, total: float, chapters: Sequence[tuple[float, int]], light: list[float], dims: list[float], words: Sequence[Words],
              phases: int, gop: int, dissolve: float = 4.0, still_after: Optional[float] = None) -> list[Recipe]:
    """`chapters`: (start, look). A change of look dissolves over `dissolve`
    seconds, centred on the chapter's real start."""
    g_s = gop / FPS
    gops = math.ceil(total / g_s - 1e-6)
    starts = [c[0] for c in chapters]
    half = max(1, round(dissolve / g_s / 2))
    changes = {}
    for (_, a), (at, b) in zip(chapters, chapters[1:]):
        if a != b:
            mid = round(at / g_s)
            for k in range(2 * half):
                changes[mid - half + k] = (a, b, k / (2 * half), (k + 1) / (2 * half))
    busy = set()
    for w in words:
        busy.update(range(int(w.start / g_s), math.ceil(w.end / g_s)))
    plan = []
    for g in range(gops):
        look = chapters[max(0, bisect.bisect_right(starts, g * g_s + 1e-6) - 1)][1]
        li = (light[g], light[g + 1])
        if still_after is not None:
            hold = 0.5
            li = (hold if g * g_s >= still_after else li[0], hold if (g + 1) * g_s >= still_after else li[1])
        dim, phase = (dims[g], dims[g + 1]), g % phases
        if dim == (0.0, 0.0) and g not in busy:
            plan.append(Recipe(0, 0, (0.0, 0.0), (0.0, 0.0)))
            continue
        a, b, x0, x1 = changes.get(g, (look, None, 0.0, 0.0))
        plan.append(Recipe(a, phase, li, dim, b, (x0, x1), g if g in busy else -1))
    return plan


def plan_summary(plan: list[Recipe], gop: int) -> dict:
    uniq = set(plan)
    return {"gops": len(plan), "distinct": len(uniq), "video_s": len(plan) * gop / FPS, "encoded_s": len(uniq) * gop / FPS}


# ---------- words ----------


def _ts(t: float) -> str:
    cs = max(0, int(round(t * 100)))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _plain(text: str) -> str:
    return re.sub(r"[{}\\]", "", text).replace("\n", " ")


def _appearing(w: Words) -> str:
    """The line with its words coming up one after the other, about when
    they are said (by their length: takes carry no word times)."""
    parts = _plain(w.text).split()
    size = sum(len(p) + 1.5 for p in parts) or 1
    at, out = 0.0, []
    for p in parts:
        ms = int(max(0.0, (w.end - w.start - 0.6)) * 1000 * at / size)
        out.append(f"{{\\alpha&HFF&\\t({ms},{ms + 380},\\alpha&H18&)}}{p}")
        at += len(p) + 1.5
    return " ".join(out)


def write_words(path: Path, words: Sequence[Words], where: Callable[[float], float], spot: tuple[float, float]) -> Path:
    def style(name: str, size: int, bold: int, spacing: float, outline: float, shadow: float, italic: int = 0) -> str:
        return (f"Style: {name},DejaVu Serif,{size},&H00E6EEF2,&H000000FF,&H60000000,&H90000000,{bold},{italic},0,0,100,100,{spacing},0,1,"
                f"{outline},{shadow},5,120,120,90,1")

    lines = ["[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "ScaledBorderAndShadow: yes", "WrapStyle: 0", "",
             "[V4+ Styles]",
             "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
             "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
             style("title", 84, 0, 2, 0, 2), style("small", 30, 0, 10, 0, 1), style("line", 44, 0, 0.5, 1.2, 1.5), "",
             "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    x, y = spot[0] * W, spot[1] * H
    for w in words:
        a, b = _ts(where(w.start)), _ts(where(w.start) + w.end - w.start)
        if w.kind == "title":
            for st, dy, text in (("small", -78, w.speaker.upper()), ("title", 0, _plain(w.text))):
                if text:
                    lines.append(f"Dialogue: 0,{a},{b},{st},,0,0,0,,{{\\pos({x:.0f},{y + dy:.0f})\\fad(1300,1500)\\blur0.6}}{text}")
        else:
            lines.append(f"Dialogue: 0,{a},{b},line,,220,220,96,,{{\\an2\\fad(0,450)\\c{w.colour}\\blur0.5}}{_appearing(w)}")
            if w.speaker:
                lines.append(f"Dialogue: 0,{a},{b},small,,0,0,0,,{{\\an2\\pos({W / 2:.0f},{H - 250})\\fs24\\c{w.colour}\\fad(400,450)\\alpha&H50&}}"
                             f"{_plain(w.speaker).upper()}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def srt(words: Sequence[Words]) -> str:
    """The same lines as a subtitle file for YouTube's own captions: exact,
    free, and the viewer can turn them off."""
    def ts(t: float) -> str:
        ms = int(round(t * 1000))
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"

    rows = [w for w in words if w.kind == "line"]
    return "\n".join(f"{n}\n{ts(w.start)} --> {ts(w.end)}\n{(w.speaker + ': ') if w.speaker else ''}{w.text}\n" for n, w in enumerate(rows, 1))


# ---------- encode ----------


@dataclass
class Codec:
    crf: int = 22
    preset: str = "veryfast"
    extra: str = "no-mbtree=1:ipratio=1.1"
    dither: int = 0  # still noise over the finished frame, against banding

    def args(self, gop: int) -> list[str]:
        # No B-pictures: a GOP's bytes then carry no reordering, and any
        # GOP can follow any other as raw bytes.
        return ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", self.preset, "-crf", str(self.crf), *BT709_TAGS, "-g", str(gop),
                "-keyint_min", str(gop), "-sc_threshold", "0", "-bf", "0", "-flags", "+cgop", "-threads", str(THREADS), "-x264-params",
                "stitchable=1:aud=1" + (":" + self.extra if self.extra else "")]


def _flicker(u: float) -> float:
    """A candle's small unrest over the loop (u: 0..1), whole turns only."""
    t = 2 * math.pi * u
    return 0.035 * (math.sin(5 * t) + 0.7 * math.sin(11 * t + 1) + 0.5 * math.sin(23 * t + 2))


def _state(r: Recipe, n: int, gop: int, phases: int) -> tuple[float, float, float]:
    """(light, night, dissolve) for picture `n` of a GOP."""
    f = n / gop
    s = f * f * (3 - 2 * f)
    w = r.light[0] + (r.light[1] - r.light[0]) * s
    w = min(1.0, max(0.0, 0.06 + 0.88 * w + _flicker((r.phase + f) / phases)))
    return w, r.dim[0] + (r.dim[1] - r.dim[0]) * f, r.cross[0] + (r.cross[1] - r.cross[0]) * f


def encode(recipes: list[Recipe], masters: list[Master], out: Path, *, phases: int, gop: int, codec: Codec, words: Sequence[Words] = (),
           spot: tuple[float, float] = (0.5, 0.42)) -> dict[Recipe, bytes]:
    """Each recipe's GOP as H.264 bytes. Dissolves and GOPs with words run
    apart from the plain ones: each pays only for what it needs."""
    kinds: dict[tuple, list[Recipe]] = {}
    for r in recipes:
        kinds.setdefault((r.to is not None and r.words < 0, r.words >= 0), []).append(r)
    done: dict[Recipe, bytes] = {}
    for (two, text), rs in kinds.items():
        two = two or any(r.to is not None for r in rs)  # words stay in one piece
        rs.sort(key=lambda r: (r.words, r.look, r.light, r.dim, r.phase))
        done.update(_encode_batch(rs, masters, out, phases, gop, codec, two, words if text else (), spot))
    return done


def _mist(seed: int = 4) -> Image.Image:
    """Soft patches: where a dissolve comes through first."""
    n = Image.effect_noise((9, 6), 90).resize(MAP, Image.BICUBIC)
    lo, hi = n.getextrema()
    return n.point(lambda v: int(255 * (v - lo) / max(1, hi - lo)))


def _encode_batch(rs: list[Recipe], masters: list[Master], out: Path, phases: int, gop: int, codec: Codec, two: bool,
                  words: Sequence[Words], spot: tuple[float, float]) -> dict[Recipe, bytes]:
    out.mkdir(parents=True, exist_ok=True)
    args: list[str] = []
    for k in range(2 if two else 1):
        lst = out / f"in{k}.txt"
        picked = [masters[r.to if k and r.to is not None else r.look].loop[r.phase] for r in rs]
        lst.write_text("".join(f"file '{p.resolve().as_posix()}'\nduration {gop / FPS:.6f}\n" for p in picked))
        args += ["-threads", str(THREADS), "-f", "concat", "-safe", "0", "-i", str(lst)]
    mist = _mist() if two else None

    def masks() -> Iterator[bytes]:
        for r in rs:
            a = masters[r.look]
            for n in range(gop):
                w, d, x = _state(r, n, gop, phases)

                def show(m: Master, w: float = w, d: float = d, at: int = r.phase * gop + n) -> Image.Image:
                    k = m.look
                    return shade(m.maps, w, d, k.depth, sway_shift(at, phases * gop, k.sway, m.light))

                m = show(a)
                if two:
                    b = a if r.to is None else masters[r.to]
                    m = Image.blend(m, show(b), x)
                    # Comes through in patches, like mist: each place in its
                    # own 60% of the dissolve.
                    e = [0.0] * 256
                    for v in range(256):
                        u = min(1.0, max(0.0, (x - 0.4 * v / 255) / 0.6))
                        e[v] = int(255 * u * u * (3 - 2 * u) + 0.5)
                    both = Image.new("L", (MAP[0], 2 * MAP[1]))
                    both.paste(m, (0, 0))
                    both.paste(mist.point(e), (0, MAP[1]))
                    m = both
                yield m.tobytes()

    def mask(src: str, out_: str) -> str:
        return (f"{src}scale={W}:{H}:flags=bilinear,split=2[y{out_}][c{out_}];[c{out_}]scale={W // 2}:{H // 2}:flags=neighbor,split=2[u{out_}]"
                f"[v{out_}];[y{out_}][u{out_}][v{out_}]mergeplanes=0x001020:yuv420p[{out_}];")

    n = 2 if two else 1
    args += ["-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{MAP[0]}x{MAP[1] * n}", "-r", str(FPS), "-i", "-"]
    stamp = f"settb=1/{FPS},setpts=N"
    graph = "".join(f"[{k}:v]{stamp}[s{k}];" for k in range(n))
    if two:
        graph += (f"[2:v]{stamp},split=2[ma][mb];[ma]crop={MAP[0]}:{MAP[1]}:0:0[ka];[mb]crop={MAP[0]}:{MAP[1]}:0:{MAP[1]}[kx];"
                  + mask("[ka]", "k") + mask("[kx]", "x") + "[s0][s1][x]maskedmerge[p];")
    else:
        graph += mask(f"[1:v]{stamp},", "k") + "[s0]null[p];"
    graph += f"color=black:s={W}x{H}:r={FPS},format=yuv420p,trim=end_frame=1,loop=-1:1:0,{stamp}[z];[z][p][k]maskedmerge"
    if codec.dither:
        graph += f",noise=c0s={codec.dither}:c0f=u"
    if words:
        slot = {r.words: i for i, r in enumerate(rs)}
        mine = [w for w in words if int(w.start * FPS / gop) in slot]

        def where(t: float) -> float:
            g = int(t * FPS / gop)
            return slot[g] * gop / FPS + t - g * gop / FPS

        graph += f",ass={write_words(out / 'words.ass', mine, where, spot)}"
    graph += f",{TAG_709}[v]"
    dst = out / "batch.h264"
    ff([*args, "-filter_complex", graph, "-map", "[v]", "-frames:v", str(len(rs) * gop), *codec.args(gop), "-f", "h264", str(dst)],
       feed=masks())
    gops = split_gops(dst.read_bytes())
    dst.unlink()
    if len(gops) != len(rs) or any(n != gop for n, _ in gops):
        raise RuntimeError(f"{len(gops)} GOPs of {len(rs)}, {sorted({n for n, _ in gops})} pictures each")
    return {r: b for r, (_, b) in zip(rs, gops)}


_AUD = b"\x00\x00\x00\x01\x09"


def split_gops(data: bytes) -> list[tuple[int, bytes]]:
    """(pictures, bytes) of every GOP: a stream with access unit delimiters,
    cut in front of each picture that carries a new header (SPS)."""
    cuts, at = [], data.find(_AUD)
    while at >= 0:
        cuts.append(at)
        at = data.find(_AUD, at + 5)
    out: list[tuple[int, int, int]] = []
    for a, b in zip(cuts, [*cuts[1:], len(data)]):
        head = data[a + 6:a + 12]
        if b"\x00\x00\x01\x67" in head or b"\x00\x01\x67" in head:
            out.append((1, a, b))
        elif out:
            n, s, _ = out[-1]
            out[-1] = (n + 1, s, b)
    return [(n, data[a:b]) for n, a, b in out]


def splice(plan: list[Recipe], gops: dict[Recipe, bytes], audio: Optional[Path], total: float, dst: Path) -> Path:
    """The GOPs in order as one stream, copied under the story's sound."""
    args = ["-f", "h264", "-framerate", str(FPS), "-i", "-"]
    if audio:
        args += ["-i", str(audio), "-map", "0:v", "-map", "1:a", "-map_metadata", "1", "-map_chapters", "1"]
    # The raw stream reader rounds its own clock (7 ms late after 12 minutes).
    even = f"setts=ts=N*{1200000 // FPS}"
    ff([*args, "-c", "copy", "-bsf:v", even, "-t", f"{total:.3f}", "-video_track_timescale", "15360", "-movflags", "+faststart", str(dst)],
       feed=(gops[r] for r in plan))
    return dst


# ---------- the whole thing ----------


@dataclass
class Report:
    timings: dict[str, float] = field(default_factory=dict)
    summary: dict = field(default_factory=dict)
    size: int = 0


def render(*, audio: Path, total: float, looks: list[Look], chapters: Sequence[tuple[float, int]], words: Sequence[Words], night: Night,
           work: Path, dst: Path, loop_seconds: float = 24.0, gop_seconds: float = 1.0, light_steps: int = 3, dissolve: float = 4.0,
           codec: Codec = Codec(), spot: tuple[float, float] = (0.5, 0.42), breathe: bool = True) -> Report:
    gop = round(gop_seconds * FPS)
    phases = round(loop_seconds * FPS / gop)
    rep = Report()
    t0 = time.monotonic()
    masters = [make_master(k, work / f"m{i}_{k.name}", phases=phases, gop=gop) for i, k in enumerate(looks)]
    t1 = time.monotonic()
    gops = math.ceil(total * FPS / gop - 1e-6)
    path = (light_path(loudness(audio, 0.25), gop / FPS, 0.25, gops, light_steps) if breathe else [0.5] * (gops + 1))
    plan = make_plan(total=total, chapters=chapters, light=path, dims=dim_path(night, gop / FPS, gops, total), words=words, phases=phases,
                     gop=gop, dissolve=dissolve, still_after=night.breathe_until)
    t2 = time.monotonic()
    done = encode(list(dict.fromkeys(plan)), masters, work / "enc", phases=phases, gop=gop, codec=codec, words=words, spot=spot)
    t3 = time.monotonic()
    splice(plan, done, audio, total, dst)
    t4 = time.monotonic()
    rep.timings = {"masters": t1 - t0, "plan": t2 - t1, "encode": t3 - t2, "splice": t4 - t3, "all": t4 - t0}
    rep.summary, rep.size = plan_summary(plan, gop), dst.stat().st_size
    rep.summary["ffmpeg_peak_mb"] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024
    return rep


# ---------- cover, titles, prompts ----------


def calm_spot(img: Image.Image, box: tuple[float, float] = (0.44, 0.40), light: Optional[Light] = None) -> tuple[float, float]:
    """The centre (0..1) of the quietest, darkest place for words, off the
    picture's light."""
    g = img.convert("L").resize((160, 90), Image.BOX)
    edges = g.filter(ImageFilter.FIND_EDGES)
    bw, bh = int(160 * box[0]), int(90 * box[1])
    best = None
    for y in range(6, 90 - bh - 5, 4):
        for x in range(6, 160 - bw - 5, 4):
            area = (x, y, x + bw, y + bh)
            cost = 3 * ImageStat.Stat(edges.crop(area)).mean[0] + ImageStat.Stat(g.crop(area)).mean[0] + 0.05 * abs(y + bh / 2 - 45)
            if light:
                dx = max(0.0, abs(light.x * 160 - x - bw / 2) - bw / 2)
                dy = max(0.0, abs(light.y * 90 - y - bh / 2) - bh / 2)
                cost += 4 * max(0.0, 12 - math.hypot(dx, dy))
            if best is None or cost < best[0]:
                best = (cost, (x + bw / 2) / 160, (y + bh / 2) / 90)
    return best[1], best[2]


def cover(picture: Path, title: str, line: str, dst: Path, size: tuple[int, int] = (1280, 720)) -> Path:
    """A thumbnail from the story's own picture: the light up, large words
    in the calm part, readable when it is 200 pixels wide."""
    img = Image.open(picture).convert("RGB").resize(size, Image.LANCZOS)
    light = find_light(img)
    img, _ = light_up(img, light, 1.2)
    img = img.point(lambda v: min(255, int(255 * (v / 255) ** 0.7)))
    cx, cy = calm_spot(img, (0.44, 0.46), light)
    w, h = size
    pool = Image.radial_gradient("L").point(lambda v: int(150 * max(0.0, 1 - v / 178))).resize((int(w * 0.95), int(h * 1.05)))
    dark = Image.new("L", size)
    dark.paste(pool, (int(cx * w - pool.width / 2), int(cy * h - pool.height / 2)))
    img.paste((0, 0, 0), (0, 0), dark)
    d = ImageDraw.Draw(img)
    room, px = w * 0.44, 104
    while True:
        font, lines = ImageFont.truetype(SERIF_BOLD, px), []
        for word in title.split():
            if lines and font.getlength(f"{lines[-1]} {word}") <= room:
                lines[-1] += f" {word}"
            else:
                lines.append(word)
        if (len(lines) <= 3 and all(font.getlength(x) <= room for x in lines)) or px <= 40:
            break
        px -= 6
    step = int(px * 1.12)
    y = min(max(24.0, cy * h - step * len(lines) / 2 - 14), h - step * len(lines) - 78)
    for x in lines:
        d.text((cx * w + 3, y + step / 2 + 4), x, font=font, fill=(0, 0, 0), anchor="mm")
        d.text((cx * w, y + step / 2), x, font=font, fill=(250, 240, 220), anchor="mm")
        y += step
    if line:
        d.text((cx * w, y + 30), line, font=ImageFont.truetype(SERIF, 34), fill=(226, 206, 170), anchor="mm")
    img.save(dst, quality=92)
    return dst


def picture_prompts(doc, *, style: str = "painterly, cinematic, soft light, very dark night palette") -> list[str]:  # noqa: ANN001
    """One picture prompt per chapter from the parsed script (StoryDoc), with
    no model call: the chapter's title, the ambience it asks for and its
    first described line. No people: faces that change from picture to
    picture are what gives such videos away. The result still goes through
    the app's usual picture checks."""
    out = []
    for ch in doc.chapters:
        items = [i for i in doc.items if i.chapter == ch.index]
        beds = [b.prompt for b in doc.beds if b.chapter == ch.index and b.layer == "ambience" and b.prompt]
        first = next((i.spoken_text for i in items if i.kind == "speech" and i.speaker == "NARRATOR" and len(i.spoken_text.split()) > 5), "")
        title = re.sub(r"^chapter\s+\w+\s*[:.-]\s*", "", ch.title, flags=re.I)
        parts = [title, beds[0] if beds else "", first.rstrip(".")]
        out.append(". ".join(p for p in parts if p) + f". Wide empty scene, one warm light source, no people, no text, {style}, 16:9")
    return out
