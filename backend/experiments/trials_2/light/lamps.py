"""Where a picture's own lamps are, or "no light here, leave the picture alone". Pillow only (the app has no numpy).

A lamp is not "the brightest warm spot" (the lab's find_light always answers). It is a small, very bright, warm or
near-white patch in a dark picture WHOSE SURROUNDINGS ARE LIT BY IT: brighter and warmer close by than further off. A face, a
white wall, a plate, the moon and a day sky each fail at least one of those.

    lamps.py PICTURE...      prints the answers
"""
from __future__ import annotations

import math
import statistics
import sys
import time
from dataclasses import dataclass, field

from PIL import Image, ImageChops, ImageDraw, ImageFilter

GW, GH = 192, 108
LIN = [((v / 255) / 12.92 if v <= 10 else (((v / 255) + 0.055) / 1.055) ** 2.4) for v in range(256)]


@dataclass
class Lamp:
    x: float  # 0..1 of the frame
    y: float
    r: float  # how far its light reaches, of the frame's width
    size: float  # its own area, of the frame
    peak: float  # 0..1, relative luminance
    halo: float  # light close by / light further off


@dataclass
class Found:
    lamps: list[Lamp] = field(default_factory=list)
    why: str = ""  # the reason when there is none
    seen: list[str] = field(default_factory=list)  # the candidates turned down

    def __bool__(self) -> bool:
        return bool(self.lamps)


MAX_DARK = 0.070  # median luminance of a picture in which a lamp can do anything
MAX_MEAN = 0.16
PEAK = 0.62  # a lamp's brightest 10 px
DIM_PEAK = 0.24  # or this, in a darkly painted picture, when everything else says lamp more clearly
CORE = 0.45  # of its peak: what belongs to it
MAX_SIZE = 0.030  # of the frame
MIN_HALO = 1.6
MIN_CELLS = 5  # of 192x108
NEXT = [(a, b) for a in range(-3, 4) for b in range(-3, 4) if a or b]  # flames and panes with a small gap are one
MAX_FAR = 0.045  # luminance away from the lamp
CLUTTER = 5.0  # bright area in the whole picture / the lamps' own
MAX_LAMPS = 5
DEBUG = False


