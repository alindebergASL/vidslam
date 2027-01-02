"""Does the still picture blink when a caption changes? The same pieces with the app's encoder settings and with a steady one."""
import json, resource, subprocess, sys, time, math
from pathlib import Path
from PIL import Image
import words
from app.services import renderer, story_compose as sc
work = Path("work/blink"); work.mkdir(parents=True, exist_ok=True)
subprocess.run("ffmpeg -y -nostdin -v error -f lavfi -i anoisesrc=color=brown:amplitude=0.01:d=16 -c:a aac work/blink/a.m4a", shell=True, check=True)
from test_blink_steady import plain, steady
for pic in ("lake", "maine"):
    img = Image.open(f"pictures/{pic}.png").convert("RGB"); pics = {"p": Path(f"pictures/{pic}.png").resolve()}
    for n, t in enumerate(("The lake was so still that night, it held every star.", "On the far shore, where the reeds grow tall, somebody had left a lamp", "I know that light.")):
        o, _ = words.subtitle(img, t); pics[f"w{n}"] = (work / f"{pic}{n}.png").resolve(); o.save(pics[f"w{n}"], compress_level=1)
    st = [sc.State(0, "p", 45), sc.State(90, "w0", 9), sc.State(190, "w1", 9), sc.State(290, "w2", 9), sc.State(360, "p", 9)]
    for name, fn in (("as the app encodes", plain), ("steady, crf 20", steady(20)), ("steady, crf 23", steady(23))):
        renderer._video_args = fn
        r0 = resource.getrusage(resource.RUSAGE_CHILDREN)
        final, _ = sc.compose(audio=work / "a.m4a", total=16.0, states=st, pictures=dict(pics), scratch=work)
        r1 = resource.getrusage(resource.RUSAGE_CHILDREN)
        out = subprocess.run(["./joins.sh", str(final), "3.2", "15.9", "10"], capture_output=True, text=True).stdout.split()
        print(pic, name, "cpu", round(r1.ru_utime + r1.ru_stime - r0.ru_utime - r0.ru_stime, 1), "MB", round(final.stat().st_size / 1e6, 2), "largest changes of the background", out[1::2][:9], flush=True)
