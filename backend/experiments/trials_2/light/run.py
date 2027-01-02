"""run.py NAME PICTURE MANNER S [key=value...]  -> samples|work/NAME.mp4, one line in work/log.jsonl"""
import json, sys
from pathlib import Path
import make, voicelight as vl, story_video_lab as lab
name, pic, manner, S = sys.argv[1:5]; kw = dict(a.split("=", 1) for a in sys.argv[5:])
s = make.story(); T = s["total"]; folder = make.OUT / kw.pop("to", "work")
codec = lab.Codec(crf=int(kw.pop("crf", 22)), preset=kw.pop("preset", "veryfast"), extra=kw.pop("extra", "no-mbtree=1:ipratio=1.1"))
if manner == "untied":  # the same moves as `sentence`, but 6 seconds off the voice: a control
    p = vl.voice_path([(a + 6, b + 6) for a, b in s["voices"]], T, vl.MANNERS["sentence"])
elif manner == "still":
    p = [0.67] * 41
else:
    p = vl.voice_path(s["voices"], T, vl.MANNERS[manner])
r = vl.render(make.OUT / "pics" / f"{pic}.png", p, T, Path(s["audio"]), folder / f"{name}.mp4", make.OUT / "work" / "r", strength=float(S), codec=codec,
              sway=float(kw.pop("sway", 0)), air=kw.pop("air", "none"), flicker=float(kw.pop("flicker", 0)), dither=kw.pop("dither", "0") == "1",
              clean=float(kw.pop("clean", 4)))
assert not kw, kw
r["manner"] = manner; print(json.dumps(r)); open(make.OUT / "work" / "log.jsonl", "a").write(json.dumps(r) + "\n")
