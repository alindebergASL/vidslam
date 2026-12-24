"""Stand-in pictures for the story-video spike: three dark night scenes drawn
with Pillow (no AI, no downloads). Only the demos use them."""
from __future__ import annotations

import math
import random

from PIL import Image, ImageChops, ImageDraw, ImageFilter

W, H = 2112, 1188  # 10% larger than 1080p: room for the camera to move


def noise(size: tuple[int, int], cell: float, octaves: int = 4, seed: int = 0) -> Image.Image:
    """Smooth cloud-like noise, grey 0-255 around 128."""
    out, weight = None, 1.0
    for o in range(octaves):
        c = max(1.0, cell / 2**o)
        small = Image.effect_noise((max(2, int(size[0] / c) + 2), max(2, int(size[1] / c) + 2)), 70)
        layer = small.resize(size, Image.BICUBIC)
        out = layer if out is None else Image.blend(out, layer, weight / (1 + weight))
        weight *= 0.5
    return out


def gradient(stops: list[tuple[float, tuple[int, int, int]]], size=(W, H)) -> Image.Image:
    strip = Image.new("RGB", (1, size[1]))
    for y in range(size[1]):
        t = y / (size[1] - 1)
        for (a, ca), (b, cb) in zip(stops, stops[1:]):
            if a <= t <= b:
                f = (t - a) / (b - a or 1)
                strip.putpixel((0, y), tuple(round(ca[i] + (cb[i] - ca[i]) * f) for i in range(3)))
                break
    return strip.resize(size)


def ridge(rng: random.Random, y: float, amp: float, rough: float = 0.55, n: int = 9) -> list[tuple[float, float]]:
    """A mountain outline by midpoint displacement."""
    pts = [y + rng.uniform(-amp, amp), y + rng.uniform(-amp, amp)]
    a = amp
    for _ in range(n):
        nxt = []
        for p, q in zip(pts, pts[1:]):
            nxt += [p, (p + q) / 2 + rng.uniform(-a, a)]
        pts = [*nxt, pts[-1]]
        a *= rough
    return [(i * W / (len(pts) - 1), p) for i, p in enumerate(pts)]


def glow(img: Image.Image, x: float, y: float, r: float, colour: tuple[int, int, int], power: float = 1.0) -> Image.Image:
    """Adds a soft light (screen)."""
    # radial_gradient reaches 181 at the middle of each side
    rad = Image.radial_gradient("L").point(lambda v: int(255 * power * max(0.0, 1 - v / 178) ** 2))
    r = int(r)
    spot = rad.resize((2 * r, 2 * r), Image.BICUBIC)
    layer = Image.new("RGB", img.size)
    layer.paste(Image.new("RGB", (2 * r, 2 * r), colour), (int(x - r), int(y - r)), spot)
    return ImageChops.screen(img, layer)


def finish(img: Image.Image, grain: float = 2.5) -> Image.Image:
    """A little film grain, as a real picture has, and a soft vignette."""
    n = Image.effect_noise(img.size, grain)
    img = Image.merge("RGB", [ImageChops.add(c, n, 1, -128) for c in img.split()])
    v = Image.radial_gradient("L").resize(img.size).point(lambda p: int(255 - 0.55 * max(0, p - 90)))
    return ImageChops.multiply(img, Image.merge("RGB", (v, v, v)))


def stars(d: ImageDraw.ImageDraw, rng: random.Random, n: int, bottom: float) -> None:
    for _ in range(n):
        x, y, b = rng.uniform(0, W), rng.uniform(0, 1) ** 1.3 * bottom, int(40 + 190 * rng.random() ** 4)
        r = 0.6 + 1.1 * (b / 230)
        d.ellipse((x - r, y - r, x + r, y + r), fill=(b, b, min(255, b + 15)))


