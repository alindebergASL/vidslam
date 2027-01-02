"""Test pictures with a known answer (numpy, no AI): surfaces with an albedo, lit in linear light by an ambient and by
lamps with a distance falloff, then sRGB. draw.py OUTDIR. Names say the truth: yes_* has lamps, no_* has none."""
import sys
from pathlib import Path
import numpy as np
from PIL import Image, ImageDraw, ImageFilter

W, H = 1920, 1080
Y, X = np.mgrid[0:H, 0:W].astype(np.float32)
rng = np.random.default_rng(5)


def noise(cell, seed, sx=1.0):
    r = np.random.default_rng(seed); out = np.zeros((H, W), np.float32); w = 1.0; tot = 0
    for o in range(4):
        c = max(2, cell / 2 ** o)
        g = r.normal(0, 1, (int(H / c) + 3, int(W / (c * sx)) + 3)).astype(np.float32)
        out += w * np.asarray(Image.fromarray(g).resize((W, H), Image.BICUBIC)); tot += w; w *= 0.55
    return out / tot


class Pen:
    """ImageDraw that fills."""
    def __init__(self, m):
        self.d = ImageDraw.Draw(m)
    def __getattr__(self, name):
        return lambda *a, fill=255, **k: getattr(self.d, name)(*a, fill=fill, **k)


def shape(fn, blur=1.2):
    m = Image.new("L", (W, H)); fn(Pen(m)); return np.asarray(m.filter(ImageFilter.GaussianBlur(blur)), np.float32)[..., None] / 255


def put(img, mask, col):
    return img * (1 - mask) + np.asarray(col, np.float32) * mask


def fall(x, y, depth, power):
    """Light of a lamp `depth` px in front of the wall, 1 at its foot times power."""
    return (power * depth ** 2 / ((X - x) ** 2 + (Y - y) ** 2 + depth ** 2))[..., None]


def bloom(x, y, r, a):
    return (a * np.exp(-np.hypot(X - x, Y - y) / r))[..., None]


def save(lin, name, out, grain=0.006):
    lin = np.maximum(lin, 0); lin = np.where(lin > 0.6, 0.6 + 0.4 * (1 - np.exp(-(lin - 0.6) / 0.4)), lin)
    s = np.where(lin <= 0.0031308, 12.92 * lin, 1.055 * np.power(lin, 1 / 2.4) - 0.055)
    s = s + rng.normal(0, grain, (H, W, 1))
    Image.fromarray((np.clip(s, 0, 1) * 255 + 0.5).astype(np.uint8)).save(out / f"{name}.png")


WARM = np.array([1.0, 0.52, 0.20], np.float32); COOL = np.array([0.35, 0.55, 1.0], np.float32)


def wood(base, seed, sx=14, k=0.25):
    return np.asarray(base, np.float32) * (1 + k * noise(40, seed, sx))[..., None].clip(0.3, 1.8)


def table_lamp(out):
    """White wall, bedside lamp."""
    alb = np.ones((H, W, 3), np.float32) * [0.74, 0.72, 0.68] * (1 + 0.03 * noise(300, 1))[..., None]
    alb = put(alb, shape(lambda d: d.rectangle((0, 820, W, H))), [0.20, 0.13, 0.09])
    alb = put(alb, shape(lambda d: d.rounded_rectangle((1050, 690, W + 80, H + 60), 60), 3), [0.36, 0.38, 0.46]) * (1 + 0.05 * noise(120, 3))[..., None]
    alb = put(alb, shape(lambda d: d.rounded_rectangle((1180, 600, 1660, 760), 70), 4), [0.62, 0.62, 0.64])
    lit = alb * (0.006 * COOL + WARM * (fall(520, 560, 260, 0.50)))
    lit = put(lit, shape(lambda d: d.rectangle((508, 600, 532, 800))), [0.05, 0.03, 0.02])
    lit = put(lit, shape(lambda d: d.ellipse((440, 790, 600, 825))), [0.06, 0.04, 0.02])
    sh = shape(lambda d: d.polygon([(445, 430), (595, 430), (655, 620), (385, 620)]), 2)
    glow = np.exp(-((X - 520) / 110) ** 2 - ((Y - 545) / 110) ** 2)[..., None]
    lit = put(lit, sh, 0) + sh * np.array([1.0, 0.62, 0.27]) * (0.35 + 0.9 * glow)
    save(lit, "yes_lamp_white_wall", out)


