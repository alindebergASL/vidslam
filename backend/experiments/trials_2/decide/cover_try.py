"""Look test for DECISION.md: the trial's cover() against a smaller rule: the title without its series number, a wide soft darkening of
one side of the picture instead of a cloud the shape of the letters, and another font. Nothing here is production code."""
import re, sys, time
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter
R = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(R / "words"))
import words as w  # noqa: E402

CAL = "/usr/share/fonts/truetype/crosextra/Caladea-Bold.ttf"
NUM = re.compile(r"^\s*(?:(?:[^\W\d_]+\s+){0,3}[#№]?\s*\d{1,4}|(?:chapter|part|episode|night)\s+\w+)\s*[:|.·\-–—]\s+(?=\S)", re.I)


def name_only(title: str) -> str:
    """'Episode 12: The Sleepy Fox' -> 'The Sleepy Fox'; the title itself when nothing but a number is left."""
    t = w.without_emoji(title)
    rest = NUM.sub("", t, count=1).strip()
    return rest if any(c.isalpha() for c in rest) else t


def side_shade(img, box, px, ink):
    """A wide, soft darkening from the side of the picture the words are on; only as strong as 5:1 needs."""
    return img


def small_cover(pic, title, chain=None):
    """Words in the calm half (left/right/top/bottom), behind them a broad gradient that has no shape of its own."""
    img = w.brighter(pic.convert("RGB").resize((1280, 720), Image.LANCZOS))
    text = name_only(title)
    if not text: return img, "no words"
    light = w.lamp(img)
    best = None
    for room, most, top in ((1120, 2, 140), (860, 2, 140), (640, 3, 130), (560, 3, 110)):
        b = w.lay_out(text, room=room, big=top, small=84, most=most, bold=True, leading=1.14, tall=500, chain=chain)
        if b is None: return img, "letters missing"
        cut = b.lines[-1].endswith("…") and not text.endswith("…")
        cost, x, y = w.quiet_place(img, b.mask.size, light=light, margin=0.045, level=0.42, keep_out=[(0.84, 0.80, 1, 1), (0, 0.95, 1, 1)])
        cost += 0.9 * max(0, 130 - b.px) + 600 * cut
        if best is None or cost < best[0]: best = (cost, b, x, y, cut)
    _, b, x, y, cut = best
    full = Image.new("L", img.size); full.paste(b.mask, (x, y))
    # one broad ellipse far larger than the words: reads as the picture's own shadow
    m = Image.new("L", (160, 90)); d = ImageDraw.Draw(m)
    cx, cy, rw, rh = (x + b.mask.width / 2) / 8, (y + b.mask.height / 2) / 8, b.mask.width / 16 * 1.25 + 8, b.mask.height / 16 * 1.5 + 8
    d.ellipse((cx - rw, cy - rh, cx + rw, cy + rh), fill=255)
    m = m.filter(ImageFilter.GaussianBlur(11)).resize(img.size, Image.BICUBIC)
    px = w.around(img, full, (0, 0))
    a = 0.0
    need = {i: w.shade_for(px, i, 4.5) for i in (w.LIGHT_INK, w.DARK_INK)}
    ink = w.LIGHT_INK if need[w.LIGHT_INK] <= need[w.DARK_INK] + 0.25 else w.DARK_INK
    to = (0, 0, 0) if ink == w.LIGHT_INK else (255, 255, 255)
    out = img
    while w.worst(w.around(out, full, (0, 0)), ink, 0.95) < 4.5 and a < 0.9:
        a += 0.05
        out = img.copy(); out.paste(to, (0, 0), m.point(lambda v: int(v * a)))
    c = w.worst(w.around(out, full, (0, 0)), ink, 0.95)
    out = out.copy(); out.paste(ink, (0, 0), full)
    return out, f"{' / '.join(b.lines)} px {b.px} shade {a:.2f} contrast(95%) {c:.1f}{' CUT' if cut else ''}"


if __name__ == "__main__":
    P = lambda s: R / s
    tries = [(P("words/pictures/lake.png"), "Episode 12: The Sleepy Fox"), (P("words/pictures/schroon.png"), "Night 3 - The Long Walk Home"),
             (P("words/pictures/berck.png"), "Kapitel 11 - Zwölf Boxkämpfer"), (P("words/pictures/maine.png"), "Sleep Story #7 | Rain on the Canal"),
             (P("air/pics/p287.png"), "The Keeper of Small Lights"), (P("air/pics/p42.png"), "Two Cups of Tea, and the Rain"),
             (P("air/pics/p216.png"), "1984"), (P("check_air/pics/forest_mist.png"), "The Woodcutter's Daughter and the Slow River"),
             (P("air/pics/p95.png"), "Winter: A Letter"), (P("light/pics/yes_fireplace.png"), "By the Fire"),
             (P("words/pictures/wintersky.png"), "In Which the Old Lighthouse Keeper Finally Sleeps"), (P("check_air/pics/tent_snow.png"), "Snow, Softly")]
    rows = []
    for n, (p, t) in enumerate(tries):
        pic = Image.open(p)
        t0 = time.process_time(); a, q = w.cover(pic, t, light=w.lamp(pic.convert("RGB").resize((1280, 720)))); t1 = time.process_time()
        b, s = small_cover(pic, t); t2 = time.process_time()
        c, s2 = small_cover(pic, t, chain=[CAL, *w.FONTS[True]])
        print(n, t, "| trial:", " / ".join(q.lines) if q else None, "| small:", s, f"| cpu {t1-t0:.2f} {t2-t1:.2f}")
        rows.append((a, b, c))
    for part, name in ((rows[:6], "covers_a.jpg"), (rows[6:], "covers_b.jpg")):
        sheet = Image.new("RGB", (3 * 560, len(part) * 319), "white")
        for y, r in enumerate(part):
            for x, im in enumerate(r): sheet.paste(im.resize((552, 311), Image.LANCZOS), (x * 560, y * 319))
        sheet.save(Path(__file__).parent / name, quality=88)
    sheet = Image.new("RGB", (12 * 176, 2 * 102), (15, 15, 15))
    for x, r in enumerate(rows):
        for y, im in enumerate(r[1:]): sheet.paste(im.resize((168, 94), Image.LANCZOS), (x * 176 + 4, y * 102 + 4))
    sheet.save(Path(__file__).parent / "covers_small.png")
