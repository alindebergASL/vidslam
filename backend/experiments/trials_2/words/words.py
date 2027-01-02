"""TRIAL: words on a story's pictures. Three parts:

  times     when every line of a finished story is said, from what the app already has (story_captions), and the .srt
  drawing   a title card, a soft subtitle or a cover drawn on a picture with Pillow, with a soft shade behind the words that is exactly as
            strong as the contrast needs (shade_for) and no stronger
  states    those drawn pictures as extra states of story_compose: a picture with words is only another picture to dissolve to
"""
from __future__ import annotations

import functools
import math
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageStat

from app.services import caption_timing, captions

W, H = 1920, 1080
DEJAVU = "/usr/share/fonts/truetype/dejavu/"
# What the server has today (fonts-dejavu-core): the first that has every letter draws the title.
FONTS = {False: [DEJAVU + "DejaVuSerif.ttf", DEJAVU + "DejaVuSans.ttf"], True: [DEJAVU + "DejaVuSerif-Bold.ttf", DEJAVU + "DejaVuSans-Bold.ttf"]}
LIGHT_INK, DARK_INK = (240, 233, 218), (26, 24, 30)
WANT = 5.0  # drawn for 5:1, so 4.5:1 is left after the encoder


# ---------- times ----------


@dataclass
class Line:
    start: float
    end: float
    text: str
    speaker: str = ""
    chapter: int = 0


LINE_CHARS, LINES = 42, 2


def reading_lines(text: str, room: int = LINE_CHARS * LINES - 4) -> list[str]:
    """`text` cut for reading two lines at a time: at sentence ends, then where a clause ends, in parts of about the same size (the rule of
    captions.chunk_texts, which counts words, for a wide screen)."""
    out: list[str] = []
    sentence: list[str] = []

    def close() -> None:
        n = len(sentence)
        size = [0]
        for w in sentence:
            size.append(size[-1] + len(w) + 1)
        parts = max(1, math.ceil(size[-1] / room))
        ideal = size[-1] / parts
        best = [(0.0, 0)] + [(float("inf"), 0)] * n
        for k in range(1, n + 1):
            for i in range(k):
                c = size[k] - size[i] - 1
                if c > room and k - i > 1:
                    continue
                last = sentence[k - 1]
                cost = 0.9 + 6 * (max(0.0, ideal - c) / ideal) ** 2
                if k < n:
                    cost += 0 if captions.ends_clause(last) else 2.0 + (2.5 if last.lower() in captions._LEADS_ON else 0)
                if best[i][0] + cost < best[k][0]:
                    best[k] = (best[i][0] + cost, i)
        cuts, k = [], n
        while k:
            cuts.append(" ".join(sentence[best[k][1]:k]))
            k = best[k][1]
        out.extend(reversed(cuts))
        sentence.clear()

    for w in captions.spoken_units(text):
        sentence.append(w)
        if captions.ends_sentence(w):
            close()
    if sentence:
        close()
    # A very short sentence goes with its neighbour: alone it flashes by.
    joined: list[str] = []
    for t in out:
        if joined and (len(t) < 18 or len(joined[-1]) < 18) and len(joined[-1]) + 1 + len(t) <= room:
            joined[-1] += " " + t
        else:
            joined.append(t)
    return joined


MIN_SHOWN = 1.2


def story_captions(tl, clips: list, *, until: float = 1e9) -> tuple[list[Line], dict]:  # noqa: ANN001 (audio_mix.Timeline)
    """Every spoken line with its time in the finished file. audio_mix.timeline says where each take starts, to the millisecond; where the
    words are inside a take (up to 1800 characters, about two minutes) comes from caption_timing: the voice provider's own times when
    they were kept, else the pauses heard in the take. A take it can't read is spread by the length of its words."""
    text_of = {c.key: c.item.spoken_text for c in clips if c.kind == "voice"}
    lines: list[Line] = []
    how = {"takes": 0, "heard": 0, "spread": 0}
    for e in sorted((e for e in tl.events if e.kind == "voice"), key=lambda e: e.start):
        if e.start >= until:
            break
        text = " ".join(text_of[e.cue_key].split())
        cut = reading_lines(text)
        if not cut:
            continue
        how["takes"] += 1
        timed = caption_timing.follow(cut, caption_timing.spoken_words(text, Path(e.path)), opening=False)
        if timed is None:
            how["spread"] += 1
            timed = captions.chunks_to_timed(captions.chunk_script(text, e.dur, 12), e.dur)
        else:
            how["heard"] += 1
        who = "" if e.speaker in ("", "NARRATOR") else e.speaker
        lines += [Line(e.start + t.start, e.start + min(t.end, e.dur + 0.4), t.text, who, e.chapter) for t in timed]
    for a, b in zip(lines, lines[1:]):
        a.end = min(max(a.end, a.start + MIN_SHOWN), b.start) if b.start > a.start else a.end
    return lines, how


