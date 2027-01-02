import json, resource, time
from pathlib import Path
import film, story, tales, words, story_video_lab as lab, lab_words as lw, make_samples as ms
from PIL import Image
S = tales.CAST + """
# Chapter 2: A single candle
@bed ambience "soft rain on a window"
Inside it smelled of wax and apples and old rope.
She lit one candle, and set it by the window, so that the two lights kept each other company.
MARA: There. That is better.
(pause 1)
# Chapter 3: The lantern path
And somewhere in the trees, a lantern was waiting for her.
"""
doc, clips, rows, tl, made, m4a = story.finished(S, "sleep", Path("work/a2"))
import subprocess; total = 34.0
subprocess.run([*story.FF, "-i", str(m4a), "-t", str(total), "-c", "copy", "work/a2/cut.m4a"], check=True)
lines, how = words.story_captions(tl, clips); ch = made["chapters"]; Path("samples/words_2_moving_picture.srt").write_text(words.srt(lines))
shown = [x for x in lines if x.end < ch[1]["start"] + 1]
tt = film.title_times([{**c, "end": min(c["end"], total)} for c in ch], shown)
looks = [lab.Look("room", Path("pictures/room.png"), "dust"), lab.Look("forest", Path("pictures/forest.png"), "fireflies")]
bright = {i: lab.light_up(Image.open(k.picture).convert("RGB"), lab.find_light(Image.open(k.picture)))[0] for i, k in enumerate(looks)}
pl = lw.plates(tt, shown, lambda t: 0 if t < ch[1]["start"] else 1, bright)
for p in pl: p.end += p.fade if 0 else 0
ws = [lab.Words(p.start, p.end + p.fade, "") for p in pl]
c0 = ms.cpu(); work = Path("work/lab"); gop = 30; phases = 16
t0 = time.monotonic()
masters = [lab.make_master(k, work / k.name, phases=phases, gop=gop) for k in looks]; c1 = ms.cpu()
light = lab.light_path(lab.loudness(Path("work/a2/cut.m4a"), .25), 1.0, .25, 34, 3)
plan = lab.make_plan(total=total, chapters=[(0, 0), (ch[1]["start"], 1)], light=light, dims=lab.dim_path(lab.Night(dark_at=31.0, dark_seconds=3.0), 1.0, 34, total), words=ws, phases=phases, gop=gop)
uniq = list(dict.fromkeys(plan)); wordy = [r for r in uniq if r.words >= 0]
a = ms.cpu(); d1 = lab.encode([r for r in uniq if r.words < 0], masters, work / "e", phases=phases, gop=gop, codec=lab.Codec()); b = ms.cpu()
d2 = lab.encode(wordy, masters, work / "e", phases=phases, gop=gop, codec=lab.Codec(), words=pl); c = ms.cpu()
dst = lab.splice(plan, {**d1, **d2}, Path("work/a2/cut.m4a"), total, Path("samples/words_2_moving_picture.mp4"))
f = lambda x, y: [round(y[i] - x[i], 1) for i in (0, 1)]
print(json.dumps(dict(gops=len(plan), distinct=len(uniq), with_words=len(wordy), cpu_python_ffmpeg=dict(masters=f(c0, c1), plain=f(a, b), words=f(b, c)), plates=[round(p.after, 2) for p in pl],
   shade=[round(1 - p.shade.getextrema()[0] / 255, 2) for p in pl], peak_mb=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024, python_mb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024, mb=round(dst.stat().st_size / 1e6, 1), wall=round(time.monotonic() - t0))))
ms.sheet(dst, "stills/sample_2_sheet.png", [1, 2.4, 3.6, 5, 7, 9, 12, 14.5, 17, 18.5, 20, 21.5, 23, 25, 28, 32])
for m in masters:
    for p in m.loop: p.unlink()
