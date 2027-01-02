"""Does the answer hold when the same drawn picture is darker, lighter, cropped, mirrored, softer?  And what the lab's finder says."""
import sys; from pathlib import Path; from PIL import Image, ImageFilter, ImageOps
sys.path.insert(0, str(Path(__file__).parent)); import lamps, story_video_lab as lab
V = {"as it is": lambda i: i, "x0.6": lambda i: i.point(lambda v: int(v * .6)), "x0.8": lambda i: i.point(lambda v: int(v * .8)), "gamma lighter": lambda i: i.point(lambda v: int(255 * (v / 255) ** .8)),
     "gamma darker": lambda i: i.point(lambda v: int(255 * (v / 255) ** 1.25)), "mirror": ImageOps.mirror, "crop 15%": lambda i: i.crop((144, 81, 1776, 999)),
     "crop off centre": lambda i: i.crop((0, 200, 1560, 1078)), "blur 6": lambda i: i.filter(ImageFilter.GaussianBlur(6)), "small 640": lambda i: i.resize((640, 360), 1)}
right = total = 0
for p in sorted(Path(sys.argv[1]).glob("*.png")):
    i = Image.open(p).convert("RGB"); out = []
    for k, f in V.items():
        n = len(lamps.find_lamps(f(i)).lamps); ok = bool(n) == p.stem.startswith("yes"); right += ok; total += 1; out.append(f"{n}{'' if ok else '!'}")
    l = lab.find_light(i); print(f"{p.stem:24s}", " ".join(out), f"   lab: always answers, here ({l.x:.2f},{l.y:.2f})")
print(" | ".join(V)); print(right, "of", total)
