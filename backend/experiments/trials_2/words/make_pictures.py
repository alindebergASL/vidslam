"""Eight test pictures, 1920x1080: three dark drawn ones (the lab's scenes), four CC0 paintings (Cleveland Museum of Art open access), one
plain white drawn day (the worst case for light words)."""
import random
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter
import story_video_scenes as sc
from app.services import story_compose
out = Path("pictures"); out.mkdir(exist_ok=True)
for n in ("lake", "room", "forest"):
    getattr(sc, n)().resize((1920, 1080), Image.LANCZOS).save(out / f"{n}.png")
for n in ("alps", "berck", "schroon", "maine", "wintersky"):
    (out / f"{n}.png").write_bytes(story_compose.fit_picture(Path(f"dl/{n}.jpg").read_bytes()))
rng = random.Random(5)
img = sc.gradient([(0, (206, 222, 238)), (0.55, (246, 240, 232)), (0.62, (250, 250, 252)), (1, (226, 232, 242))])
for y, amp, col in ((640, 60, (214, 222, 234)), (700, 40, (232, 236, 244))):
    ImageDraw.Draw(img).polygon([(0, sc.H), *sc.ridge(rng, y, amp), (sc.W, sc.H)], fill=col)
d = ImageDraw.Draw(img)
for x in (300, 420, 1650, 1740, 1810):
    d.line((x, 900, x, 620), fill=(70, 66, 70), width=9)
    for k in range(7):
        s = (-1) ** k; d.line((x, 830 - 28 * k, x + s * (90 - 8 * k), 770 - 28 * k), fill=(84, 80, 84), width=4)
sc.finish(img).resize((1920, 1080), Image.LANCZOS).save(out / "snowday.png")
sheet = Image.new("RGB", (3 * 480, 3 * 270))
for i, p in enumerate(sorted(out.glob("*.png"))):
    sheet.paste(Image.open(p).resize((480, 270)), (i % 3 * 480, i // 3 * 270)); print(i, p.name)
Path("work").mkdir(exist_ok=True); sheet.save("work/pics.png")
