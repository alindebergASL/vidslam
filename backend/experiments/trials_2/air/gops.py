"""How long should a piece be? The same loop cut in pieces of 1, 4, 12 s, at two qualities: size, CPU, and the small jump at every piece's start."""
import sys, json
from pathlib import Path
import story_video_lab as lab, air, run
from seam import steps
name, cuts = sys.argv[1], [tuple(int(x) for x in a.split(":")) for a in sys.argv[2:]]
work = Path("work/gops"); last = None
for sec, crf in cuts:
    gop = sec * 30; phases = 12 // sec
    if sec != last:
        m = air.make_master(run.SAMPLES[name], work / f"m{sec}", phases=phases, gop=gop); last = sec
    rs = [lab.Recipe(0, k, (1.0, 1.0)) for k in range(phases)]
    c = run.cpu(); d = lab.encode(rs, [m], work / "e", phases=phases, gop=gop, codec=lab.Codec(crf=crf)); c = run.cpu() - c
    dst = work / f"{name}_{sec}_{crf}.mp4"; lab.splice(rs * 2, d, None, 24, dst)
    s = [v[0] for v in steps(str(dst), 0, 24)]   # s[0]: picture 0 against itself? found below
    heads = [s[i] for i in range(gop - 1, len(s), gop) if i != 359]; rest = sorted(x for i, x in enumerate(s) if (i + 1) % gop)
    print(json.dumps(dict(name=name, piece_s=sec, crf=crf, mbit=round(sum(map(len, d.values())) * 8 / 12e6, 2), cpu=round(c, 1),
          start_jump=round(sum(heads) / max(1, len(heads)), 3), seam=round(s[359], 3), usual=round(rest[len(rest) // 2], 3))), flush=True)
    if crf == cuts[-1][1]: [p.unlink() for p in m.loop]
