"""One sample: python run.py NAME. Prints CPU seconds (user+sys), peak memory and the size of an hour."""
import json, math, resource, subprocess, sys, time
from pathlib import Path
import story_video_lab as lab
import air
from story_video_lab import FPS
HERE = Path(__file__).parent; P = HERE / "pics"
ROOM = [[(0.560, 0.098), (0.702, 0.098), (0.702, 0.338), (0.560, 0.338)], [(0.717, 0.098), (0.875, 0.098), (0.875, 0.338), (0.717, 0.338)],
        [(0.560, 0.353), (0.702, 0.353), (0.702, 0.630), (0.560, 0.630)], [(0.717, 0.353), (0.875, 0.353), (0.875, 0.630), (0.717, 0.630)]]
BOX = [[(x0, y0), (x1, y0), (x1, y1), (x0, y1)] for x0, x1 in ((.222,.331),(.340,.443),(.452,.554),(.568,.668),(.684,.784)) for y0, y1 in ((.125,.458),(.490,.825))]
L = air.Look
SAMPLES = {
    "rain_valley_photo": L("v", P / "p66.png", "rain", amount=0.9, haze=0.06),
    "rain_lake_night": L("l", P / "lake.png", "rain", amount=0.8, lamp=True),
    "rain_behind_window_night": L("r", P / "room.png", "rain", amount=1.3, size=0.62, sway=-1.0, panes=ROOM, haze=0.05, lamp=True),
    "rain_behind_window_day_photo": L("w", P / "p208.png", "rain", amount=1.5, size=0.9, sway=-1.0, panes=BOX, haze=0.28),
    "snow_portrait_photo": L("s", P / "p260.png", "snow", sway=-1.0),
    "mist_trees_photo": L("m", P / "p95.png", "mist"),
    "mist_lake_night": L("ml", P / "lake.png", "mist", lamp=True),
    "fireflies_forest_night": L("f", P / "forest.png", "fireflies", lamp=True),
    "dust_candle_room": L("d", P / "room.png", "dust", sway=-1.0, lamp=True),
    "wet_pane_valley_photo": L("p", P / "p66.png", "pane", sway=0.5),
    "fallback_drift_only_cafe_photo": L("c", P / "p42.png", "none", sway=-1.0),
}
NOISE = {"rain": "anoisesrc=color=pink:amplitude=0.10", "snow": "anoisesrc=color=brown:amplitude=0.10", "pane": "anoisesrc=color=pink:amplitude=0.08"}


def cpu():
    a, b = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
    return a.ru_utime + a.ru_stime + b.ru_utime + b.ru_stime


def main(name, seconds=40.0, loop=24, piece=4):
    look = SAMPLES[name]; crf = 26 if look.air == "rain" else 22; phases = loop // piece; work = HERE / "work" / name; work.mkdir(parents=True, exist_ok=True)
    (HERE / "samples").mkdir(exist_ok=True)
    gop = FPS * piece; t0, c0 = time.monotonic(), cpu()
    m = air.make_master(look, work / "m", phases=phases, gop=gop)
    t1, c1 = time.monotonic(), cpu()
    gops = math.ceil(seconds / piece)
    night = lab.Night(fade_in=piece, dark_at=seconds - piece, dark_seconds=piece)
    plan = lab.make_plan(total=seconds, chapters=[(0.0, 0)], light=[1.0] * (gops + 1), dims=lab.dim_path(night, piece, gops, seconds), words=(),
                         phases=phases, gop=gop)
    todo = list(dict.fromkeys(plan))
    done = lab.encode(todo, [m], work / "enc", phases=phases, gop=gop, codec=lab.Codec(crf=crf))
    t2, c2 = time.monotonic(), cpu()
    src = NOISE.get(look.air, "anoisesrc=color=brown:amplitude=0.08")
    wav = work / "a.m4a"
    lab.ff(["-f", "lavfi", "-i", f"{src}:sample_rate=48000:duration={seconds}", "-af",
            f"lowpass=f=2600,aformat=channel_layouts=stereo,afade=t=in:d=2,afade=t=out:st={seconds-3}:d=3", "-c:a", "aac", "-b:a", "128k", str(wav)])
    dst = HERE / "samples" / f"{name}.mp4"
    lab.splice(plan, done, wav, seconds, dst)
    full = [r for r in todo if r.dim == (1.0, 1.0)]
    each = sum(len(done[r]) for r in full) / len(full)
    rep = dict(name=name, distinct=len(todo), master_cpu=round(c1 - c0, 1), master_wall=round(t1 - t0, 1), encode_cpu=round(c2 - c1, 1),
               encode_wall=round(t2 - t1, 1), crf=crf, encode_cpu_per_s=round((c2 - c1) / len(todo) / piece, 2), mbit=round(each * 8 / piece / 1e6, 2), hour_GB=round(each * 3600 / piece / 1e9, 2),
               py_mb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024, ffmpeg_mb=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024)
    print(json.dumps(rep), flush=True)
    with open(HERE / "numbers.jsonl", "a") as f: f.write(json.dumps(rep) + "\n")
    for p in (work / "m").glob("loop_*.mkv"): p.unlink()


if __name__ == "__main__":
    for n in sys.argv[1:]: main(n)