def two_lines(text: str) -> str:
    """At most two lines of about the same length, for the .srt."""
    if len(text) <= LINE_CHARS:
        return text
    words = text.split()
    cut = min(range(1, len(words)), key=lambda k: abs(len(" ".join(words[:k])) - len(" ".join(words[k:])))
              - (6 if captions.ends_clause(words[k - 1]) else 0)) if len(words) > 1 else 0
    return " ".join(words[:cut]) + "\n" + " ".join(words[cut:]) if cut else text


def srt(lines: Sequence[Line]) -> str:
    def ts(t: float) -> str:
        ms = int(round(max(0.0, t) * 1000))
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"

    out, before = [], ""
    for n, x in enumerate(lines, 1):
        who = f"{x.speaker.title()}: " if x.speaker and x.speaker != before else ""
        before = x.speaker
        out.append(f"{n}\n{ts(x.start)} --> {ts(x.end)}\n{two_lines(who + x.text)}\n")
    return "\n".join(out)


# ---------- letters ----------


def without_emoji(text: str) -> str:
    """The title without what a text font can't draw well: emoji, their joiners and skin tones. (They stay in the YouTube title.)"""
    def keep(ch: str) -> bool:
        o = ord(ch)
        return not (o >= 0x1F000 or 0x2600 <= o <= 0x27BF or 0x2B00 <= o <= 0x2BFF or 0xFE00 <= o <= 0xFE0F or o in (0x200D, 0x20E3)
                    or 0xE0000 <= o <= 0xE007F)

    out = re.sub(r" {2,}", " ", "".join(c for c in text if keep(c)).replace("\n", " ")).strip()
    return out if out == text.strip() else re.sub(r" ([,.:;!?])", r"\1", out).strip(" :;,-–—|")


@functools.lru_cache(maxsize=64)
def _font(path: str, px: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, px, layout_engine=ImageFont.Layout.RAQM)


@functools.lru_cache(maxsize=4096)
def _has(path: str, ch: str) -> bool:
    f = _font(path, 40)
    return bytes(f.getmask(ch)) != bytes(f.getmask("\uffff")) or f.getlength(ch) != f.getlength("\uffff")


def font_for(text: str, bold: bool = False, chain: Optional[list[str]] = None) -> Optional[str]:
    """The first font that has every letter of `text`; None when none has: then nothing is drawn, rather than a row of boxes."""
    letters = {c for c in text if not c.isspace() and unicodedata.category(c) not in ("Cf", "Mn", "Cc")}
    return next((p for p in (chain or FONTS[bold]) if all(_has(p, c) for c in letters)), None)


def rtl(text: str) -> bool:
    return next((unicodedata.bidirectional(c) in ("R", "AL") for c in text if unicodedata.bidirectional(c) in ("L", "R", "AL")), False)


_QUOTES = "\"'“”„«»‘’‹›"


@dataclass
class Block:
    """Laid-out lines: a mask of the letters and its size."""

    mask: Image.Image
    px: int
    lines: list[str]
    path: str


def _wrap(words: list[str], width, room: float, most: int) -> Optional[list[str]]:  # noqa: ANN001
    """The words in as few lines as fit, the lines as even as they can be."""
    for n in range(1, most + 1):
        best: dict[tuple[int, int], tuple[float, int]] = {(0, 0): (0.0, 0)}
        for k in range(1, n + 1):
            for j in range(1, len(words) + 1):
                for i in range(j):
                    if (k - 1, i) not in best:
                        continue
                    w = width(" ".join(words[i:j]))
                    if w > room:
                        continue
                    c = max(best[k - 1, i][0], w) if n > 1 else w
                    c += 0.15 * w * (words[j - 1].lower() in captions._LEADS_ON and j < len(words))
                    if (k, j) not in best or c < best[k, j][0]:
                        best[k, j] = (c, i)
        if (n, len(words)) in best:
            out, j = [], len(words)
            for k in range(n, 0, -1):
                i = best[k, j][1]
                out.append(" ".join(words[i:j]))
                j = i
            return out[::-1]
    return None


