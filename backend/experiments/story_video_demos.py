"""Makes the spike's demos (see story_video_lab.py).

    cd backend && PYTHONPATH=.:experiments python experiments/story_video_demos.py OUT [chapters light asleep cover long]

No AI and no network: the pictures are drawn (story_video_scenes), the voices
are FFmpeg's own flite, the script goes through the app's real parser and
timeline (story_script.parse, sound_clips.build, audio_mix.timeline)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import story_video_lab as lab
import story_video_scenes as scenes
from PIL import Image, ImageDraw, ImageFont

from app.services import audio_mix, sound_clips, story_script

HEAD = """@cast NARRATOR [center]: warm adult voice, close to the mic
@cast MARA [left]: adult woman in her thirties, low voice
"""
CHAPTERS = HEAD + """
# Chapter 1: The cabin by the lake
@bed ambience "still water and far away wind"
(pause 5)
The lake was so still that night, it held every star.
(pause 1)
# Chapter 2: A single candle
@bed ambience "soft rain on a window"
(pause 4)
Inside, Mara had lit one candle, and set it by the window.
(pause 1)
# Chapter 3: The lantern path
@bed ambience "night forest, a few crickets"
(pause 4)
And somewhere in the trees, a lantern was waiting for her.
(pause 3)
"""
LIGHT = HEAD + """
# Chapter 1: A single candle
(pause 2)
The rain had not stopped for three days.
(pause 3)
MARA: I don't mind it. It keeps the world outside.
(pause 2.5)
She drew her chair a little closer to the flame, and listened.
(pause 4)
MARA: There. Did you hear that?
(pause 5)
"""
ASLEEP = HEAD + """
# Chapter 1: The cabin by the lake
(pause 1.5)
Settle in now. There is nowhere else to be.
(pause 1)
The water is quiet, and the window is still lit.
(pause 1.2)
Let your shoulders grow heavy, and your breath grow slow.
(pause 1.5)
One by one, the stars go out over the hills.
(pause 10)
"""
VOICES = {"NARRATOR": "rms", "MARA": "slt"}
COLOURS = {"MARA": "&HB8D4FF&"}
FF = ["ffmpeg", "-y", "-nostdin", "-v", "error"]


def story(script: str, work: Path) -> tuple[story_script.StoryDoc, audio_mix.Timeline, Path, dict]:
    """A script voiced by flite and laid out by the app's own timeline."""
    work.mkdir(parents=True, exist_ok=True)
    doc = story_script.parse(script)
    clips, rows, by_text = sound_clips.build(doc), {}, {}
    for c in clips:
        if c.kind != "voice":
            continue
        text = " ".join(i.spoken_text for i in doc.items if i.key in c.item_keys)
        if text not in by_text:
            wav, note = work / f"line{len(by_text):02d}.wav", work / "line.txt"
            note.write_text(text)
            subprocess.run([*FF, "-f", "lavfi", "-i", f"flite=textfile={note}:voice={VOICES.get(c.item.speaker, 'rms')}", "-af",
                            "atempo=0.86,lowpass=f=3800,volume=0.8,aresample=48000,aecho=0.8:0.5:40:0.12", "-ac", "2", str(wav)], check=True)
            by_text[text] = SimpleNamespace(path=str(wav), duration_seconds=float(subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(wav)],
                capture_output=True, text=True, check=True).stdout))
        rows[c.key] = by_text[text]
    tl = audio_mix.timeline(doc, clips, rows)
    said = {c.key: " ".join(i.spoken_text for i in doc.items if i.key in c.item_keys) for c in clips}
    return doc, tl, mix(tl, work), said


def mix(tl: audio_mix.Timeline, work: Path) -> Path:
    """The voices over a low bed of wind (a stand-in for the app's mix)."""
    args, graph, names = [], [], []
    for n, e in enumerate(tl.events):
        args += ["-i", e.path]
        graph.append(f"[{n}:a]adelay={int(e.start * 1000)}:all=1[a{n}]")
        names.append(f"[a{n}]")
    k = len(tl.events)
    meta = work / "chapters.txt"
    meta.write_text(audio_mix.ffmetadata("Demo", audio_mix.chapter_list(tl)))
    args += ["-f", "lavfi", "-i", "anoisesrc=color=brown:amplitude=0.12:sample_rate=48000", "-f", "ffmetadata", "-i", str(meta)]
    graph.append(f"[{k}:a]lowpass=f=700,tremolo=f=0.12:d=0.4,aformat=channel_layouts=stereo[bed]")
    graph.append("".join(names) + f"[bed]amix=inputs={k + 1}:normalize=0:duration=longest,afade=t=in:d=1.5,"
                 f"afade=t=out:st={tl.length - 2.5}:d=2.5[out]")
    script = work / "mix.graph"
    script.write_text(";".join(graph))
    dst = work / "story.m4a"
    subprocess.run([*FF, *args, "-filter_complex_script", str(script), "-map", "[out]", "-map_metadata", str(k + 1), "-map_chapters", str(k + 1),
                    "-t", f"{tl.length:.3f}", "-c:a", "aac", "-b:a", "128k", str(dst)], check=True)
    return dst


