"""First look: title cards on all pictures, and the contrast table."""
import json, time
from pathlib import Path
from PIL import Image
import story_video_lab as lab, words
pics = [p for p in sorted(Path("pictures").glob("*.png"))]
T = ["Chapter 1: The cabin by the lake", "Chapter 4: Home", "Chapter 2: “Don’t wake the sea,” she said"]
sheet = Image.new("RGB", (3 * 640, 3 * 360)); t0 = time.process_time()
for i, p in enumerate(pics):
    img = Image.open(p).convert("RGB")
    out, put = words.title_card(img, T[i % 3], light=words.lamp(img))
    out, sub = words.subtitle(out, "On the far shore, where the reeds grow tall, somebody had left a lamp in the window")
    print(p.stem, "title", "light" if put.ink == words.LIGHT_INK else "dark", put.before, put.shade, put.after, "| sub", "light" if sub.ink == words.LIGHT_INK else "dark", sub.before, sub.shade, sub.after)
    sheet.paste(out.resize((640, 360), Image.LANCZOS), (i % 3 * 640, i // 3 * 360))
print("cpu s per picture", (time.process_time() - t0) / 9)
sheet.save("work/look.png")