def lay_out(text: str, *, room: int, big: int, small: int, most: int, bold: bool = False, leading: float = 1.28, tall: int = H,
            chain: Optional[list[str]] = None, tracking: float = 0.0) -> Optional[Block]:
    """`text` as large as fits (`big` down to `small` pixels) in `most` lines of `room` pixels. Too long even at the smallest: cut at a
    word with "…". None when no font has its letters."""
    path = font_for(text, bold, chain)
    if path is None or not text:
        return None
    words = [w for w in text.split(" ") if w]
    lines, px = None, big
    while lines is None:
        f = _font(path, px)
        lines = _wrap(words, f.getlength, room, most)
        if lines and int(px * leading) * len(lines) > tall:
            lines = None
        if lines is None and px <= small:
            if len(words) == 1:  # one endless word: smaller still
                px = int(px * room / f.getlength(words[0]))
                small = min(small, px)
                continue
            words = words[:-1]
            words[-1] = words[-1].rstrip(".,;:!?…-–—") + "…"
            continue
        if lines is None:
            px = max(small, px - 4)
    f = _font(path, px)
    step, way = int(px * leading), "rtl" if rtl(text) else "ltr"
    mask = Image.new("L", (room + 2 * px, step * len(lines) + px))
    d = ImageDraw.Draw(mask)
    for n, t in enumerate(lines):
        x = mask.width / 2
        if t[0] in _QUOTES and t[-1] not in _QUOTES:  # a quote mark hangs out of the line, so the words look centred
            x += (-0.3 if way == "ltr" else 0.5) * f.getlength(t[0])
        elif t[-1] in _QUOTES and t[0] not in _QUOTES:
            x += (0.3 if way == "ltr" else -0.5) * f.getlength(t[-1])
        d.text((x, px / 2 + step * (n + 0.5)), t, font=f, fill=255, anchor="mm", direction=way)
    box = mask.getbbox()
    return Block(mask.crop((box[0], 0, box[2], mask.height)) if box else mask, px, lines, path)


# ---------- contrast ----------


_LIN = [(v / 255 / 12.92 if v / 255 <= 0.04045 else ((v / 255 + 0.055) / 1.055) ** 2.4) for v in range(256)]


def luminance(c: Sequence[int]) -> float:
    return 0.2126 * _LIN[c[0]] + 0.7152 * _LIN[c[1]] + 0.0722 * _LIN[c[2]]


def ratio(a: float, b: float) -> float:
    return (max(a, b) + 0.05) / (min(a, b) + 0.05)


