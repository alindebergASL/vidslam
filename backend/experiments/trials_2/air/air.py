"""TRIAL. One still picture that is alive: rain, snow, mist, dust, fireflies or a wet window pane,
built on the lab's Look / Air / Master, so the lab's own plan, encode and splice take it as it is.

Differences from the lab's Air (light ADDED over the picture, tuned on three dark pictures):
  - the air is a mask that leads to a second picture, the VEIL (the picture itself, far out of focus
    and lifted). Rain over a dark wood is dark grey-blue, over a pale sky it is almost gone, as real
    rain is, and nothing can clip on a bright picture.
  - it is laid on the picture BEFORE the camera moves, so it can sit behind a window.
  - speeds are in pixels a second, not turns a loop: another loop length doesn't change the weather.
Every movement still comes back to exactly where it began after the loop.
"""
from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

import story_video_lab as lab
from PIL import Image, ImageChops, ImageDraw, ImageFilter
from story_video_lab import BT709_TAGS, FPS, H, MAP, THREADS, W, Light, Maps, Master

SMALL = (W // 4, H // 4)


# ---------- what the picture is ----------


@dataclass
class Seen:
    bright: float  # 0..255, the mean
    light: Optional[Light]  # a lamp, a flame, a lit window; None: no single light
    share: float  # how much of the picture is about as bright as its brightest place
    sunny: float = 0.0  # the share of bright, strongly coloured places: sunlit grass, a blue sky


def see(img: Image.Image) -> Seen:
    """find_light always answers; this says when there is no light to speak of:
    the bright part must be small (a sky is large) and stand out."""
    small = img.convert("L").resize((96, 54), Image.BOX).filter(ImageFilter.GaussianBlur(1.0))
    v = sorted(small.tobytes())
    peak, mid = v[-1], v[len(v) // 2]
    share = sum(1 for x in v if x > mid + 0.6 * (peak - mid)) / len(v)
    light = None
    if peak >= 120 and peak - mid >= 80 and share <= 0.06:
        light = lab.find_light(img)
    hsv = img.convert("RGB").resize((160, 90), Image.BOX).convert("HSV").tobytes()
    sunny = sum(1 for i in range(0, len(hsv), 3) if hsv[i + 2] > 150 and hsv[i + 1] > 90) / (160 * 90)
    return Seen(sum(v) / len(v), light, share, sunny)


def veil(img: Image.Image, kind: str) -> Image.Image:
    """What the air is made of in this picture's own light."""
    small = img.resize((W // 20, H // 20), Image.BOX).filter(ImageFilter.GaussianBlur(5))
    grey = small.convert("L").convert("RGB")
    small = Image.blend(small, grey, {"rain": 0.45, "snow": 0.7, "mist": 0.3, "pane": 0.3}.get(kind, 0.3))
    power = {"rain": 0.40, "snow": 0.22, "mist": 0.62, "pane": 0.45}.get(kind, 0.5)
    drop = {"rain": 0.14, "snow": 0.30}.get(kind, 0.0)  # against a pale sky rain and snow are darker than it

    def level(v: int) -> int:
        u = 255 * (v / 255) ** power
        pale = min(1.0, max(0.0, (v - 150) / 50))
        return int(u * (1 - pale) + v * (1 - drop) * pale + 0.5) if drop else int(u + 0.5)

    return small.point(level).resize((W, H), Image.BICUBIC)


# ---------- the air ----------


class Rain:
    """Sheets of drops at a few depths. All drops of a sheet fall alike, so a
    sheet is drawn once and slid: a lattice that repeats after (lean, tall)
    comes back to itself after a whole number of those steps."""

    #        drops, long, thick, px/s at full size, how much veil
    SHEETS = ((2600, 34, 1.0, 620, 0.42), (900, 62, 1.3, 980, 0.50), (110, 130, 2.3, 1650, 0.36))

    def __init__(self, frames: int, *, amount: float = 1.0, size: float = 1.0, lean: float = 0.07, seed: int = 1) -> None:
        self.frames = frames
        rng = random.Random(seed)
        self.sheets = []
        for count, long_, thick, speed, level in self.SHEETS:
            long_, thick, speed = long_ * size, max(0.9, thick * size), speed * size
            way = speed * frames / FPS
            steps = max(1, round(way / 1500))
            tall = round(way / steps)
            shift = round(lean * tall)
            big = 2
            cw, ch = W + abs(shift), H + tall
            im = Image.new("L", (cw * big, ch * big))
            d = ImageDraw.Draw(im)
            n = int(count * amount / size * tall / 1500)
            for _ in range(n):
                x, y = rng.uniform(0, W), rng.uniform(0, tall)
                lv = 255 * level * rng.uniform(0.45, 1.0)
                ln = long_ * rng.uniform(0.7, 1.3)
                wide = max(1, round(thick * big * rng.uniform(0.8, 1.25)))
                for a in (-1, 0, 1):
                    for b in (-1, 0, 1, 2):
                        px, py = x + a * W + b * shift, y + b * tall
                        if not (-150 < px < cw + 150 and -ln < py < ch + ln):
                            continue
                        for k, f in enumerate((0.35, 0.8, 1.0, 0.7)):  # thin tail, bright body
                            y0, y1 = py + ln * k / 4, py + ln * (k + 1) / 4
                            d.line((px * big + lean * (y0 - py) * big, y0 * big, px * big + lean * (y1 - py) * big, y1 * big),
                                   fill=int(lv * f), width=wide)
            im = im.resize((cw, ch), Image.BOX)
            if thick > 1.8:
                im = im.filter(ImageFilter.GaussianBlur(0.8))
            self.sheets.append((im, steps, tall, shift))

    def frame(self, n: int) -> Image.Image:
        return _slide(self.sheets, n / self.frames)


def _slide(sheets: list, at: float) -> Image.Image:
    """The sheets of drops or flakes at `at` (0..1) of the loop, added up."""
    out = None
    for im, steps, tall, shift in sheets:
        u = (steps * at) % 1.0
        # the sheet slides down and sideways: the crop goes the other way
        x0, y0 = round(shift * (1 - u) if shift > 0 else -shift * u), round(tall * (1 - u))
        part = im.crop((x0, y0, x0 + W, y0 + H))
        out = part if out is None else ImageChops.add(out, part)
    return out


class Mist:
    """Soft patches that drift one way for ever. Three copies, each at another
    point of its way, each gone while it jumps back: sin² weights a third of
    a turn apart always add up to the same, also in contrast, so there is
    neither a seam nor a pulse."""

    size = SMALL

    def __init__(self, frames: int, *, amount: float = 1.0, seconds: float = 24.0, speed: float = 13.0, top: float = 0.42, seed: int = 5) -> None:
        self.frames = frames
        w, h = SMALL
        self.way = speed * seconds / (W / w)  # px of the small picture
        self.maps = []
        for k in range(3):
            self.maps.append(_noise((w + int(self.way) + 4, h), 150, 60, seed + k))
        column = Image.new("L", (1, h))
        for y in range(h):
            v = (y + 0.5) / h
            up = min(1.0, max(0.0, (v - top) / 0.24))
            column.putpixel((0, y), int(255 * up * up * (3 - 2 * up) * (1 - 0.55 * max(0.0, (v - 0.75) / 0.25))))
        self.column = column.resize((w, h))
        self.lut = [int(min(1.0, max(0.0, (v - 84) / 130)) ** 1.15 * 255 * min(0.85, 0.75 * amount)) for v in range(256)]

    def frame(self, n: int) -> Image.Image:
        w, h = SMALL
        parts, weights = [], []
        for k, m in enumerate(self.maps):
            u = (n / self.frames + k / 3) % 1.0
            parts.append(m.transform((w, h), Image.AFFINE, (1, 0, self.way * (1 - u), 0, 1, 0), Image.BILINEAR))
            weights.append(math.sin(math.pi * u) ** 2 / 1.5)
        a = Image.blend(parts[0], parts[1], weights[1] / max(1e-9, weights[0] + weights[1]))
        out = Image.blend(a, parts[2], weights[2])
        return ImageChops.multiply(out.point(self.lut), self.column)


def _noise(size: tuple[int, int], cell_x: float, cell_y: float, seed: int) -> Image.Image:
    """Cloud noise around 128 from a seeded source (effect_noise has no seed)."""
    rng = random.Random(seed)
    out, weight = None, 1.0
    for o in range(4):
        gw, gh = int(size[0] / cell_x * 2**o) + 3, int(size[1] / cell_y * 2**o) + 3
        small = Image.frombytes("L", (gw, gh), bytes(min(255, max(0, int(rng.gauss(128, 62)))) for _ in range(gw * gh)))
        layer = small.resize(size, Image.BICUBIC)
        out = layer if out is None else Image.blend(out, layer, weight / (1 + weight))
        weight *= 0.5
    return out


class Specks(lab.Air):
    """The lab's snow, dust and fireflies, with speeds per second and only
    where they can be seen (dust: in the light; fireflies: off the sky)."""

    def __init__(self, kind: str, frames: int, light: Light, *, amount: float = 1.0, seconds: float = 24.0, seed: int = 1) -> None:
        super().__init__(kind, frames, light, seed=seed, amount=amount * (1.5 if kind == "fireflies" else 0.9))
        self.seconds = seconds
        self.sheets = []
        if kind == "snow":  # the far flakes fall alike, a few hundred to a sheet: free
            rng = random.Random(seed + 7)
            for px, lean, r, level in ((2, 0.10, 1.5, 0.5), (2, -0.06, 1.9, 0.6), (3, 0.03, 2.4, 0.66)):
                way = px * frames
                steps = max(1, round(way / 1500))
                tall = round(way / steps)
                shift = round(lean * tall)
                im = Image.new("L", (W + abs(shift), H + tall))
                for _ in range(int(300 * amount * tall / H)):
                    x, y, rr, lv = rng.uniform(0, W), rng.uniform(0, tall), r * rng.uniform(0.8, 1.3), level * rng.uniform(0.4, 1)
                    for a in (-1, 0, 1):
                        for b in (-1, 0, 1, 2):
                            px_, py_ = x + a * W + b * shift, y + b * tall
                            if -20 < px_ < im.width + 20 and -20 < py_ < im.height + 20:
                                self._put(im, px_, py_, rr, lv)
                self.sheets.append((im, steps, tall, shift))

    def frame(self, n: int) -> Image.Image:
        if self.kind != "snow":
            im = super().frame(n)
            return im.point(lambda v: min(255, int(v * 1.7))) if self.kind == "dust" else im
        im = _slide(self.sheets, n / self.frames)
        u = n / self.frames
        t = 2 * math.pi * u
        for p in self.p:
            z = p["z"]
            depth = 0 if z < 0.55 else 1 if z < 0.88 else 2
            falls = max(1, round((62, 98, 150)[depth] * self.seconds / (H + 60)))  # px/s, a whole number of falls
            y = (p["y"] + falls * u) % 1.0
            k = p["k"] * max(1, round(self.seconds / 14))
            x = (p["x"] + (0.006, 0.010, 0.016)[depth] * (math.sin(k * t + p["a"]) + 0.5 * math.sin((k + 1) * t + p["b"]))) % 1.0
            self._put(im, x * (W + 60) - 30, y * (H + 60) - 30, (2.4, 3.8, 6.5)[depth] + 1.5 * p["s"], (0.75, 0.72, 0.42)[depth])
        return im


class Pane:
    """Drops that run down the glass we look through: a light lower rim and a
    dark upper one. The standing beads are in the still (wet())."""

    size = (W, 2 * H)  # the light half over the dark half

    def __init__(self, frames: int, *, amount: float = 1.0, seconds: float = 24.0, seed: int = 3) -> None:
        self.frames, self.seconds = frames, seconds
        rng = random.Random(seed)
        self.drops = []
        for _ in range(int(13 * amount)):
            r = rng.uniform(4.5, 9.0)
            self.drops.append(dict(x=rng.uniform(0.03, 0.97) * W, y0=rng.uniform(-0.05, 0.5) * H, at=rng.random(), r=r,
                                   life=min(0.9, rng.uniform(9, 17) / seconds), a=rng.uniform(0, 6.28), b=rng.uniform(0, 6.28)))
        self.sprites = {}

    def _sprite(self, r: float) -> tuple[Image.Image, Image.Image]:
        r = round(r * 2) / 2
        if r not in self.sprites:
            self.sprites[r] = _bead(r)
        return self.sprites[r]

    def frame(self, n: int) -> Image.Image:
        im = Image.new("L", (W, 2 * H))
        d = ImageDraw.Draw(im)
        for p in self.drops:
            u = ((n / self.frames - p["at"]) % 1.0) / p["life"]
            if u >= 1:
                continue
            grow = min(1.0, u / 0.14)

            def at(v: float) -> tuple[float, float]:
                s = max(0.0, (v - 0.14) / 0.86)
                s = s + 0.045 * math.sin(3 * 2 * math.pi * s + p["a"]) - 0.045 * math.sin(p["a"])  # runs, waits, runs
                return p["x"] + 7 * math.sin(3.1 * s + p["b"]) + 3 * math.sin(11 * s + p["a"]), p["y0"] + (H * 1.06 - p["y0"]) * max(0.0, s) ** 1.5

            x, y = at(u)
            for k in range(14):  # the wet track it leaves
                a, b = at(max(0.0, u - 0.012 * k)), at(max(0.0, u - 0.012 * (k + 1)))
                if a[1] - b[1] > 0.4:
                    d.line((*a, *b), fill=int(58 * (1 - k / 14)), width=max(1, round(p["r"] * 0.5)))
            hi, lo = self._sprite(p["r"] * (0.4 + 0.6 * grow))
            c = hi.size[0] // 2
            if y - c < H:
                for src, dy in ((hi, 0), (lo, H)):
                    top = int(y) - c + dy
                    im.paste(255, (int(x) - c, top), src)
                if y + c > H:  # nothing of a light rim in the dark half
                    im.paste(0, (int(x) - c, H, int(x) + c + 1, min(2 * H, int(y) + c + 2)))
        return im


def _bead(r: float) -> tuple[Image.Image, Image.Image]:
    """(light, dark) masks of one drop, drawn four times as large."""
    k, c = 4, int(r * 1.3) + 2
    s = (2 * c + 1) * k
    m = s / 2
    hi, lo = Image.new("L", (s, s)), Image.new("L", (s, s))
    box = (m - r * k * 0.92, m - r * k * 1.1, m + r * k * 0.92, m + r * k * 1.1)
    ImageDraw.Draw(lo).ellipse(box, fill=135)
    ImageDraw.Draw(hi).ellipse((box[0] + r * k * 0.18, m - r * k * 0.05, box[2] - r * k * 0.18, box[3] - r * k * 0.12), fill=200)
    ImageDraw.Draw(hi).ellipse((m - r * k * 0.5, m - r * k * 0.75, m - r * k * 0.2, m - r * k * 0.45), fill=235)
    inside = Image.new("L", (s, s))
    ImageDraw.Draw(inside).ellipse(box, fill=255)
    hi = ImageChops.multiply(hi.filter(ImageFilter.GaussianBlur(r * k * 0.16)), inside)
    lo = lo.filter(ImageFilter.GaussianBlur(k * 0.5))
    return hi.resize((2 * c + 1,) * 2, Image.BOX), lo.resize((2 * c + 1,) * 2, Image.BOX)


def wet(img: Image.Image, *, amount: float = 1.0, soft: float = 1.6, seed: int = 9) -> Image.Image:
    """The picture through a pane with standing drops: each shows the scene
    upside down and small, as a real one does."""
    rng = random.Random(seed)
    far = img.filter(ImageFilter.GaussianBlur(soft))
    lit = veil(img, "pane")
    out = far.copy()
    for _ in range(int(950 * amount)):
        r = min(11.0, 1.6 * math.exp(rng.gauss(0.25, 0.55)))
        x, y = rng.uniform(0, W), rng.uniform(0, H)
        hi, lo = _bead(r)
        s = hi.size[0]
        x0, y0 = int(x) - s // 2, int(y) - s // 2
        reach = max(8, int(r * 7))
        cx, cy = min(W - reach, max(reach, int(x))), min(H - reach, max(reach, int(y)))
        scene = img.crop((cx - reach, cy - reach, cx + reach, cy + reach)).resize((s, s), Image.BOX).transpose(Image.ROTATE_180)
        body = lo.point(lambda v: min(255, int(v * 1.75)))
        out.paste(scene, (x0, y0), body)
        rim = ImageChops.multiply(lo, Image.linear_gradient("L").resize((s, s)).transpose(Image.FLIP_TOP_BOTTOM))
        out.paste((0, 0, 0), (x0, y0), rim)
        spot = lit.getpixel((min(W - 1, max(0, int(x))), min(H - 1, max(0, int(y)))))
        out.paste(tuple(spot), (x0, y0), hi.point(lambda v: int(v * 0.55)))
    return out


# ---------- where it may be ----------


def behind(img: Image.Image, panes: list[list[tuple[float, float]]], *, bars: bool = True) -> Image.Image:
    """Where the outdoors shows: the marked window (corners 0..1). With `bars`
    the dark bars inside the marked box are left out, when the box clearly has
    a dark and a light part (Otsu's split)."""
    m = Image.new("L", (W, H))
    for p in panes:
        ImageDraw.Draw(m).polygon([(x * W, y * H) for x, y in p], fill=255)
    if bars:
        g = img.convert("L").filter(ImageFilter.GaussianBlur(2))
        cut, apart = _split(g.histogram(m))
        if apart > 45:
            m = ImageChops.multiply(m, g.point(lambda v: min(255, max(0, int((v - cut * 0.75) * 255 / max(1, cut * 0.35))))))
    return m.filter(ImageFilter.GaussianBlur(1.5))


def _split(hist: list[int]) -> tuple[int, float]:
    total, best = sum(hist), (0.0, 128, 0.0)
    whole = sum(i * n for i, n in enumerate(hist))
    n0 = s0 = 0
    for i in range(255):
        n0 += hist[i]
        s0 += i * hist[i]
        n1 = total - n0
        if not n0 or not n1:
            continue
        a, b = s0 / n0, (whole - s0) / n1
        v = n0 * n1 * (b - a) ** 2
        if v > best[0]:
            best = (v, i, b - a)
    return best[1], best[2]


# ---------- the master ----------


@dataclass
class Look(lab.Look):
    """air: none | rain | snow | mist | dust | fireflies | pane"""

    panes: Optional[list] = None  # the window the air is behind
    bars: bool = False  # leave out dark bars inside the marked window
    haze: float = 0.0  # how much the veil lies over everything the air is in front of
    size: float = 1.0  # of the rain's drops (a small far window: 0.5)
    depth: float = 0.0  # the picture is left as it is
    lamp: bool = False  # a flame that may flicker a little


def make_air(look: Look, frames: int, light: Optional[Light]):  # noqa: ANN201
    s = frames / FPS
    if look.air == "rain":
        return Rain(frames, amount=look.amount, size=look.size)
    if look.air == "mist":
        return Mist(frames, amount=look.amount, seconds=s)
    if look.air == "pane":
        return Pane(frames, amount=look.amount, seconds=s)
    if look.air in ("snow", "dust", "fireflies"):
        return Specks(look.air, frames, light or Light(0.5, 0.5, 0.5), amount=look.amount, seconds=s)
    return None


def make_master(look: Look, out: Path, *, phases: int, gop: int) -> Master:
    """lab.make_master with the veil in place of added light."""
    began = time.monotonic()
    out.mkdir(parents=True, exist_ok=True)
    frames = phases * gop
    img = Image.open(look.picture).convert("RGB")
    if img.size != (W, H):
        raise ValueError("fit the picture first (story_compose.fit_picture)")
    seen = see(img)
    light = look.light or seen.light
    maps = Maps(Image.new("L", MAP), Image.new("L", MAP))
    if look.lamp and light:
        maps = lab.light_up(img, light, 0.0)[1]
    still, goal = img, veil(img, look.air)
    if look.air == "pane":
        still = wet(img, amount=look.amount)
    elif look.air == "fireflies":
        goal = Image.new("RGB", (W, H), (240, 255, 120))
    elif look.air == "dust":
        goal = Image.new("RGB", (W, H), tuple(int(255 * c) for c in (1.0, 0.86, 0.66)))
    still.save(out / "still.png", compress_level=1)
    goal.save(out / "veil.png", compress_level=1)
    clean = f"format=gbrp16,nlmeans=s={look.clean}:p=5:r=11,format=rgb48," if look.clean else ""
    yuv = f"scale={W}:{H}:out_color_matrix=bt709:out_range=tv,format=yuv420p,loop=-1:1:0,settb=1/{FPS},setpts=N"
    inputs = ["-framerate", str(FPS), "-i", str(out / "still.png")]
    move = lab.sway_filter(frames, look.sway)
    air, feed = make_air(look, frames, light), None
    if air is None:
        graph = f"[0:v]{clean}{yuv},{move}[v]"
    else:
        size = getattr(air, "size", (W, H))
        place = behind(img, look.panes, bars=look.bars) if look.panes else None
        thin = [int(255 * look.haze + v * (1 - look.haze)) for v in range(256)] if look.haze else None

        def feed_() -> Iterator[bytes]:
            for n in range(frames):
                im = air.frame(n)
                if thin:
                    im = im.point(thin)
                if place is not None:
                    im = ImageChops.multiply(im, place if im.size == place.size else place.resize(im.size))
                yield im.tobytes()

        feed = feed_()
        inputs += ["-framerate", str(FPS), "-i", str(out / "veil.png"), "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{size[0]}x{size[1]}", "-r",
                   str(FPS), "-i", "-"]

        def mask(src: str, name: str) -> str:
            up = f"scale={W}:{H}:flags=bilinear," if size[0] != W else ""
            return (f"{src}{up}split=2[y{name}][c{name}];[c{name}]scale={W // 2}:{H // 2}:flags=area,split=2[u{name}][v{name}];"
                    f"[y{name}][u{name}][v{name}]mergeplanes=0x001020:yuv420p[{name}];")

        graph = f"[0:v]{clean}{yuv}[s];[1:v]{yuv}[g];"
        if look.air == "pane":
            graph += (f"[2:v]settb=1/{FPS},setpts=N,split=2[p][q];" + mask(f"[p]crop={W}:{H}:0:0,", "hi") + mask(f"[q]crop={W}:{H}:0:{H},", "lo")
                      + f"color=black:s={W}x{H}:r={FPS},format=yuv420p,trim=end_frame=1,loop=-1:1:0,settb=1/{FPS},setpts=N[b];"
                      + f"[s][b][lo]maskedmerge[d];[d][g][hi]maskedmerge,{move}[v]")
        else:
            graph += mask(f"[2:v]settb=1/{FPS},setpts=N,", "m") + f"[s][g][m]maskedmerge,{move}[v]"
    lab.ff([*inputs, "-filter_complex", graph, "-map", "[v]", "-frames:v", str(frames), "-c:v", "libx264", "-preset", "ultrafast", "-crf", "6",
            "-pix_fmt", "yuv420p", *BT709_TAGS, "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0", "-threads", str(THREADS), "-f",
            "segment", "-segment_frames", ",".join(str(gop * k) for k in range(1, phases)) or str(frames), "-reset_timestamps", "1",
            str(out / "loop_%03d.mkv")], feed=feed)
    m = Master(look, [out / f"loop_{k:03d}.mkv" for k in range(phases)], maps, light or Light(0.5, 0.5, 0.4))
    missing = [p for p in m.loop if not p.exists()]
    if missing:
        raise RuntimeError(f"master cut wrongly: {missing[:3]}")
    m.seconds = time.monotonic() - began
    return m
