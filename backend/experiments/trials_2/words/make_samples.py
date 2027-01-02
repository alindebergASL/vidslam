"""The samples: real story audio (story.py) under story_compose's own video, with the words as states."""
import json, resource, subprocess, sys, time
from pathlib import Path
import film, story, tales, words
from app.services import renderer, story_compose as sc
import test_blink_steady
renderer._video_args = test_blink_steady.steady(20)  # a caption's change must not make the picture blink (test_blink.py)
from PIL import Image, ImageDraw, ImageFont

def cpu():
    a, b = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
    return a.ru_utime + a.ru_stime, b.ru_utime + b.ru_stime

def make(name, made, tl, clips, m4a, pics, *, total, words_until, dark=None, night=False, titles=True, script_lines=None):
    work = Path(f"work/{name}"); work.mkdir(parents=True, exist_ok=True)
    audio = work / "cut.m4a"
    subprocess.run([*story.FF, "-i", str(m4a), "-t", str(total), "-c", "copy", str(audio)], check=True)
    total = sc.audio_seconds(audio)
    t0, c0 = time.monotonic(), cpu()
    lines, how = words.story_captions(tl, clips)
    c1 = cpu()
    Path("samples").mkdir(exist_ok=True); Path(f"samples/{name}.srt").write_text(words.srt(lines), encoding="utf-8")
    chapters = [(c["start"], pics[i % len(pics)]) for i, c in enumerate(made["chapters"])]
    pictures = {p: Path(f"pictures/{p}.png").resolve() for p in pics}
    base = sc.plan_states(total, chapters, dark_after=dark, night=night)
    import math
    shown = [x for x in lines if x.end <= words_until]
    tt = film.title_times([{**c, "end": min(c["end"], total)} for c in made["chapters"] if c["start"] < total - 6], shown) if titles else []
    st, pc, log = film.with_words(base, pictures, tt, shown, work, math.ceil(total * 30))
    c2 = cpu()
    final, said = sc.compose(audio=audio, total=total, states=st, pictures=pc, scratch=work)
    c3 = cpu(); dst = Path(f"samples/{name}.mp4"); final.replace(dst)
    rep = dict(sample=name, seconds=round(total, 1), captions=how, lines_shown=len(shown), titles=len(tt), states_without_words=len(base), states=len(st), pictures_drawn=len(pc) - len(pictures),
               cpu_times=round(sum(c1) - sum(c0), 1), cpu_drawing=round(sum(c2) - sum(c1), 1), cpu_video=round(sum(c3) - sum(c2), 1), wall=round(time.monotonic() - t0, 1),
               peak_ffmpeg_mb=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024, peak_python_mb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024,
               mb=round(dst.stat().st_size / 1e6, 2), worst_contrast=min((q.after for *_, q in log), default=None), strongest_shade=max((q.shade for *_, q in log), default=None), log=said[0])
    print(json.dumps(rep), flush=True)
    for p in work.glob("piece_*"): p.unlink()
    return rep, st, log

def sheet(video, dst, times, cols=4, w=480):
    h = w * 9 // 16; rows = -(-len(times) // cols); im = Image.new("RGB", (cols * w, rows * h)); f = ImageFont.truetype(words.DEJAVU + "DejaVuSans.ttf", 14)
    for i, t in enumerate(times):
        raw = subprocess.run([*story.FF, "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1", "-vf", f"scale={w}:{h}:flags=area:in_color_matrix=bt709,format=rgb24", "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
        fr = Image.frombytes("RGB", (w, h), raw); ImageDraw.Draw(fr).text((6, 4), f"{t:.1f} s", font=f, fill=(200, 200, 200), stroke_width=1, stroke_fill=(0, 0, 0)); im.paste(fr, (i % cols * w, i // cols * h))
    im.save(dst)

if __name__ == "__main__":
    which = sys.argv[1:] or ["quiet"]
    if "quiet" in which:
        S = tales.CAST + """
# Chapter 1: The cabin by the lake
@bed ambience "still water at night"
The lake was so still that night, it held every star.
On the far shore, where the reeds grow tall, somebody had left a lamp in the window.
MARA: I know that light.
She let the boat drift, and the light lay on the water like a long, slow road.
(pause 1)
# Chapter 2: A single candle
Inside it smelled of wax and apples and old rope. She lit one candle, and set it by the window.
"""
        doc, clips, rows, tl, made, m4a = story.finished(S, "sleep", Path("work/a1"))
        r = make("words_1_title_then_subtitles_then_none", made, tl, clips, m4a, ["lake", "room"], total=36, words_until=22)
        sheet("samples/words_1_title_then_subtitles_then_none.mp4", "stills/sample_1_sheet.png", [0.8, 2.0, 2.9, 4, 6.7, 6.9, 8, 12, 13.6, 17, 20.7, 21.1, 24, 25.6, 28, 33])
    if "bright" in which:
        S = tales.CAST + """
# Chapter 1: Home
@bed ambience "wind over snow"
In the morning the whole world was white, and the sea beside it was very blue.
Nobody had walked there yet. She stood at the edge of the snow for a while, and was glad of it.
(pause 1)
# Chapter 2: “Don’t wake the sea,” she said
By noon the clouds had lifted off the mountain, and the grass was green below.
She sat down among the stones, where it was warm.
"""
        doc, clips, rows, tl, made, m4a = story.finished(S, "cozy", Path("work/a3"))
        made["chapters"][0]["title"] = "Home"
        r = make("words_3_bright_pictures", made, tl, clips, m4a, ["maine", "alps"], total=min(38, made["duration"]), words_until=60)
        sheet("samples/words_3_bright_pictures.mp4", "stills/sample_3_sheet.png", [x + .6 for x in (0, 2, 4, 7, 10, 12, 14, 16, 18, 20, 22, 24, 26, 27, 28, 29)])
    if "titles" in which:
        T = [("Goodnight, little lake 🌙✨", "lake"), ("Глава 3: Тихий снег над Онежским озером", "snowday"), ("פרק 5: המגדלור של Skagen, 1912", "berck"), ("الفصل 3: البيت القريب من البحيرة", "schroon"),
             ("Chapter 12: In which the old lighthouse keeper finally writes the letter he has been putting off for thirty-one winters", "wintersky")]
        ch = [dict(index=i, title=t, start=7.5 * i, end=7.5 * (i + 1)) for i, (t, _) in enumerate(T)]
        Path("work/a4").mkdir(exist_ok=True)
        subprocess.run([*story.FF, "-f", "lavfi", "-i", "anoisesrc=color=brown:amplitude=0.1:sample_rate=48000:d=37.5", "-af", "lowpass=f=500,afade=t=in:d=2,afade=t=out:st=35:d=2.5", "-ac", "2", "-c:a", "aac", "-b:a", "96k", "work/a4/a.m4a"], check=True)
        from app.services import audio_mix
        r = make("words_4_titles_of_every_kind", {"chapters": ch}, audio_mix.Timeline([], [], 37.5), [], Path("work/a4/a.m4a"), [p for _, p in T], total=37.5, words_until=0)
        Path("samples/words_4_titles_of_every_kind.srt").unlink()
        sheet("samples/words_4_titles_of_every_kind.mp4", "stills/sample_4_sheet.png", [4.5, 7.6, 12, 19.5, 27, 32.8], cols=3)