def around(img: Image.Image, mask: Image.Image, at: tuple[int, int], reach: int = 9, most: int = 12000) -> list[tuple[int, int, int]]:
    """The picture's pixels under and right around the letters."""
    near = mask.filter(ImageFilter.MaxFilter(reach))
    bg = img.crop((at[0], at[1], at[0] + mask.width, at[1] + mask.height))
    # By place, not by colour: every nth pixel.
    got = [p for p, m in zip(bg.get_flattened_data(), near.get_flattened_data()) if m > 127]
    return got[::max(1, len(got) // most)]


def worst(pixels: list[tuple[int, int, int]], ink: tuple[int, int, int], keep: float = 0.99) -> float:
    """The contrast 99% of the pixels behind the letters reach."""
    li = luminance(ink)
    v = sorted(ratio(li, luminance(p)) for p in pixels)
    return v[int((1 - keep) * (len(v) - 1))] if v else 21.0


def shade_for(pixels: list[tuple[int, int, int]], ink: tuple[int, int, int], want: float = WANT) -> float:
    """How strong (0..1) the shade behind the words must be: to black under light ink, to white under dark ink."""
    to = 0 if luminance(ink) > 0.3 else 255
    if worst(pixels, ink) >= want:
        return 0.0
    lo, hi = 0.0, 1.0
    for _ in range(7):
        a = (lo + hi) / 2
        ok = worst([tuple(int(v + (to - v) * a) for v in p) for p in pixels], ink) >= want
        lo, hi = (lo, a) if ok else (a, hi)
    return hi


def pool(mask: Image.Image, px: int, size: tuple[int, int], at: tuple[int, int]) -> Image.Image:
    """A soft cloud the shape of the words: full behind the letters, gone about two letters further out. No box, no edge."""
    k = 8
    small = Image.new("L", (size[0] // k, size[1] // k))
    small.paste(mask.resize((max(1, mask.width // k), max(1, mask.height // k)), Image.BOX).point(lambda v: 255 if v > 8 else 0),
                (at[0] // k, at[1] // k))
    grow = max(3, int(px * 0.9 / k) | 1)
    soft = small.filter(ImageFilter.MaxFilter(grow)).filter(ImageFilter.MaxFilter(grow)).filter(ImageFilter.GaussianBlur(px * 0.62 / k))
    return soft.point(lambda v: min(255, int(v * 1.12))).resize(size, Image.BICUBIC)


@dataclass
class Put:
    """What was drawn, and how well it reads."""

    ink: tuple[int, int, int]
    shade: float
    before: float  # contrast without the shade
    after: float
    at: tuple[int, int]
    size: tuple[int, int]
    px: int
    lines: list[str]


def write(img: Image.Image, blocks: list[tuple[Block, tuple[int, int]]], *, ink: Optional[tuple[int, int, int]] = None,
          opacity: float = 1.0, want: float = WANT) -> tuple[Image.Image, Put]:
    """The blocks drawn on `img` in one ink with one shade behind them all. `ink` None: light or dark, whichever needs less shade."""
    img = img.convert("RGB")
    whole = Image.new("L", img.size)
    for b, at in blocks:
        whole.paste(255, at, b.mask)
    px = max(b.px for b, _ in blocks)
    x0, y0, x1, y1 = whole.getbbox()
    m = 2 * px
    box = (max(0, x0 - m), max(0, y0 - m), min(img.width, x1 + m), min(img.height, y1 + m))
    letters, part = whole.crop(box), img.crop(box)
    px_all = around(part, letters, (0, 0))
    inks = [ink] if ink else [LIGHT_INK, DARK_INK]
    # Dark ink only where it clearly reads better: light words are calmer on a picture that will get darker.
    need = [(shade_for(px_all, i, want) + (0.12 if i == DARK_INK else 0), i) for i in inks]
    ink = min(need)[1]
    a = min(1.0, min(need)[0] - (0.12 if ink == DARK_INK else 0))
    before = worst(px_all, ink)
    to = (0, 0, 0) if luminance(ink) > 0.3 else (255, 255, 255)
    cloud = pool(letters, px, letters.size, (0, 0))
    for _ in range(12):  # the cloud is a little thinner behind the outermost letters: made up for here
        out = part.copy()
        if a > 0:
            out.paste(to, (0, 0), cloud.point(lambda v, a=a: int(v * a + 0.5)))
        after = worst(around(out, letters, (0, 0)), ink)
        if after >= want or a >= 1.0:
            break
        a = min(1.0, max(a, 0.02) * 1.12)
    out.paste(ink, (0, 0), letters.point(lambda v: int(v * opacity)) if opacity < 1 else letters)
    res = img.copy()
    res.paste(out, box)
    b0, at0 = blocks[-1]
    return res, Put(ink, round(a, 2), round(before, 2), round(after, 2), (x0, y0), (x1 - x0, y1 - y0), b0.px, b0.lines)


# ---------- where the words go ----------


def lamp(img: Image.Image):  # noqa: ANN201
    """The picture's own small light (a window, a flame, the moon: lab.find_light), or None when the brightest place is simply the sky."""
    import story_video_lab as lab

    at = lab.find_light(img)
    g = img.convert("L").resize((96, 54), Image.BOX)
    h = g.histogram()
    px = g.load()
    x, y = int(at.x * 96), int(at.y * 54)
    top = max(px[i, j] for i in range(max(0, x - 1), min(96, x + 2)) for j in range(max(0, y - 1), min(54, y + 2)))
    wide = sum(h[int(top * 0.72):]) / (96 * 54)
    return at if wide < 0.03 else None


def small_lights(img: Image.Image, most: int = 2) -> list[tuple[float, float, float, float]]:
    """Boxes (0..1) round other small bright things on a dark picture (a moon, a far window): a letter touching one looks like a mistake."""
    g = img.convert("L").resize((96, 54), Image.BOX)
    ground = ImageStat.Stat(g).median[0]
    out = []
    for _ in range(most):
        top = g.getextrema()[1]
        if top < ground + 90:
            break
        i = g.tobytes().index(top)
        x, y = i % 96, i // 96
        out.append(((x - 3) / 96, (y - 4) / 54, (x + 4) / 96, (y + 5) / 54))
        g.paste(int(ground), (max(0, x - 6), max(0, y - 6), min(96, x + 7), min(54, y + 7)))
    return out


def quiet_place(img: Image.Image, size: tuple[int, int], *, light=None, margin: float = 0.06, keep_out: Sequence[tuple] = (),  # noqa: ANN001
                ink: Optional[tuple[int, int, int]] = None, level: float = 0.45) -> tuple[float, int, int]:
    """(cost, x, y): the corner of the calmest place (few edges, an even tone that suits the ink, away from the picture's own light) where a block of
    `size` fits. `keep_out`: boxes (0..1) it must not touch. Worked out on a 192x108 copy. The
    light itself (a window, a flame) is kept free: words on it hide what the picture is about."""
    if light is not None:
        its = (light.x - 0.055, light.y - 0.13, light.x + 0.055, light.y + 0.13)
        keep_out = [*keep_out, *small_lights(img), its]
    gw, gh = 192, 108
    g = img.convert("L").resize((gw, gh), Image.BOX)
    edges = g.filter(ImageFilter.FIND_EDGES)
    k = gw / img.width
    bw, bh = math.ceil(size[0] * k), math.ceil(size[1] * k)
    mx, my = int(gw * margin), int(gh * margin)
    best = None
    for y in range(my, max(my + 1, gh - my - bh + 1), 3):
        for x in range(mx, max(mx + 1, gw - mx - bw + 1), 3):
            box = (x, y, x + bw, y + bh)
            if any(x < b[2] * gw and x + bw > b[0] * gw and y < b[3] * gh and y + bh > b[1] * gh for b in keep_out):
                continue
            tone = ImageStat.Stat(g.crop(box))
            m, sd = tone.mean[0], tone.stddev[0]
            off = min(m, 1.3 * (255 - m)) if ink is None else (m if luminance(ink) > 0.3 else 255 - m)
            cost = 4.0 * ImageStat.Stat(edges.crop(box)).mean[0] + 1.2 * sd + 0.5 * off
            cost += 0.10 * abs(x + bw / 2 - gw / 2) + 0.12 * abs(y + bh / 2 - gh * level)
            if light is not None:
                dx = max(0.0, abs(light.x * gw - x - bw / 2) - bw / 2)
                dy = max(0.0, abs(light.y * gh - y - bh / 2) - bh / 2)
                cost += 5 * max(0.0, 11 - math.hypot(dx, dy))
            if best is None or cost < best[0]:
                best = (cost, x, y)
    if best is None and light is not None:  # no room beside the light
        c, x, y = quiet_place(img, size, margin=margin, keep_out=keep_out[:2], ink=ink, level=level)
        return c + 150, x, y
    if best is None:
        return 1e6, (img.width - size[0]) // 2, (img.height - size[1]) // 2
    return best[0], int(best[1] / k), int(best[2] / k)


_NUMBERED = re.compile(r"^\s*([^:\n]{1,24}?\d{1,3}|(?:chapter|part)\s+\w+|[IVXLC]{1,6})\s*[:.\-–—]\s+(.+)$", re.I | re.S)


def parted(title: str) -> tuple[str, str]:
    """("Chapter 3", "The lantern path") of a chapter's title; ("", title) when it has no number of its own. Works for any language that
    writes the number in figures ("Глава 3: ...")."""
    m = _NUMBERED.match(title)
    return (m.group(1).strip(), m.group(2).strip()) if m else ("", title.strip())


def title_card(img: Image.Image, title: str, *, light=None, ink=None, chain: Optional[list[str]] = None,  # noqa: ANN001
               want: float = WANT) -> Optional[tuple[Image.Image, Put]]:
    """A chapter's title on its picture, or None when nothing of it can be drawn (emoji only, or letters no font here has)."""
    small, big = parted(without_emoji(title))
    main = lay_out(big, room=1060, big=92, small=52, most=3, chain=chain) if big else None
    if main is None:
        return None
    over = lay_out(small, room=900, big=34, small=34, most=1, chain=chain) if small else None
    gap = -12
    h = main.mask.height + (over.mask.height + gap if over else 0)
    w = max(main.mask.width, over.mask.width if over else 0)
    # Not in the subtitle's place at the bottom.
    _, x, y = quiet_place(img, (w, h), light=light, ink=ink, keep_out=[(0, 0.80, 1, 1)])
    blocks = []
    if over:
        blocks.append((over, (x + (w - over.mask.width) // 2, y)))
        y += over.mask.height + gap
    blocks.append((main, (x + (w - main.mask.width) // 2, y)))
    return write(img, blocks, ink=ink, want=want)


def subtitle(img: Image.Image, text: str, *, ink=None, chain: Optional[list[str]] = None,  # noqa: ANN001
             want: float = WANT) -> Optional[tuple[Image.Image, Put]]:
    """One caption at the bottom: at most two lines, its last line always at the same height."""
    b = lay_out(without_emoji(text), room=1240, big=48, small=40, most=2, leading=1.36, chain=chain)
    if b is None:
        return None
    return write(img, [(b, ((img.width - b.mask.width) // 2, img.height - 70 - b.mask.height))], ink=ink, want=want)


# ---------- the cover ----------


def brighter(img: Image.Image, to: int = 48) -> Image.Image:
    """A night picture is a black rectangle in a list of videos: its middle tones up."""
    m = ImageStat.Stat(img.convert("L")).median[0]
    g = min(1.0, max(0.68, math.log(to / 255) / math.log(max(4, m) / 255))) if m < to else 1.0
    return img.point([int(255 * (v / 255) ** g + 0.5) for v in range(256)] * 3)


COVER_FAIR, COVER_SMALL = 100, 84  # pixels at 1280x720; 84 is a capital of 8 pixels in a list of videos


def cover(picture: Image.Image, title: str, *, light=None, chain: Optional[list[str]] = None, lift: bool = True,  # noqa: ANN001
          size: tuple[int, int] = (1280, 720)) -> tuple[Image.Image, Optional[Put]]:
    """The thumbnail: few, large, bold words beside the picture's light, where it is calmest. Tried wide and low, and narrow and high. The
    bottom right corner (the length) and the bottom edge (the red line of a half-watched video) stay free. A title that would be small
    is cut at its first colon or dash, then at a word."""
    img = picture.convert("RGB").resize(size, Image.LANCZOS)
    if lift:
        img = brighter(img)
    k = size[1] / 720

    def best(t: str) -> Optional[tuple[float, Block, int, int]]:
        found = None
        for room, most, top in ((1140, 2, 150), (1140, 2, 110), (900, 2, 150), (900, 2, 100), (700, 3, 150), (700, 3, 100), (560, 3, 130), (440, 4, 120)):
            b = lay_out(t, room=int(room * k), big=int(top * k), small=int(COVER_SMALL * k), most=most, bold=True, leading=1.14,
                        tall=int(520 * k), chain=chain)
            if b is None:
                return None
            cut = b.lines[-1].endswith("…") and not t.endswith("…")
            cost, x, y = quiet_place(img, (b.mask.width, b.mask.height), light=light, margin=0.045, level=0.42,
                                     keep_out=[(0.84, 0.80, 1, 1), (0, 0.95, 1, 1)])
            lost = 1 - sum(map(len, b.lines)) / max(1, len(t)) if cut else 0.0
            cost += 0.9 * max(0, 130 - b.px / k) + 100 * cut + 500 * lost + 90 * b.mask.width * b.mask.height / (size[0] * size[1])
            if found is None or cost < found[0]:
                found = (cost, b, x, y)
        return found

    text = without_emoji(title)
    got = best(text) if text else None
    if got is None:
        return img, None
    if got[1].px < COVER_FAIR * k or got[1].lines[-1].endswith("…") and not text.endswith("…"):
        head = re.split(r"\s*[:–—|(]\s*|\s+-\s+", text, maxsplit=1)[0].strip()
        if 3 <= len(head) < len(text):
            got = best(head) or got
    _, b, x, y = got
    return write(img, [(b, (x, y))], want=5.5)
