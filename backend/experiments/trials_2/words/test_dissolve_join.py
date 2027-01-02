"""Today's video without words: what happens where a chapter's dissolve ends and the held picture begins."""
import subprocess
from pathlib import Path
import test_blink_steady as tb
from app.services import renderer, story_compose as sc
work = Path("work/blink"); pics = {k: Path(f"pictures/{k}.png").resolve() for k in ("lake", "maine", "room")}
for a, b in (("lake", "room"), ("lake", "maine")):
    for n, fn in (("today", tb.plain), ("steady", tb.steady(20))):
        renderer._video_args = fn
        f, _ = sc.compose(audio=work / "a.m4a", total=16.0, states=[sc.State(0, a, 45), sc.State(90, b, 75)], pictures=dict(pics), scratch=work)
        out = subprocess.run(["sh", "-c", f"./joins.sh {f} 3 11.9 400 | sort -n"], capture_output=True, text=True).stdout.split("\n")
        print(a, "->", b, n, "pictures 68..80 after 3.0 s (the join is at 75):", [x.split()[1][:6] for x in out[67:80]])
