"""Words in today's story video (story_compose) without a line of new FFmpeg: a picture with words on it is one more picture in `pictures`,
and putting words up or taking them down is one more State (a dissolve). Each picture-with-words is drawn once by words.py."""
import bisect
from dataclasses import dataclass
from pathlib import Path
from PIL import Image
import words
from app.services import renderer, story_compose as sc

FPS = renderer.FPS
SOFT, SLOW = 9, 36  # pictures a caption and a title take to come and go


@dataclass
class Title:
    start: float
    end: float
    text: str


def title_times(chapters: list[dict], lines: list, *, first=1.6, after=1.4, seconds=5.5) -> list[Title]:
    """When each chapter's title is up: after its picture has dissolved in. One that is still up when a caption changes leaves with that
    change, so nothing moves twice."""
    out = []
    for i, c in enumerate(chapters):
        a = first if i == 0 else float(c["start"]) + after
        b = min(a + seconds, float(c["end"]) - 2.0)
        near = [x.start for x in lines if a + 3.2 <= x.start <= b + 2.5]
        if near: b = min(near, key=lambda t: abs(t - b)) - 0.2  # with_words starts a caption 0.2 s early
        if b - a >= 3.0: out.append(Title(a, b, c["title"]))
    return out


def with_words(states: list, pictures: dict[str, Path], titles: list[Title], lines: list, folder: Path, end: int) -> tuple[list, dict, list]:
    """(states, pictures, what was drawn): the plan of story_compose.plan_states with the words as states of their own. Words wait while
    the picture itself dissolves."""
    busy = [(s.at, s.at + s.dissolve) for s in states]
    def free(f: int, length: int) -> int:
        for a, b in busy:
            if a - length < f < b: f = b
        return f
    marks: dict[int, int] = {}  # picture -> how long that change takes
    def up(a: float, b: float, length: int) -> tuple[int, int] | None:
        x, y = free(sc.frames_of(a), length), sc.frames_of(b)
        for s0, s1 in busy:  # gone before the next change of picture
            if x < s0 < y + length: y = s0 - length
        return (x, y) if y - x >= FPS and y + length < end else None
    shown = []
    for kind, seq, length in (("title", titles, SLOW), ("line", lines, SOFT)):
        for w in seq:
            # a caption's letters are there when its first word is: it starts to appear a little before
            got = up(w.start - (0.2 if kind == "line" else 0), w.end, length)
            if got:
                shown.append((kind, *got, w.text))
    cuts = sorted({f for _, a, b, _ in shown for f in (a, b)})
    groups: list[list[int]] = []
    for f in cuts:  # changes closer than a second become one, at the caption's moment when there is one
        if groups and f - groups[-1][0] < FPS: groups[-1].append(f)
        else: groups.append([f])
    spoken = {f for k, a, b, _ in shown if k == "line" for f in (a, b)}
    kept, after = [], {}
    for g in groups:
        f = next((x for x in g if x in spoken), g[0])
        kept.append(f); after[f] = g[-1]
    slow = {f for k, a, b, _ in shown if k == "title" for f in (a, b)}
    made, log, lamps = dict(pictures), [], {}
    starts = [s.at for s in states]
    def image(f: int) -> str:
        base = states[bisect.bisect_right(starts, f) - 1].image
        t = next((x for k, a, b, x in shown if k == "title" and a <= after[f] < b), "")
        c = next((x for k, a, b, x in reversed(shown) if k == "line" and a <= after[f] < b), "")
        if base == sc.BLACK or not (t or c): return base
        name = f"{base}~{t}~{c}"
        if name not in made:
            img = Image.open(pictures[base]).convert("RGB")
            if base not in lamps: lamps[base] = words.lamp(img)
            for text, draw in ((t, words.title_card), (c, words.subtitle)):
                if not text: continue
                r = draw(img, text, **({"light": lamps[base]} if draw is words.title_card else {}))
                if r is not None:
                    img, q = r; log.append((round(f / FPS, 2), "title" if draw is words.title_card else "line", q))
            made[name] = folder / f"words_{len(made):04d}.png"; img.save(made[name], compress_level=1)
        return made_name(name)
    def made_name(n): return n
    out = list(states); now = None
    for i, f in enumerate(kept):
        img = image(f)
        j = bisect.bisect_right([s.at for s in out], f) - 1
        if out[j].image == img: continue
        nxt = min([k for k in kept[i + 1:i + 2]] + [s.at for s in states if s.at > f] + [end])
        d = min(SLOW if any(abs(f - x) < FPS for x in slow) else SOFT, nxt - f)
        out.insert(j + 1, sc.State(f, img, d))
    return out, made, log
