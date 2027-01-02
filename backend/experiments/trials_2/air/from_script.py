"""A whole little script through the app's own parser: each chapter's beds choose its picture's movement."""
import sys, json
from pathlib import Path
from PIL import Image
import story_video_lab as lab, air, movement, run
from app.services import story_script
P = Path("pics")
SCRIPT = '''@cast NARRATOR [center]: warm adult voice, close to the mic

# Chapter 1: The harbour
@bed ambience "soft rain over a quiet harbour"
The rain had come in with the evening, and nobody minded.
(pause 6)
# Chapter 2: The reading room
@bed ambience "old library, a ticking clock and a candle"
Inside, one candle was enough to read by.
(pause 6)
# Chapter 3: The path home
@bed ambience "night forest, a few crickets"
Later the clouds were gone, and the path was full of small lights.
(pause 6)
'''
TRICKY = '''# One
@bed ambience "rain on a cabin roof"
@bed music "gentle snow falling, piano"
She listened to the rain.
(pause 10)
# Two: the bed still plays
It did not stop.
(pause 10)
# Three: it stops early
Then it did.
@bed ambience stop
(pause 20)
# Four: silence
Nothing at all.
# Five: two beds
@bed ambience "wind in the pines"
(pause 4)
@bed ambience "quiet snowfall in a pine forest"
(pause 20)
'''
def table(text, pics):
    doc = story_script.parse(text); out = []
    for c in doc.chapters:
        h = movement.hear_chapter(doc, c.index); pic, place = pics[c.index % len(pics)]
        m = movement.decide(h, air.see(Image.open(P / pic).convert("RGB")), place=place)
        print(f"  {c.title!r}: beds {movement.chapter_beds(doc, c.index)} -> heard {h.kind}/{h.place}; {pic} ({place}) -> {m.air} x{m.amount}: {m.why} {m.ask}"); out.append((pic, m))
    return out
if __name__ == "__main__":
    print("tricky:"); table(TRICKY, [("lake.png", "out")])
    print("not said where the picture is:"); table(SCRIPT, [("lake.png", None), ("room.png", None), ("forest.png", None)])
    print("said:"); got = table(SCRIPT, [("lake.png", "out"), ("room.png", "in"), ("forest.png", "out")])
    print("day pictures, outdoors:"); table(SCRIPT, [("p287.png", "out"), ("p42.png", "in"), ("p95.png", "out")])
    if "video" in sys.argv:
        lab.make_master = air.make_master
        looks = [air.Look(pic[:-4], P / pic, m.air, amount=m.amount, lamp=True, sway=-1.0 if pic in ("room.png",) else 1.0) for pic, m in got]
        work = Path("work/script"); work.mkdir(parents=True, exist_ok=True); a = work / "a.m4a"
        lab.ff(["-f", "lavfi", "-i", "anoisesrc=color=pink:amplitude=0.07:sample_rate=48000:duration=40", "-af", "lowpass=f=1800,aformat=channel_layouts=stereo,afade=t=in:d=2,afade=t=out:st=36:d=4", "-c:a", "aac", "-b:a", "128k", str(a)])
        c = run.cpu()
        r = lab.render(audio=a, total=40, looks=looks, chapters=[(0, 0), (14, 1), (27, 2)], words=(), night=lab.Night(fade_in=2, dark_at=36, dark_seconds=4),
                       work=work, dst=Path("samples/three_chapters_from_script.mp4"), loop_seconds=12, gop_seconds=2, breathe=False, codec=lab.Codec(crf=24))
        print(json.dumps(dict(cpu=round(run.cpu() - c, 1), **r.timings, **r.summary, mb=round(r.size / 1e6, 1))))
        for p in work.glob("m*_*/loop_*.mkv"): p.unlink()