def lake() -> Image.Image:
    """A cabin with one lit window by a mountain lake, moon behind thin cloud."""
    rng = random.Random(7)
    shore = 760
    img = gradient([(0, (6, 9, 22)), (0.45, (17, 27, 52)), (0.64, (44, 58, 84)), (1, (30, 40, 62))])
    d = ImageDraw.Draw(img)
    stars(d, rng, 520, 520)
    cloud = noise((W, shore), 420, 5).point(lambda v: max(0, min(110, int((v - 122) * 2.2))))
    fade = Image.linear_gradient("L").resize((W, shore))
    img.paste(Image.new("RGB", (W, shore), (58, 70, 98)), (0, 0), ImageChops.multiply(cloud, fade))
    img = glow(img, 1450, 250, 620, (120, 135, 165), 0.75)
    moon = Image.new("L", (400, 400))
    ImageDraw.Draw(moon).ellipse((40, 40, 360, 360), fill=235)
    crater = noise((400, 400), 120, 4).point(lambda v: min(255, int(150 + v * 0.55)))
    moon = ImageChops.multiply(moon, crater).resize((84, 84), Image.LANCZOS)
    img.paste(Image.new("RGB", (84, 84), (236, 233, 214)), (1408, 208), moon)
    for y, amp, col in ((560, 130, (33, 44, 68)), (650, 80, (23, 32, 51)), (715, 34, (13, 19, 32))):
        mask = Image.new("L", (W, H))
        ImageDraw.Draw(mask).polygon([(0, shore), *ridge(rng, y, amp), (W, shore)], fill=255)
        tex = noise((W, H), 90, 5).point(lambda v: int(150 + v * 0.8) if v < 131 else 255)
        img.paste(ImageChops.multiply(Image.new("RGB", (W, H), col), Image.merge("RGB", (tex,) * 3)), (0, 0), mask)
    d = ImageDraw.Draw(img)
    for _ in range(420):  # firs on the far shore
        x, h = rng.uniform(0, W), rng.uniform(18, 62)
        if 560 < x < 900:
            continue
        for k in range(4):
            w = h * 0.11 * (k + 1)
            y = shore - h + h * k * 0.22
            d.polygon([(x, y), (x - w, y + h * 0.4), (x + w, y + h * 0.4)], fill=(7, 11, 18))
    d.polygon([(640, shore), (640, 690), (720, 640), (800, 690), (800, shore)], fill=(10, 11, 17))
    d.rectangle((772, 640, 786, 672), fill=(10, 11, 17))
    d.rectangle((694, 700, 728, 732), fill=(255, 196, 104))
    d.line((711, 700, 711, 732), fill=(70, 40, 20), width=3)
    d.line((694, 716, 728, 716), fill=(70, 40, 20), width=3)
    img = glow(img, 711, 716, 170, (255, 150, 60), 0.8)
    above = img.crop((0, shore - (H - shore), W, shore)).transpose(Image.FLIP_TOP_BOTTOM)
    water = Image.blend(above, Image.new("RGB", above.size, (10, 16, 30)), 0.42)
    rip = Image.effect_noise((W // 26, (H - shore) // 2), 60).resize((W, H - shore), Image.BICUBIC)
    water = water.filter(ImageFilter.BoxBlur(3))
    smear = water.resize((W, 60), Image.BOX).resize((W, H - shore), Image.BICUBIC)
    water = Image.composite(smear, water, rip)
    water = ImageChops.multiply(water, Image.merge("RGB", (rip.point(lambda v: min(255, 165 + v // 2)),) * 3))
    img.paste(water, (0, shore))
    mist = noise((W, 260), 380, 4).point(lambda v: max(0, min(150, int((v - 96) * 1.5))))
    band = Image.new("L", (1, 260))
    for y in range(260):
        band.putpixel((0, y), int(255 * math.sin(math.pi * y / 259) ** 2))
    img.paste(Image.new("RGB", (W, 260), (70, 84, 108)), (0, shore - 150), ImageChops.multiply(mist, band.resize((W, 260))))
    d = ImageDraw.Draw(img)
    for _ in range(260):  # reeds close to the camera
        x = rng.choice((rng.gauss(180, 170), rng.gauss(1960, 150)))
        h, lean = rng.uniform(90, 300), rng.uniform(-40, 40)
        d.line([(x, H), (x + lean * 0.3, H - h * 0.6), (x + lean, H - h)], fill=(5, 8, 13), width=rng.choice((2, 3, 4)))
    return finish(img)


def room() -> Image.Image:
    """A candle on a wooden table by a rainy window."""
    rng = random.Random(3)
    img = gradient([(0, (15, 12, 14)), (0.7, (25, 18, 17)), (1, (12, 8, 8))])
    wall = noise((W, H), 300, 6).point(lambda v: min(255, int(120 + v)))
    img = ImageChops.multiply(img, Image.merge("RGB", (wall,) * 3))
    win = gradient([(0, (10, 16, 34)), (0.6, (30, 42, 66)), (1, (16, 22, 36))], (760, 640))
    d = ImageDraw.Draw(win)
    for y, amp, col in ((430, 60, (17, 25, 42)), (500, 40, (10, 15, 26))):
        d.polygon([(0, 640), *[(x * 760 / W, yy) for x, yy in ridge(rng, y, amp)], (760, 640)], fill=col)
    for _ in range(26):
        x, y = rng.uniform(0, 760), rng.uniform(410, 520)
        win = glow(win, x, y, rng.uniform(8, 26), rng.choice(((230, 160, 80), (180, 190, 220))), 0.7)
    win = win.filter(ImageFilter.GaussianBlur(5))
    d = ImageDraw.Draw(win)
    for _ in range(420):
        x, y, r = rng.uniform(0, 760), rng.uniform(0, 640), rng.uniform(0.8, 3.4)
        c = win.getpixel((int(x), min(639, int(639 - y))))
        d.ellipse((x - r, y - r, x + r, y + r * 1.25), fill=tuple(min(255, int(v * 1.5) + 8) for v in c))
    img.paste(win, (1120, 110))
    d = ImageDraw.Draw(img)
    frame = (34, 24, 20)
    for box in ((1090, 80, 1910, 112), (1090, 748, 1910, 792), (1090, 80, 1122, 780), (1878, 80, 1910, 780),
                (1486, 100, 1510, 760), (1110, 400, 1890, 420)):
        d.rectangle(box, fill=frame)
        d.line((box[0], box[1], box[2], box[1]), fill=(54, 40, 32), width=2)
    for x0 in (960, 1850):  # curtains
        cur = Image.new("RGB", (220, 860))
        cd = ImageDraw.Draw(cur)
        for x in range(220):
            s = 0.5 + 0.5 * math.sin(x / 11 + 1.3 * math.sin(x / 37))
            cd.line((x, 0, x, 860), fill=(int(24 + 30 * s), int(12 + 14 * s), int(14 + 13 * s)))
        img.paste(cur, (x0, 0))
    table = 890
    wood = Image.new("RGB", (W, H - table), (62, 38, 24))
    g = Image.effect_noise((W // 90, (H - table) // 2), 60).resize((W, H - table), Image.BICUBIC)
    wood = ImageChops.multiply(wood, Image.merge("RGB", (g.point(lambda v: min(255, 90 + v)),) * 3))
    img.paste(wood, (0, table))
    d = ImageDraw.Draw(img)
    d.line((0, table, W, table), fill=(92, 60, 38), width=4)
    for i, (w, col) in enumerate(((330, (52, 24, 22)), (300, (26, 40, 44)), (316, (58, 44, 26)))):  # books
        y = table + 40 - 44 * i
        d.rectangle((250 + 8 * i, y - 42, 250 + 8 * i + w, y), fill=col)
        d.line((250 + 8 * i, y - 40, 250 + 8 * i + w, y - 40), fill=tuple(min(255, c + 24) for c in col), width=3)
    d.ellipse((728, table + 26, 912, table + 62), fill=(74, 60, 40))
    wax = Image.new("RGB", (64, 210))
    for x in range(64):
        s = math.sin(math.pi * (x + 4) / 72)
        for y in range(210):
            k = s * (0.35 + 0.65 * math.exp(-y / 70))
            wax.putpixel((x, y), (int(235 * k), int(176 * k), int(112 * k)))
    img.paste(wax, (788, table - 168))
    ImageDraw.Draw(img).line((820, table - 168, 820, table - 182), fill=(30, 18, 12), width=4)
    img = glow(img, 820, table - 200, 900, (190, 100, 42), 0.62)
    img = glow(img, 820, table - 205, 240, (255, 170, 80), 0.75)
    fl = Image.new("L", (240, 480))
    fd = ImageDraw.Draw(fl)
    fd.polygon([(120 + 78 * math.sin(math.pi * t / 60) ** 1.0 * (1 if s else -1) * (1 - t / 75), 460 - t * 7.3)
                for s in (0, 1) for t in (range(61) if s else range(60, -1, -1))], fill=255)
    fl = fl.filter(ImageFilter.GaussianBlur(9)).resize((42, 84), Image.LANCZOS)
    img.paste(Image.new("RGB", (42, 84), (255, 232, 170)), (799, table - 254), fl)
    return finish(img)


def forest() -> Image.Image:
    """A path between tall trees in fog, a lantern on a post."""
    rng = random.Random(21)
    img = gradient([(0, (10, 17, 24)), (0.55, (36, 52, 58)), (0.72, (30, 42, 44)), (1, (8, 11, 11))])
    img = glow(img, 1080, 600, 760, (70, 96, 104), 0.8)
    ground = 800
    for depth in range(5):
        k = depth / 4
        col = tuple(int(a + (b - a) * k) for a, b in zip((34, 48, 54), (4, 7, 8)))
        layer = Image.new("L", (W, H))
        d = ImageDraw.Draw(layer)
        for _ in range((26, 20, 15, 9, 5)[depth]):
            x = rng.uniform(-50, W + 50)
            if abs(x - 1080) < 90 + 260 * k:
                continue
            w, base = (9 + 74 * k**1.6) * rng.uniform(0.7, 1.3), ground - 60 + 330 * k
            lean = rng.uniform(-25, 25)
            d.polygon([(x - w / 2 + lean, 0), (x + w / 2 + lean, 0), (x + w * 0.62, base), (x + w * 0.95, base + 26),
                       (x - w * 0.95, base + 26), (x - w * 0.62, base)], fill=255)
            for _ in range(int(5 + 4 * k)):
                y = rng.uniform(0, 620)
                s, ln = rng.choice((-1, 1)), rng.uniform(60, 220) * (0.6 + k)
                d.line([(x + lean * 0.6, y), (x + s * ln * 0.5, y - ln * 0.12), (x + s * ln, y + ln * 0.10)], fill=255,
                       width=max(2, int(w * 0.13)))
        tex = noise((W // 4, H), 26, 3).resize((W, H)).point(lambda v: min(255, int(100 + v)))
        img.paste(ImageChops.multiply(Image.new("RGB", (W, H), col), Image.merge("RGB", (tex,) * 3)), (0, 0),
                  layer.filter(ImageFilter.GaussianBlur(0.8 + (2.2 if depth == 4 else 0))))
        if depth < 3:
            fog = noise((W, H), 460, 4).point(lambda v: max(0, min(120, int((v - 100) * 1.5))))
            band = Image.new("L", (1, H))
            for y in range(H):
                band.putpixel((0, y), int(230 * math.exp(-((y - 720) / 190) ** 2)))
            img.paste(Image.new("RGB", (W, H), (56, 76, 82)), (0, 0), ImageChops.multiply(fog, band.resize((W, H))))
    path = Image.new("L", (W, H))
    ImageDraw.Draw(path).polygon([(1050, 770), (1110, 770), (1330, 900), (1560, H), (520, H), (900, 900)], fill=150)
    path = ImageChops.multiply(path.filter(ImageFilter.GaussianBlur(26)), noise((W, H), 40, 4).point(lambda v: min(255, v + 60)))
    img.paste(Image.new("RGB", (W, H), (62, 58, 50)), (0, 0), path)
    d = ImageDraw.Draw(img)
    d.rectangle((1408, 560, 1420, 905), fill=(9, 9, 9))
    d.line((1414, 568, 1360, 568), fill=(9, 9, 9), width=7)
    img = glow(img, 1364, 622, 560, (205, 118, 48), 0.55)
    img = glow(img, 1364, 622, 130, (255, 180, 90), 0.8)
    d = ImageDraw.Draw(img)
    d.rectangle((1344, 592, 1384, 652), outline=(20, 14, 10), width=5)
    d.rectangle((1350, 598, 1378, 646), fill=(255, 214, 140))
    d.polygon([(1336, 592), (1364, 572), (1392, 592)], fill=(14, 11, 9))
    for _ in range(900):  # undergrowth
        x = rng.uniform(0, W)
        y = rng.uniform(980, H + 60)
        if 700 < x < 1500 and rng.random() < 0.85:
            continue
        h = rng.uniform(30, 130)
        d.line([(x, y), (x + rng.uniform(-30, 30), y - h)], fill=(5, 9, 8), width=rng.choice((2, 3, 5)))
    return finish(img)
