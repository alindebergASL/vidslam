"""The finished files themselves: when the voice is heard in the MP4's own sound against the .srt, and whether the whole story's .srt reads well."""
import re, subprocess, pickle
from pathlib import Path
import words
from app.services.hook_lab import detect_silences
def rows(p):
    s = lambda x: sum(float(v) * k for v, k in zip(x.replace(",", ".").split(":"), (3600, 60, 1)))
    return [(s(a), s(b), t.strip()) for a, b, t in re.findall(r"(\S+) --> (\S+)\n(.*?)(?:\n\n|\Z)", Path(p).read_text(), re.S)]
for n in ("words_1_title_then_subtitles_then_none", "words_2_moving_picture", "words_3_bright_pictures"):
    # the bed lies 22 dB or more below the voice; a silence is where the voice is gone
    ends = [b for a, b in detect_silences(Path(f"samples/{n}.mp4"), noise_db=-27, min_seconds=.25)]
    got = []
    for a, b, t in rows(f"samples/{n}.srt"):
        near = min(ends, key=lambda e: abs(e - a), default=None)
        if near is not None and abs(near - a) < 1.0: got.append(round(a - near, 2))
    print(n, "caption start minus the voice's start after a pause (s):", got)
r = rows("samples/whole_story.srt"); cps = sorted(len(t.replace("\n", " ")) / (b - a) for a, b, t in r)
print("whole story:", len(r), "captions, until", r[-1][1], "s; characters a second: median", round(cps[len(cps) // 2], 1), "most", round(cps[-1], 1), "; shortest", round(min(b - a for a, b, _ in r), 2), "s, longest", round(max(b - a for a, b, _ in r), 2),
      "s; longest line", max(len(l) for *_, t in r for l in t.split("\n")), "; overlaps", sum(x[1] > y[0] + 1e-6 for x, y in zip(r, r[1:])), "; most lines", max(t.count("\n") + 1 for *_, t in r))
