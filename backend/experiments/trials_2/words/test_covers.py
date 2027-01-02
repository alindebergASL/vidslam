"""Covers at 1280x720 and at the size they are seen at, 168x94, next to the cover today (the picture alone)."""
import json
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
import story_video_lab as lab, words
CASES = [("lake", "The Cabin by the Lake"), ("room", "A Single Candle"), ("forest", "The Lantern Path"), ("maine", "Home"),
         ("alps", "“Don’t Wake the Sea,” She Said"), ("snowday", "Тихий снег над Онежским озером"), ("berck", "הבקתה שליד האגם"),
         ("schroon", "In Which the Old Lighthouse Keeper Finally Writes the Letter He Has Been Putting Off"),
         ("wintersky", "Goodnight, Little Lake 🌙: A Sleep Story With Rain"), ("lake", "第3章：湖のほとりの小屋"), ("berck", "Där ängarna möter havet"), ("alps", "The Long Way Home – Chapter One")]
Path("covers").mkdir(exist_ok=True)
S = (168, 94); rows = []
big = Image.new("RGB", (4 * 480, 3 * 270)); seen = []
def small_contrast(img, mask_src, ink):
    return None
for n, (p, t) in enumerate(CASES):
    pic = Image.open(f"pictures/{p}.png").convert("RGB")
    light = words.lamp(pic)
    out, q = words.cover(pic, t, light=light)
    f = Path(f"covers/cover_{n:02d}_{p}.jpg"); out.save(f, quality=90)
    got = Image.open(f).convert("RGB")
    row = dict(cover=f.name, kb=f.stat().st_size // 1024)
    if q:
        # Measured on the JPEG: as drawn, and after the list's own shrinking (letters' pixels against the ones around them).
        cap = ImageFont.truetype(words.font_for(words.without_emoji(" ".join(q.lines)), True), q.px)
        x = cap.getbbox("H" if not words.rtl(t) else q.lines[0][0], anchor="ls")
        row.update(lines=q.lines, px=q.px, capital_px_at_168=round((x[3] - x[1]) * 168 / 1280, 1), shade=q.shade, contrast_before=q.before, contrast=q.after)
        tiny = got.resize(S, Image.LANCZOS)
        box = [int(v * 168 / 1280) for v in (q.at[0], q.at[1], q.at[0] + q.size[0], q.at[1] + q.size[1])]
        l = sorted(words.luminance(c) for c in tiny.crop(box).get_flattened_data())
        row["contrast_at_168_strokes_vs_ground"] = round(words.ratio(l[int(.93 * len(l))], l[int(.35 * len(l))]) if q.ink == words.LIGHT_INK else words.ratio(l[int(.07 * len(l))], l[int(.65 * len(l))]), 1)
    else: row["drawn"] = False
    rows.append(row); print(json.dumps(row, ensure_ascii=False))
    big.paste(got.resize((480, 270), Image.LANCZOS), (n % 4 * 480, n // 4 * 270))
    seen.append((pic.resize((1280, 720), Image.LANCZOS).resize(S, Image.LANCZOS), got.resize(S, Image.LANCZOS)))
big.save("stills/covers.png")
# as in a list: on the site's dark and its white page, real pixels, then the same three times as large
def page(back, which):
    im = Image.new("RGB", (6 * 180 + 12, 2 * 106 + 12), back)
    for n in range(12): im.paste(seen[n][which], (12 + n % 6 * 180, 12 + n // 6 * 106))
    d = ImageDraw.Draw(im); f = ImageFont.truetype(words.DEJAVU + "DejaVuSans-Bold.ttf", 8)
    for n in range(12):  # the length badge and a red line, where the site draws them
        x, y = 12 + n % 6 * 180, 12 + n // 6 * 106
        d.rectangle((x + 128, y + 77, x + 165, y + 90), fill=(20, 20, 20)); d.text((x + 131, y + 78), "1:02:11", font=f, fill="white")
    return im
a, b = page((15, 15, 15), 0), page((15, 15, 15), 1)
c = page((255, 255, 255), 1)
im = Image.new("RGB", (a.width, a.height * 3)); [im.paste(v, (0, i * a.height)) for i, v in enumerate((a, b, c))]
im.save("stills/covers_at_168x94_real_size.png")
b.resize((b.width * 2, b.height * 2), Image.NEAREST).save("work/covers_x2.png")
Path("work/covers.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1))
