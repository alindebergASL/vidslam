"""strip.py OUT W H t1,t2,... VIDEO... : one row per video."""
import subprocess, sys; from PIL import Image, ImageDraw, ImageFont
out, w, h = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]); ts = sys.argv[4].split(","); vs = sys.argv[5:]
im = Image.new("RGB", (w * len(ts), (h + 24) * len(vs)), (30, 30, 30)); f = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 15)
for j, v in enumerate(vs):
    for i, t in enumerate(ts):
        r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", t, "-i", v, "-frames:v", "1", "-vf", f"scale={w}:{h}:flags=area,format=rgb24", "-f", "rawvideo", "-"], capture_output=True).stdout
        im.paste(Image.frombytes("RGB", (w, h), r), (i * w, j * (h + 24) + 24)); ImageDraw.Draw(im).text((i * w + 5, j * (h + 24) + 3), f"{v.split('/')[-1][:-4]}  {t} s", font=f, fill=(210, 210, 210))
im.save(out)
