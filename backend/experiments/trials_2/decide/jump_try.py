"""The one-picture jump where a chapter's dissolve ends and the held picture begins, in today's videos, and two cheap things that might
cure it. Uses story_compose's own pieces; changes nothing there."""
import resource, subprocess, sys, shutil
from pathlib import Path
from app.services import renderer, story_compose as sc
W = Path(__file__).parent / "work" / "jump"; W.mkdir(parents=True, exist_ok=True)
R = Path(__file__).resolve().parent.parent
def cpu():
    b = resource.getrusage(resource.RUSAGE_CHILDREN); return b.ru_utime + b.ru_stime
def steps(pieces):
    """Mean luma change (levels) between neighbouring pictures, full size."""
    (W / "l.txt").write_text("".join(f"file '{p}'\n" for p in pieces))
    out = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-threads", "2", "-f", "concat", "-safe", "0", "-i", str(W / "l.txt"), "-vf",
        "extractplanes=y,tblend=all_mode=difference,signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-", "-f", "null", "-"], capture_output=True, text=True, check=True).stdout
    return [float(x.split("=")[1]) for x in out.splitlines() if "YAVG" in x]
pics = {}
for n in ("lake", "room", "schroon", "alps"):
    p = W / f"{n}.png"; p.write_bytes(sc.fit_picture((R / "words/pictures" / f"{n}.png").read_bytes())); pics[n] = p
real = sc.renderer._video_args
D = sc.frames_of(sc.DISSOLVE_SECONDS)
def report(name, a, b, pieces, cut, c0):
    s = steps(pieces)
    near = s[cut - 25:cut - 2]
    print(f"{a}->{b} {name:34s} at the join {s[cut-1]:.2f}, usual step in the dissolve's last second {sum(near)/len(near):.2f}, worst after {max(s[cut+1:]):.3f}, {cpu()-c0:.1f} CPU s, {sum(p.stat().st_size for p in pieces)/1e6:.2f} MB", flush=True)
for a, b in (("lake", "room"), ("schroon", "alps")):
    for name in ("today", "1 s of hold inside the dissolve", "whole dissolve as grain (fine)", "hold begins from the dissolve's last"):
        shutil.rmtree(W / "s", ignore_errors=True); (W / "s").mkdir(); made = sc._Pieces(W / "s", pics); c0 = cpu()
        if name == "today": ps, cut = [made.dissolve(a, b, D), *made.hold(b, 60)], D
        elif name.startswith("1 s"): ps, cut = [made.dissolve(a, b, D, 30), *made.hold(b, 60)], D + 30
        elif name.startswith("whole"):
            g = f"[0:v]{sc._FINE},{sc._again()}[a];[1:v]{sc._FINE},{sc._again()}[b];[a][b]xfade=transition=fade:duration={D/30:.4f}:offset=0{sc._TO_8_BIT}[v]"
            ps, cut = [made._encode(("x",), [*made._source(a), *made._source(b)], g, D, fine=True), *made.hold(b, 60)], D
        else:
            d = made.dissolve(a, b, D); last = made._last_of(d)
            # a short second dissolve, from the last picture as encoded to the clean one, in which the texture comes in over 2 s
            g = f"[0:v]{sc._LAST_FINE},{sc._again()}[a];[1:v]{sc._FINE},{sc._again()}[b];[a][b]xfade=transition=fade:duration=2:offset=0{sc._TO_8_BIT}[v]"
            ps, cut = [d, made._encode(("y",), ["-i", str(last), *made._source(b)], g, 60, fine=True), *made.hold(b, 60)], D
            s = steps(ps); print("   second join", round(s[D + 60 - 1], 2), end=" ")
        report(name, a, b, ps, cut, c0)
shutil.rmtree(W)
