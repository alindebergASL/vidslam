"""The cost of four minutes of subtitles and every title, on a whole story; the .srt of it; and what today's video costs without words."""
import json, math, resource, subprocess, sys, time, pickle
from pathlib import Path
import film, story, tales, words, test_blink_steady as tb
from app.services import renderer, story_compose as sc
renderer._video_args = tb.steady(20)
p = Path("work/long/story.pkl")
if not p.exists():
    t = time.process_time(); got = story.finished(tales.script(), "sleep", Path("work/long")); doc, clips, rows, tl, made, m4a = got
    p.write_bytes(pickle.dumps((clips, tl, made, m4a)))
clips, tl, made, m4a = pickle.loads(p.read_bytes())
what = sys.argv[1]; work = Path("work/long_v"); work.mkdir(exist_ok=True)
pics = ["lake", "room", "forest"]; pictures = {n: Path(f"pictures/{n}.png").resolve() for n in pics}
c = lambda who: (lambda r: r.ru_utime + r.ru_stime)(resource.getrusage(who))
if len(sys.argv) > 2:  # only the first seconds of the story, so that a run stays short
    cut = work / "cut.m4a"; subprocess.run([*story.FF, "-i", str(m4a), "-t", sys.argv[2], "-c", "copy", str(cut)], check=True); m4a = cut
total = sc.audio_seconds(m4a)
made["chapters"] = [c for c in made["chapters"] if c["start"] < total - 8]
base = sc.plan_states(total, [(x["start"], pics[i]) for i, x in enumerate(made["chapters"])])
a, b = c(resource.RUSAGE_SELF), c(resource.RUSAGE_CHILDREN)
lines, how = words.story_captions(tl, clips); t_lines = c(resource.RUSAGE_SELF) - a + c(resource.RUSAGE_CHILDREN) - b
Path("samples/whole_story.srt").write_text(words.srt(lines), encoding="utf-8")
until = float(sys.argv[2]) if len(sys.argv) > 2 else 240
shown = [x for x in lines if x.end <= until - 4]; a = c(resource.RUSAGE_SELF)
st, pc, log = (base, pictures, []) if what == "without" else film.with_words(base, pictures, film.title_times(made["chapters"], shown), shown, work, math.ceil(total * 30))
t_draw = c(resource.RUSAGE_SELF) - a
if what == "joined": sc.SHORTEST = sc.UNIT   # a caption's dissolve and its hold in one piece
if what == "units": sc.UNIT = 30
b, w = c(resource.RUSAGE_CHILDREN), time.monotonic()
final, said = sc.compose(audio=m4a, total=total, states=st, pictures=pc, scratch=work)
print(json.dumps(dict(what=what, story_s=round(total), takes=[round(e.dur) for e in tl.events if e.kind == "voice"], lines=len(lines), how=how, shown=len(shown), titles=sum(k == "title" for _, k, _ in log) and len(made["chapters"]), states=len(st), cpu_all_times=round(t_lines, 1),
    cpu_drawing=round(t_draw, 1), cpu_video=round(c(resource.RUSAGE_CHILDREN) - b, 1), wall=round(time.monotonic() - w, 1), mb=round(final.stat().st_size / 1e6, 1), png_mb=round(sum(x.stat().st_size for x in work.glob("words_*.png")) / 1e6),
    peak_mb=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024, contrast=[min((q.after for *_, q in log), default=None)], log=said[0])))
if what == "without" and len(made["chapters"]) > 1: print(subprocess.run(["./joins.sh", str(final), str(made["chapters"][1]["start"] + 1.6), str(made["chapters"][1]["start"] + 16), "4"], capture_output=True, text=True).stdout)
for x in work.glob("*"): x.unlink()