def find_lamps(img: Image.Image) -> Found:
    small = img.convert("RGB").resize((GW, GH), Image.BOX)
    px = [(LIN[r], LIN[g], LIN[b]) for r, g, b in small.get_flattened_data()] if hasattr(small, "get_flattened_data") else [
        (LIN[r], LIN[g], LIN[b]) for r, g, b in small.getdata()]
    lum = [0.2126 * r + 0.7152 * g + 0.0722 * b for r, g, b in px]
    med, mean = statistics.median(lum), sum(lum) / len(lum)
    out = Found()
    if med > MAX_DARK or mean > MAX_MEAN:
        out.why = f"too bright a picture for a lamp to matter (median {med:.3f}, mean {mean:.3f})"
        return out
    amb = (sorted(r + 1e-4 for r, _, _ in px)[len(px) // 2]) / (sorted(b + 1e-4 for _, _, b in px)[len(px) // 2])  # red/blue
    top = max(lum)
    taken = [False] * len(lum)
    order = sorted((i for i, v in enumerate(lum) if v >= max(DIM_PEAK, 0.55 * top)), key=lambda i: -lum[i])
    for i in order:
        if taken[i]:
            continue
        # the patch around this peak; what touches an earlier one is the earlier one's own glow
        floor, patch, todo, own = max(CORE * lum[i], 3 * med), [], [i], True
        taken[i] = True
        while todo:
            j = todo.pop()
            patch.append(j)
            x, y = j % GW, j // GW
            for nx, ny in ((x + a, y + b) for a, b in NEXT):
                k = ny * GW + nx
                if 0 <= nx < GW and 0 <= ny < GH and lum[k] >= floor:
                    if not taken[k]:
                        taken[k] = True
                        todo.append(k)
        n = len(patch)
        if n < MIN_CELLS:
            continue  # a glint, a star
        w = sum(lum[j] for j in patch)
        cx, cy = sum(lum[j] * (j % GW) for j in patch) / w, sum(lum[j] * (j // GW) for j in patch) / w
        r, g, b = (sum(px[j][c] for j in patch) / n for c in range(3))
        size = n / len(lum)
        at = f"({(cx + .5) / GW:.2f},{(cy + .5) / GH:.2f}) size {size * 100:.2f}%"
        edge = max(math.hypot(j % GW - cx, j // GW - cy) for j in patch)
        if any(math.hypot(cx - m.x * GW, cy - m.y * GH) < 6 + edge for m in out.lamps):
            continue  # a part of a lamp already found
        if size > MAX_SIZE:
            out.seen.append(f"{at}: too large (a wall, a sky, a face)")
            continue
        if b > 0.80 * r:
            out.seen.append(f"{at}: cool or white (a moon, a day window, paper)")
            continue
        # The light around it, in eight directions: a lamp lights what stands round it on most sides, a shiny
        # or pale thing ends at its own edge.
        bright = [v >= 0.8 * floor for v in lum]
        close, far = _sides(lum, px, bright, cx, cy, edge + 6, edge + 16), _sides(lum, px, bright, cx, cy, edge + 30, edge + 62)
        have = [(p, q) for p, q in zip(close, far) if p and q]
        if len(have) < 4:
            out.seen.append(f"{at}: too little round it to judge by")
            continue
        up = sum(p[0] > 1.35 * q[0] and p[1] > 0.95 * q[1] for p, q in have)
        c0, c1 = sum(p[0] for p, _ in have) / len(have), sum(p[1] for p, _ in have) / len(have)
        f0 = sum(q[0] for _, q in have) / len(have)
        halo = c0 / max(1e-4, f0)
        window = amb < 0.7 and r > 2.2 * b and f0 < 0.09 and c0 < 0.15 * lum[i]  # a lit window in a blue night: its house is dark
        fire = size > 0.005 and lum[i] > 0.7 and r > 3 * b and med < 0.03 and f0 < MAX_FAR  # a hearth is dark round the flames
        if c0 > 0.5 * lum[i] or (f0 > MAX_FAR and not window):
            out.seen.append(f"{at}: in a bright sky or room (around it {c0:.3f}, further off {f0:.3f})")
            continue
        dim = lum[i] < PEAK
        lit = med < (0.035 if halo < 2 else 0.05) and halo >= MIN_HALO and up >= 0.6 * len(have) and c1 > 1.35
        fire = fire or (dim and size > 0.005 and r > 5 * b and med < 0.012 and f0 < 0.02)
        if dim and not (r > 2.6 * b and (window or fire or (halo >= 1.9 and up >= 0.7 * len(have) and f0 < 0.03))):
            out.seen.append(f"{at}: not bright enough to be sure (peak {lum[i]:.2f})")
            continue
        if not (lit or window or fire):
            out.seen.append(f"{at}: lights nothing (x{halo:.2f}, {up} of {len(have)} sides, red/blue {c1:.2f})")
            continue
        rings = [q[0] if (q := _ring(lum, px, bright, cx, cy, edge + a, edge + b)) else 0 for a, b in ((4, 10), (12, 20), (24, 36), (44, 64))]
        if DEBUG:
            print("   ", at, f"peak {lum[i]:.2f} med {med:.4f} far {f0:.4f} close {c0:.4f} r/b {r / max(b, 1e-4):.1f} up {up}/{len(have)} c1 {c1:.1f} amb {amb:.2f} "
                  f"rings {' '.join(f'{v:.3f}' for v in rings)} other {sum(v > 0.25 for v in lum) / n:.1f} {'W' if window and not lit else ''}")
        reach = edge + 30
        for d in range(6, 90, 4):
            ring = _ring(lum, px, bright, cx, cy, edge + d, edge + d + 4)
            if ring is not None and ring[0] - f0 < 0.30 * (c0 - f0):
                reach = edge + d
                break
        out.lamps.append(Lamp((cx + 0.5) / GW, (cy + 0.5) / GH, min(0.42, max(0.12, 2.0 * reach / GW)), size, lum[i], halo))
    shines = sum(v > min(0.25, 0.4 * top) for v in lum) / len(lum)
    own_area = sum(max(m.size, 9 / len(lum)) for m in out.lamps)
    if out.lamps and shines > CLUTTER * own_area:
        out.why = f"much else is as bright ({shines * 100:.1f}% of the picture, the lamps {own_area * 100:.2f}%)"
        out.seen += [f"({m.x:.2f},{m.y:.2f}) looked like a lamp" for m in out.lamps]
        out.lamps = []
    elif len(out.lamps) > MAX_LAMPS:
        out.why, out.lamps = f"{len(out.lamps)} lights: a town or a string of lights, not somebody's lamp", []
    elif not out.lamps:
        out.why = "no lamp: " + ("; ".join(out.seen[:3]) if out.seen else "nothing bright enough")
    return out


def _ring(lum, px, skip, cx, cy, r0, r1):  # noqa: ANN001, ANN202
    """(mean luminance, red/blue) of a ring, None if too little of it is in the frame."""
    s = n = red = blue = 0.0
    for y in range(max(0, int(cy - r1)), min(GH, int(cy + r1) + 2)):
        for x in range(max(0, int(cx - r1)), min(GW, int(cx + r1) + 2)):
            d = (x - cx) ** 2 + (y - cy) ** 2
            j = y * GW + x
            if r0 * r0 <= d < r1 * r1 and not skip[j]:
                s, n, red, blue = s + lum[j], n + 1, red + px[j][0], blue + px[j][2]
    return (s / n, (red + 1e-4 * n) / (blue + 1e-4 * n)) if n >= 12 else None


def _sides(lum, px, skip, cx, cy, r0, r1):  # noqa: ANN001, ANN202
    """_ring in eight directions: eight times (mean luminance, red/blue), None where the frame ends."""
    acc = [[0.0, 0.0, 0.0, 0] for _ in range(8)]
    for y in range(max(0, int(cy - r1)), min(GH, int(cy + r1) + 2)):
        for x in range(max(0, int(cx - r1)), min(GW, int(cx + r1) + 2)):
            d = (x - cx) ** 2 + (y - cy) ** 2
            j = y * GW + x
            if r0 * r0 <= d < r1 * r1 and not skip[j]:
                a = acc[int((math.atan2(y - cy, x - cx) + math.pi) / (math.pi / 4)) % 8]
                a[0] += lum[j]
                a[1] += px[j][0]
                a[2] += px[j][2]
                a[3] += 1
    return [(s / n, (r + 1e-4 * n) / (b + 1e-4 * n)) if n >= 8 else None for s, r, b, n in acc]


def light_map(img: Image.Image, lamps: list[Lamp], size: tuple[int, int]) -> Image.Image:
    """Where the lamps' light falls, 255 at a lamp. Their reach, times how much of the colour there is theirs: the
    blue night in the window beside a candle does not brighten with the candle."""
    w, h = size
    out = Image.new("L", size)
    for m in lamps:
        r = max(4, int(m.r * w))
        rad = Image.radial_gradient("L").point(lambda v: int(255 * max(0.0, 1 - v / 178) ** 1.5)).resize((2 * r, 2 * r), Image.BICUBIC)
        one = Image.new("L", size)
        one.paste(rad, (int(m.x * w) - r, int(m.y * h) - r))
        out = ImageChops.lighter(out, one)
    small = img.convert("RGB").resize(size, Image.BOX).filter(ImageFilter.GaussianBlur(w / 120))
    r, _, b = small.split()
    # 128 + (r - b) / 2, as a share of the brightness there
    warm = Image.new("L", size)
    warm.putdata([max(0, min(255, int(255 * (0.25 + 2.2 * (p - q) / (p + q + 12))))) for p, q in zip(_data(r), _data(b))])
    return ImageChops.multiply(out, warm.filter(ImageFilter.GaussianBlur(w / 160)))


def _data(im: Image.Image):  # noqa: ANN202
    return im.get_flattened_data() if hasattr(im, "get_flattened_data") else im.getdata()


def mark(img: Image.Image, found: Found) -> Image.Image:
    im = img.convert("RGB").copy()
    d = ImageDraw.Draw(im)
    w, h = im.size
    for m in found.lamps:
        for r, c in ((m.r * w, (90, 255, 120)), (w / 60, (255, 60, 60))):
            d.ellipse((m.x * w - r, m.y * h - r, m.x * w + r, m.y * h + r), outline=c, width=max(1, w // 240))
    return im


if __name__ == "__main__":
    for p in sys.argv[1:]:
        t = time.process_time()
        f = find_lamps(Image.open(p))
        t = time.process_time() - t
        what = [f"({m.x:.2f},{m.y:.2f}) r {m.r:.2f} size {m.size * 100:.2f}% peak {m.peak:.2f} halo {m.halo:.1f}" for m in f.lamps]
        print(p.split("/")[-1], f"{t:.2f}s", what or "NONE: " + f.why)