def porch(out):
    """Three lanterns along a porch wall."""
    alb = wood([0.30, 0.20, 0.13], 7, 20)
    alb *= (0.55 + 0.45 * (np.mod(Y, 96) > 5))[..., None]
    alb = put(alb, shape(lambda d: d.polygon([(0, 880), (W, 800), (W, H), (0, H)])), [0.16, 0.11, 0.08])
    sky = shape(lambda d: d.rectangle((1500, 0, W, 800)), 1)
    alb = put(alb, sky, 0)
    lamps = [(330, 420, 230, 0.9, 44), (840, 430, 170, 0.8, 34), (1230, 440, 130, 0.7, 26)]
    light = 0.010 * COOL + WARM * sum(fall(x, y, d, p * 0.5) for x, y, d, p, _ in lamps)
    lit = alb * light + sky * (np.array([0.010, 0.018, 0.045]) * (0.3 + Y / H)[..., None])
    for x, y, _, _, r in lamps:
        lit = put(lit, shape(lambda d: d.rectangle((x - r, y - 1.5 * r, x + r, y + 1.5 * r)), 1), [0.01, 0.008, 0.006])
        lit = put(lit, shape(lambda d: d.rectangle((x - r * .75, y - 1.2 * r, x + r * .75, y + 1.2 * r)), 2), [1.1, 0.72, 0.30])
        lit = lit + WARM * bloom(x, y, r * 2, 0.10)
        lit = put(lit, shape(lambda d: d.line((x, 0, x, y - 1.5 * r), fill=255, width=4), 1), [0.01, 0.008, 0.006])
    save(lit, "yes_three_lanterns", out)


def hearth(out):
    alb = np.ones((H, W, 3), np.float32) * [0.24, 0.20, 0.17]
    alb *= (0.55 + 0.45 * ((np.mod(Y, 62) > 5) & (np.mod(X + 65 * (np.floor(Y / 62) % 2), 130) > 5)))[..., None] * (1 + 0.15 * noise(60, 9))[..., None]
    alb = put(alb, shape(lambda d: d.rectangle((0, 900, W, H))), [0.20, 0.13, 0.08])
    lit = alb * (0.006 * COOL + WARM * fall(960, 800, 330, 0.62))
    lit = put(lit, shape(lambda d: d.rectangle((700, 520, 1220, 905)), 2), [0.010, 0.006, 0.004])
    lit = put(lit, shape(lambda d: d.rectangle((560, 440, 1360, 500)), 2), np.array([0.07, 0.035, 0.015]))
    fl = np.zeros((H, W), np.float32); r = np.random.default_rng(2)
    for _ in range(16):
        x = 960 + r.uniform(-170, 170); h = r.uniform(90, 250) * (1 - abs(x - 960) / 260); w = r.uniform(18, 42)
        t = np.clip((890 - Y) / h, 0, 1)
        fl = np.maximum(fl, np.exp(-((X - x - 12 * np.sin(Y / 30 + x)) / (w * (1.05 - t))) ** 2) * (Y < 890) * (1 - t) ** 0.6)
    fl = fl[..., None]
    lit = lit + fl * np.array([1.3, 0.55, 0.13]) + fl ** 3 * np.array([0.4, 0.5, 0.25])
    save(lit, "yes_fireplace", out)


def hills(out, name, moon=None, warm_sun=False):
    top, bot = ((0.006, 0.010, 0.030), (0.03, 0.045, 0.09)) if not warm_sun else ((0.06, 0.07, 0.16), (0.75, 0.30, 0.10))
    t = np.clip(Y / 700, 0, 1)[..., None] ** (1.5 if not warm_sun else 2.5)
    lit = np.asarray(top, np.float32) * (1 - t) + np.asarray(bot, np.float32) * t
    lit = lit * (1 + 0.25 * noise(260, 11, 3))[..., None]
    if moon:
        x, y, r = moon
        col = np.array([1.0, 0.55, 0.2]) if warm_sun else np.array([0.75, 0.82, 0.95])
        lit = lit + col * bloom(x, y, r * 2.2, 0.30) + 1.1 * col * shape(lambda d: d.ellipse((x - r, y - r, x + r, y + r)))
    for k, (y0, a, v) in enumerate(((620, 70, 0.016), (720, 50, 0.008), (860, 40, 0.003))):
        rid = y0 + a * noise(500, 20 + k)[0][None, :] * 2
        m = np.clip((Y - rid) / 2, 0, 1)[..., None]
        lit = put(lit, m, np.array([0.7, 0.9, 1.2]) * v * (3 if warm_sun else 1))
    save(lit, name, out)


def oval(out):
    """A dim room and a pale, warm oval as large as a face in a close shot (a plaster mask), lit softly from the side."""
    alb = np.ones((H, W, 3), np.float32) * [0.10, 0.085, 0.08] * (1 + 0.25 * noise(260, 4))[..., None]
    m = shape(lambda d: d.ellipse((760, 240, 1160, 780)), 3)
    shade = (0.55 + 0.45 * np.clip(-(X - 1020) / 260, -1, 1))[..., None]
    save(alb * 0.35 + 0 * X[..., None] if False else put(alb * 0.30, m, np.array([0.60, 0.42, 0.32])) * (1 - m + m * shade), "no_face_size_oval", out)