def lines(tl: audio_mix.Timeline, said: dict, until: float = 1e9) -> list[lab.Words]:
    return [lab.Words(e.start, e.end + 0.7, said[e.cue_key], speaker="" if e.speaker == "NARRATOR" else e.speaker,
                      colour=COLOURS.get(e.speaker, "&HE6EEF2&")) for e in tl.events if e.kind == "voice" and e.end + 0.7 <= until]


def titles(tl: audio_mix.Timeline, at: float = 1.0, seconds: float = 5.0) -> list[lab.Words]:
    out = []
    for n, c in enumerate(tl.chapters, 1):
        name = c.title.split(":", 1)[-1].strip()
        out.append(lab.Words(c.start + at, c.start + at + seconds, name, "title", f"Chapter {n}"))
    return out


def sheet(video: Path, dst: Path, total: float, cols: int = 3, rows: int = 4) -> None:
    """Frames at even times with their time, one PNG."""
    w, h = 640, 360
    out = Image.new("RGB", (cols * w, rows * h))
    font = ImageFont.truetype(lab.SERIF, 20)
    for i in range(cols * rows):
        t = total * (i + 0.5) / (cols * rows)
        raw = subprocess.run([*FF, "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1", "-vf", f"scale={w}:{h}:flags=area,format=rgb24",
                              "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
        im = Image.frombytes("RGB", (w, h), raw)
        ImageDraw.Draw(im).text((10, 8), f"{t:.1f} s", font=font, fill=(170, 170, 170))
        out.paste(im, (i % cols * w, i // cols * h))
    out.save(dst)


def main(out: Path, which: list[str]) -> None:
    work = out / "work"
    work.mkdir(parents=True, exist_ok=True)
    pics = {}
    for name in ("lake", "room", "forest"):
        pics[name] = work / f"{name}.png"
        if not pics[name].exists():
            getattr(scenes, name)().save(pics[name])
    lake = lab.Look("lake", pics["lake"], "stars")
    room = lab.Look("room", pics["room"], "dust")
    forest = lab.Look("forest", pics["forest"], "fireflies")
    snow = lab.Look("snow", pics["lake"], "snow", amount=0.8)
    log = {}

    def one(name: str, script: str, looks: list, night: lab.Night, *, words, order=None, **kw) -> None:  # noqa: ANN001, ANN003
        doc, tl, audio, said = story(script, work / name)
        starts = [(c.start, (order or range(99))[n]) for n, c in enumerate(tl.chapters)]
        dst = out / f"{name}.mp4"
        rep = lab.render(audio=audio, total=tl.length, looks=looks, chapters=starts, words=words(tl, said), night=night, work=work / name,
                         dst=dst, **kw)
        log[name] = {"seconds": round(tl.length, 1), "MB": round(rep.size / 1e6, 1), **rep.summary,
                     **{f"t_{k}": round(v, 1) for k, v in rep.timings.items()}}
        (out / f"{name}.srt").write_text(lab.srt(lines(tl, said)))
        sheet(dst, out / f"{name}_sheet.png", tl.length)
        print(name, json.dumps(log[name]), flush=True)
        for p in (work / name).glob("m*_*/loop_*.mkv"):
            p.unlink()

    end = {"fade_in": 2.0, "dark_seconds": 3.0}
    if "chapters" in which:
        one("chapters", CHAPTERS, [lake, room, forest], lab.Night(**end), words=lambda tl, s: titles(tl, 1.5, 4.5), loop_seconds=16,
            dissolve=4.0, spot=(0.3, 0.3))
        for n, p in enumerate(lab.picture_prompts(story_script.parse(CHAPTERS)), 1):
            print(f"prompt {n}: {p}")
    if "light" in which:
        one("light", LIGHT, [lab.Look("room", pics["room"], "dust", depth=1.15)], lab.Night(**end), words=lambda tl, s: [], loop_seconds=16)
    if "asleep" in which:
        one("asleep", ASLEEP, [snow], lab.Night(fade_in=2.0, dim_from=7.0, dim_to_at=24.0, dim_level=0.36, dim_steps=17, dark_at=25.0,
                                               dark_seconds=6.0), words=lambda tl, s: lines(tl, s, 13.0), loop_seconds=16)
    if "cover" in which:
        for name, title in (("lake", "The Cabin by the Lake"), ("room", "A Single Candle"), ("forest", "The Lantern Path")):
            lab.cover(pics[name], title, "A sleep story · 1 hour", out / f"cover_{name}.jpg")
    if "long" in which:
        body = [ln for s in (CHAPTERS, LIGHT, ASLEEP) for ln in s.splitlines() if ln and ln[0] not in "@#(" and "Settle" not in ln]
        text, n = HEAD, 0
        for ch, title in enumerate(("The cabin by the lake", "A single candle", "The lantern path", "Snow on the water"), 1):
            text += f"\n# Chapter {ch}: {title}\n(pause 6)\n"
            for _ in range(27):
                text += body[n % len(body)] + f"\n(pause {(1.2, 2.5, 1.8, 4)[n % 4]})\n"
                n += 1
        one("long", text, [lake, room, forest, snow],
            lab.Night(fade_in=3.0, dim_from=240.0, dim_to_at=600.0, dim_level=0.35, dim_steps=5, breathe_until=240.0),
            words=lambda tl, s: titles(tl, 1.5, 5.0) + lines(tl, s, 60.0), loop_seconds=20)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), sys.argv[2:] or ["chapters", "light", "asleep", "cover"])
