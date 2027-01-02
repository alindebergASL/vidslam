"""One 30-second scene three ways: light still, half strength, as in the lab. Then brightness over time."""
import json, resource, subprocess, sys
from pathlib import Path
import story_video_demos as demos, story_video_lab as lab, story_video_scenes as scenes
out = Path(sys.argv[1]); work = out.parent / "work"; work.mkdir(exist_ok=True)
pic = work / "room.png"; scenes.room().save(pic)
doc, tl, audio, said = demos.story(demos.LIGHT, work / "light")
full = lab.light_path
def half(*a, **k): return [0.5 + (x - 0.5) * 0.5 for x in full(*a, **k)]
light = lab.find_light(__import__("PIL.Image", fromlist=["x"]).open(pic).convert("RGB")); print("light at", light)
def curve(v, crop):
    raw = subprocess.run(["ffmpeg","-v","error","-nostdin","-threads","2","-i",str(v),"-vf",f"{crop}scale=1:1:flags=area,format=gray","-f","rawvideo","-"],capture_output=True,check=True).stdout
    return list(raw)
for name, fn, br in (("light_still", full, False), ("light_half", half, True), ("light_full", full, True)):
    lab.light_path = fn
    c0 = resource.getrusage(resource.RUSAGE_CHILDREN)
    rep = lab.render(audio=audio, total=tl.length, looks=[lab.Look("room", pic, "dust", depth=1.15)], chapters=[(0.0, 0)], words=[],
                     night=lab.Night(fade_in=2.0, dark_seconds=3.0), work=work / name, dst=out / f"{name}.mp4", loop_seconds=16, breathe=br)
    c1 = resource.getrusage(resource.RUSAGE_CHILDREN)
    w, h = 320, 320
    x, y = int(max(0, min(1920 - w, light.x * 1920 - w / 2))), int(max(0, min(1080 - h, light.y * 1080 - h / 2)))
    res = {"seconds": round(tl.length, 1), "MB": round(rep.size / 1e6, 2), "cpu_s": round(c1.ru_utime + c1.ru_stime - c0.ru_utime - c0.ru_stime), **rep.summary}
    for tag, crop in (("whole", ""), ("lamp", f"crop={w}:{h}:{x}:{y},")):
        b = curve(out / f"{name}.mp4", crop)[90:-120]
        lin = [(v / 255) ** 2.2 for v in b]
        res[tag] = {"min": min(b), "max": max(b), "biggest_step_1_frame": max(abs(p - q) for p, q in zip(b, b[1:])),
                    "biggest_change_in_1s": max(abs(p - q) for p, q in zip(b, b[30:])), "luminance_swing_1s": round(max(abs(p - q) for p, q in zip(lin, lin[30:])), 3)}
    print(name, json.dumps(res), flush=True)
    demos.sheet(out / f"{name}.mp4", out / f"{name}_sheet.png", tl.length)
    for p in (work / name).rglob("*.mkv"): p.unlink()
