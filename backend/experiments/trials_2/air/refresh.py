"""The jump where a piece begins (a keyframe renews the texture the pictures before it had let go): which encoder settings calm it?"""
import json, sys
from pathlib import Path
import story_video_lab as lab, air, run
from seam import steps
name = sys.argv[1]; work = Path("work/refresh"); gop = 120
m = air.make_master(run.SAMPLES[name], work / "m", phases=6, gop=gop)
for label, crf, preset, extra in (("lab: veryfast crf22", 22, "veryfast", "no-mbtree=1:ipratio=1.1"),
        ("no-fast-pskip, ipratio 1.0", 22, "veryfast", "no-mbtree=1:ipratio=1.0:no-fast-pskip=1:no-dct-decimate=1"),
        ("same, keyframe cheaper (ipratio 0.8)", 22, "veryfast", "no-mbtree=1:ipratio=0.8:no-fast-pskip=1:no-dct-decimate=1"),
        ("same, aq 0.6 crf 20", 20, "veryfast", "no-mbtree=1:ipratio=0.9:no-fast-pskip=1:no-dct-decimate=1:aq-strength=0.6:deadzone-inter=8")):
    rs = [lab.Recipe(0, k, (1.0, 1.0)) for k in (3, 4)]
    c = run.cpu(); d = lab.encode(rs, [m], work / "e", phases=6, gop=gop, codec=lab.Codec(crf=crf, preset=preset, extra=extra)); c = run.cpu() - c
    dst = work / "t.mp4"; lab.splice(rs, d, None, 8, dst); s = [v[0] for v in steps(str(dst), 0, 8)]
    rest = sorted(x for i, x in enumerate(s) if i != 119)
    print(json.dumps(dict(pic=name, how=label, mbit=round(sum(map(len, d.values())) * 8 / 8e6, 2), cpu_per_s=round(c / 8, 2), start_jump=round(s[119], 3), usual=round(rest[len(rest)//2], 3), least=round(rest[2], 3), most=round(rest[-3], 3))), flush=True)
for p in m.loop: p.unlink()