def vase(out):
    """A shining gold vase: bright and warm, but it lights nothing."""
    lit = np.ones((H, W, 3), np.float32) * [0.016, 0.014, 0.015] * (1 + 0.3 * noise(260, 14))[..., None]
    lit = put(lit, shape(lambda d: d.rectangle((0, 830, W, H))), [0.03, 0.02, 0.014])
    m = shape(lambda d: (d.ellipse((860, 560, 1060, 850), fill=255), d.rectangle((920, 470, 1000, 620), fill=255)), 1.5)
    hi = np.exp(-((X - 905) / 16) ** 2 - ((Y - 690) / 75) ** 2)[..., None]
    save(put(lit, m, [0.20, 0.11, 0.03]) + m * hi * np.array([1.0, 0.75, 0.35]), "no_gold_vase", out)


def day(out):
    t = (Y / H)[..., None]
    lit = np.array([0.25, 0.45, 0.80]) * (1 - t) + np.array([0.80, 0.86, 0.92]) * t
    cl = np.clip(noise(260, 31, 2.5) * 1.6, 0, 1)[..., None]; lit = put(lit, cl * 0.8, [0.95, 0.95, 0.96])
    lit = put(lit, np.clip((Y - 640) / 3, 0, 1)[..., None], np.array([0.05, 0.20, 0.28])) * (1 + 0.06 * noise(20, 32, 12))[..., None]
    lit = put(lit, np.clip((Y - 800 - 20 * np.sin(X / 300)) / 8, 0, 1)[..., None], [0.60, 0.48, 0.32])
    save(lit, "no_bright_sky", out)
    alb = np.ones((H, W, 3), np.float32) * [0.80, 0.79, 0.76] * (0.75 + 0.25 * X / W)[..., None]
    alb = put(alb, shape(lambda d: d.rectangle((0, 880, W, H))), [0.38, 0.27, 0.18])
    alb = put(alb, shape(lambda d: (d.rectangle((560, 560, 800, 600), fill=255), d.rectangle((570, 600, 585, 900), fill=255), d.rectangle((775, 300, 795, 900), fill=255)), 1.5), [0.15, 0.09, 0.05])
    save(alb, "no_white_wall_day", out)


def moon_room(out):
    lit = np.ones((H, W, 3), np.float32) * [0.008, 0.010, 0.018] * (1 + 0.2 * noise(260, 40))[..., None]
    win = shape(lambda d: [d.rectangle((1180 + 190 * a, 150 + 260 * b, 1350 + 190 * a, 390 + 260 * b), fill=255) for a in (0, 1) for b in (0, 1)], 2)
    lit = put(lit, win, [0.20, 0.34, 0.62])
    pool = shape(lambda d: d.polygon([(520, 860), (900, 860), (760, 1040), (300, 1040)]), 14)
    save(lit + pool * np.array([0.03, 0.05, 0.09]), "no_moonlit_window", out)


def snow_cottage(out):
    """Two small lit windows, blue snow."""
    t = np.clip(Y / 600, 0, 1)[..., None]
    lit = np.array([0.006, 0.010, 0.035]) * (1 - t) + np.array([0.03, 0.05, 0.12]) * t
    gr = np.clip((Y - 640 - 40 * noise(700, 50)[0][None, :]) / 3, 0, 1)[..., None]
    alb = np.array([0.75, 0.8, 0.9]) * (1 + 0.06 * noise(200, 51, 4))[..., None]
    light = np.array([0.05, 0.085, 0.19]) + WARM * (fall(1120, 800, 110, 0.22) + fall(1330, 800, 110, 0.22))
    lit = put(lit, gr, alb * light)
    lit = put(lit, shape(lambda d: (d.rectangle((1020, 560, 1430, 790), fill=255), d.polygon([(980, 570), (1225, 400), (1470, 570)], fill=255))), [0.012, 0.009, 0.010])
    lit = put(lit, shape(lambda d: d.polygon([(975, 565), (1225, 392), (1475, 565), (1450, 565), (1225, 418), (1000, 565)])), [0.10, 0.15, 0.30])
    for x in (1120, 1330):
        lit = put(lit, shape(lambda d: d.rectangle((x - 32, 640, x + 32, 720))), [1.0, 0.62, 0.24]) + WARM * bloom(x, 680, 50, 0.09)
        lit = put(lit, shape(lambda d: (d.rectangle((x - 2, 640, x + 2, 720), fill=255), d.rectangle((x - 32, 678, x + 32, 682), fill=255)), 0.8), [0.03, 0.02, 0.01])
    save(lit, "yes_cottage_windows", out)


if __name__ == "__main__":
    out = Path(sys.argv[1]); out.mkdir(exist_ok=True)
    table_lamp(out); porch(out); hearth(out); snow_cottage(out); oval(out); vase(out); day(out); moon_room(out)
    hills(out, "no_dark_hills"); hills(out, "no_moon", (1350, 230, 46)); hills(out, "no_low_sun", (900, 560, 60), True)
