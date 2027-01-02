"""Blind pairs: the same crop with the light low and high, left/right at random, strengths shuffled; the key goes to a file."""
import json, random, subprocess, sys
from PIL import Image, ImageDraw, ImageFont
out, key, seed = sys.argv[1], sys.argv[2], int(sys.argv[3]); vids = dict(a.split("=") for a in sys.argv[4:])
rng = random.Random(seed); rows = [(s, v) for s, v in vids.items()] * 2 + [("same", next(iter(vids.values())))] * 2; rng.shuffle(rows)
def frame(v, t):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", str(t), "-i", v, "-frames:v", "1", "-vf", "scale=480:270:flags=area,format=rgb24", "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    return Image.frombytes("RGB", (480, 270), raw)
im = Image.new("RGB", (2 * 970, 275 * ((len(rows) + 1) // 2)), (60, 60, 60)); ans = []; f = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 18)
for i, (s, v) in enumerate(rows):
    hi = rng.choice("LR"); a, b = frame(v, 9.0), frame(v, 9.0 if s == "same" else 15.2)
    if hi == "R": a, b = b, a
    x, y = (i % 2) * 970, i // 2 * 275; im.paste(a, (x, y)); im.paste(b, (x + 482, y)); ImageDraw.Draw(im).text((x + 6, y + 4), str(i + 1), font=f, fill=(255, 255, 255)); ans.append((i + 1, s, "-" if s == "same" else hi))
im.save(out); json.dump(ans, open(key, "w"))
