"""How the .srt behaves with two speakers, and what it costs for an hour. The hour is the same takes laid out again and again, so the
timing work is really done for 60 minutes of events; no hour of sound is mixed."""
import copy, re, resource, subprocess, sys, shutil
from pathlib import Path
from types import SimpleNamespace
import words, story, tales
from app.services import audio_mix, sound_clips, story_script
W = Path(__file__).parent / "work" / "srt"
TALK = tales.CAST + """
# Chapter 1: The ferry
@bed ambience "still water at night"
NARRATOR: The last ferry waited with its lamps turned low, and the rope sighed against the post.
MARA: Is there room for one more?
NARRATOR: The ferryman looked at the empty benches, every one of them, and pretended to count.
MARA: I can stand, you know. I have stood all day; an hour more will not hurt me, and I would so like to see the far side before the moon goes down.
NARRATOR: [softly] He laughed.
MARA: Good.
NARRATOR: And so they went, 3.5 miles in all, past Mr. Halvorsen's light, without another word between them until the chain rang on the landing.
"""
def cpu():
    a, b = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
    return a.ru_utime + a.ru_stime + b.ru_utime + b.ru_stime
def takes(script, where):
    """story.finished without the mix."""
    real = audio_mix.render_files; audio_mix.render_files = lambda *a, **k: {"files": {"m4a": {"path": "none"}}}
    try: return story.finished(script, "sleep", where)[:4]
    finally: audio_mix.render_files = real
def bad(lines):
    out = []
    for x, b in zip(re.split(r"\n\n", words.srt(lines)), lines):
        body = x.strip().split("\n")[2:]
        if len(body) > 2 or any(len(t) > 42 for t in body): out.append([len(t) for t in body])
    over = sum(a.end > b.start + 1e-6 for a, b in zip(lines, lines[1:]))
    return f"{len(lines)} captions, too wide {out[:6]} ({len(out)}), overlaps {over}, shortest {min(l.end-l.start for l in lines):.2f} s, longest {max(l.end-l.start for l in lines):.2f} s"
doc, clips, rows, tl = takes(TALK, W / "talk")
lines, how = words.story_captions(tl, clips)
print("two speakers", how, bad(lines)); print(words.srt(lines))
doc, clips, rows, tl = takes(tales.script(), W / "long")
big = copy.copy(tl); voice = [e for e in tl.events if e.kind == "voice"]; n = 0; big.events = []
import dataclasses
while n * tl.length < 3600:
    big.events += [dataclasses.replace(e, start=e.start + n * tl.length) for e in voice]; n += 1
c0 = cpu(); lines, how = words.story_captions(big, clips); text = words.srt(lines)
print(f"{n * tl.length / 60:.1f} min, {sum(e.dur for e in big.events)/60:.1f} min of voice:", how, bad(lines), f"{cpu()-c0:.1f} CPU s, {len(text.encode())/1000:.0f} kB,",
      f"python {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1000:.0f} MB, ffmpeg {resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss/1000:.0f} MB")
shutil.rmtree(W)
