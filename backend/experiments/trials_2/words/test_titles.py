"""Hard titles on dark and bright pictures, drawn with only the two fonts the server has."""
import json
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
import story_video_lab as lab, words
TITLES = [
 ("long", "Chapter 12: In which the old lighthouse keeper finally writes the letter he has been putting off for thirty-one winters", "lake"),
 ("too long", "Chapter 7: " + "The night the whole village walked down to the harbour with lanterns, and nobody could afterwards say who had called them, or why, or what it was that they had waited for until the morning came up grey over the water and the boats", "snowday"),
 ("one word", "Home", "wintersky"),
 ("quotes", "Chapter 2: “Don’t wake the sea,” she said", "berck"),
 ("emoji", "🌙✨ Goodnight, little lake 🛶👩🏽‍🌾", "lake"),
 ("accents", "Kapitel 3: Där ängarna möter hafvet, Ålesund", "maine"),
 ("more accents", "Żółte światło, cœur brisé, İstanbul’da kış", "alps"),
 ("Vietnamese", "Chương 2: Ngôi nhà bên hồ nước tĩnh lặng", "room"),
 ("Cyrillic", "Глава 3: Тихий снег над Онежским озером", "snowday"),
 ("Greek", "Κεφάλαιο 4: Το σπίτι δίπλα στη θάλασσα", "schroon"),
 ("Hebrew", "פרק 3: הבקתה שליד האגם", "forest"),
 ("Arabic", "الفصل 3: البيت القريب من البحيرة", "snowday"),
 ("Hebrew with Latin and a year", "פרק 5: המגדלור של Skagen, 1912", "lake"),
 ("one endless word", "Donaudampfschifffahrtsgesellschaftskapitänsmütze", "forest"),
 ("Japanese", "第3章：湖のほとりの小屋", "lake"),
 ("emoji only", "🌙🌙🌙", "room"),
]
note = ImageFont.truetype(words.DEJAVU + "DejaVuSans.ttf", 15)
rows, tiles = [], []
for name, t, p in TITLES:
    img = Image.open(f"pictures/{p}.png").convert("RGB")
    r = words.title_card(img, t, light=words.lamp(img))
    if r is None: rows.append(dict(title=name, drawn=False)); out, said = img, f"{name}: nothing drawn"
    else:
        out, q = r; rows.append(dict(title=name, drawn=True, picture=p, px=q.px, lines=q.lines, ink="light" if q.ink == words.LIGHT_INK else "dark", before=q.before, shade=q.shade, contrast=q.after))
        said = f"{name}: {q.px} px, {q.after}:1"
    tile = Image.new("RGB", (480, 294)); tile.paste(out.resize((480, 270), Image.LANCZOS), (0, 24)); ImageDraw.Draw(tile).text((6, 3), said, font=note, fill=(220, 220, 220)); tiles.append(tile)
    print(json.dumps(rows[-1], ensure_ascii=False))
Path("work/titles.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1))
sheet = Image.new("RGB", (4 * 480, 4 * 294))
for i, t in enumerate(tiles): sheet.paste(t, (i % 4 * 480, i // 4 * 294))
Path("stills").mkdir(exist_ok=True); sheet.save("stills/titles_hard_cases.png")
