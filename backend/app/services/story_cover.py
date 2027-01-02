"""The cover of a story's video with words on it: the story's name drawn on
the first picture (the one the video's maker saved as its thumbnail).

Drawn with Pillow only: the video is never opened or made again. The bare
picture is kept next to the cover (`render_<id>.plain.jpg`) from the first
time words are put on it, so each cover starts from it and "no words" brings
it back byte for byte."""
from __future__ import annotations

import functools
import io
import os
import re
import shutil
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageStat, features

SIZE = (1280, 720)
PLACES = ("auto", "top", "middle", "bottom")
MAX_WORDS = 120  # characters

# A book face first (narrow: a long name fits whole), then DejaVu, which has
# many more letters. The first one that has every letter draws all of them.
FONTS = (
    "/usr/share/fonts/truetype/crosextra/Caladea-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)
BIG, SMALL = 140, 72  # pixels; the smallest still reads in a list
LEAST = 24  # for one very long word
LEADING = 1.14
MOST_LINES = 3
# (pixels a line may be wide, its largest letters)
SHAPES = ((1120, BIG), (860, BIG), (600, 124))
TALL = 440
TOP, BOTTOM, SIDE = 48, 590, 64  # the words stay inside; below BOTTOM sites print the length
LIGHT_INK, DARK_INK = (246, 240, 226), (24, 22, 30)
CONTRAST = 4.5
DRAW_FOR = 5.0  # a little more than needed: JPEG takes some


class CoverError(ValueError):
    """Words that can't be drawn; the message is for the person."""


@dataclass
class Cover:
    jpeg: bytes
    cut: bool  # the words didn't fit and end in "…"
    contrast: float
    box: tuple[int, int, int, int]  # where the words are


# ---------- the words ----------

_NUMBER = re.compile(
    r"^\s*(?:(?:[^\W\d_]+\s+){0,3}[#№]?\s*\d{1,3}"
    r"|(?:chapter|part|episode|night|story)\s+(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|[ivx]+))"
    r"\s*(?:[:|.·]|\s[-–—])\s+(?=\S)", re.I)


def _emoji(c: str) -> bool:
    o = ord(c)
    return (unicodedata.category(c) in ("Cs", "Co") or (unicodedata.category(c) == "So" and o >= 0x2190) or 0x1F000 <= o <= 0x1FAFF or 0xFE00 <= o <= 0xFE0F
            or 0xE0000 <= o <= 0xE007F or o in (0x200D, 0x20E3))


def tidy(words: str) -> str:
    """One line, without emoji (the fonts have none)."""
    text = "".join("" if _emoji(c) else " " if unicodedata.category(c) == "Cc" else c for c in words or "")
    return " ".join(text.split())


def name_only(title: str) -> str:
    """"Episode 12: The Sleepy Fox" → "The Sleepy Fox": in a list of covers
    the number says the least. The title itself when nothing else is left."""
    text = tidy(title)
    rest = _NUMBER.sub("", text, count=1).strip()
    return (rest if any(c.isalpha() for c in rest) else text)[:MAX_WORDS].strip()


@functools.lru_cache(maxsize=128)
def _font(path: str, px: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, px)


@functools.lru_cache(maxsize=4096)
def _has(path: str, ch: str) -> bool:
    """Whether the font has this letter, not the box it shows for one it lacks."""
    f = _font(path, 40)
    return bytes(f.getmask(ch)) != bytes(f.getmask("\uffff")) or f.getlength(ch) != f.getlength("\uffff")


def _letters(text: str) -> list[str]:
    return [c for c in dict.fromkeys(text) if not c.isspace() and unicodedata.category(c) not in ("Cf", "Mn")]


def _font_for(text: str) -> str:
    there = [p for p in FONTS if Path(p).is_file()]
    if not there:
        raise CoverError("The fonts for covers aren't installed on this server")
    missing: list[str] = []
    for path in there:
        missing = [c for c in _letters(text) if not _has(path, c)]
        if not missing:
            return path
    raise CoverError(f"These letters can't be drawn on a cover: {' '.join(missing[:8])}. Try other words.")


def _right_to_left(text: str) -> bool:
    ways = (unicodedata.bidirectional(c) for c in text)
    return next((w != "L" for w in ways if w in ("L", "R", "AL")), False)


def _wrap(words: list[str], width, room: float, most: int) -> Optional[list[str]]:  # noqa: ANN001
    """The words in as few lines as fit, as even as they can be."""
    if width(" ".join(words)) > room * most:
        return None
    wide = functools.cache(lambda i, j: width(" ".join(words[i:j])))
    for n in range(1, most + 1):
        best: dict[tuple[int, int], tuple[float, list[str]]] = {(0, 0): (0.0, [])}
        for k in range(1, n + 1):
            for j in range(k, len(words) + 1):
                for i in range(k - 1, j):
                    if (k - 1, i) not in best:
                        continue
                    w = wide(i, j)
                    if w > room:
                        continue
                    widest = max(best[k - 1, i][0], w)
                    if (k, j) not in best or widest < best[k, j][0]:
                        best[k, j] = (widest, [*best[k - 1, i][1], " ".join(words[i:j])])
        if (n, len(words)) in best:
            return best[n, len(words)][1]
    return None


def _lay_out(text: str, path: str, room: int, big: int) -> Optional[tuple[Image.Image, int, bool]]:
    """(the letters as a mask, their size, whether the end was cut off): as
    large as fits in the room. None when a word is too long for it."""
    words, px, cut = text.split(" "), big, False
    # One very long word: everything smaller, rather than without it.
    widest = max(_font(path, SMALL).getlength(w + "…") for w in words)
    small = SMALL if widest <= room else int(SMALL * room / widest) - 1
    if small < LEAST:
        return None
    while True:
        f = _font(path, px)
        lines = _wrap(words, f.getlength, room, MOST_LINES)
        if lines and int(px * LEADING) * len(lines) <= TALL:
            break
        if px > small:
            px = max(small, px - 4)
        elif len(words) > 1:
            words, cut = words[:-1], True
            words[-1] = words[-1].rstrip(".,;:!?…-–—") + "…"
        else:
            return None
    step = int(px * LEADING)
    mask = Image.new("L", (room + 2 * px, step * len(lines) + px))
    d = ImageDraw.Draw(mask)
    way = {"direction": "rtl"} if _right_to_left(text) else {}
    for n, line in enumerate(lines):
        d.text((mask.width / 2, px / 2 + step * (n + 0.5)), line, font=f, fill=255, anchor="mm", **way)
    return mask.crop(mask.getbbox() or (0, 0, 1, 1)), px, cut


# ---------- where they go ----------


def _bright_spots(small: Image.Image) -> Image.Image:
    """A lit window, a flame, the moon: small and much brighter than the
    picture. Words on one hide what the picture is about."""
    middle = ImageStat.Stat(small).median[0]
    spots = small.point(lambda v: 255 if v > middle + 80 else 0)
    if ImageStat.Stat(spots).mean[0] > 255 * 0.05:  # a bright sky, not a lamp
        return Image.new("L", small.size)
    return spots.filter(ImageFilter.MaxFilter(11))


def _places(size: tuple[int, int], place: str) -> list[tuple[int, int]]:
    w, h = size
    xs = sorted({SIDE, (SIZE[0] - w) // 2, SIZE[0] - SIDE - w})
    ys = {"top": TOP, "middle": max(TOP, min(BOTTOM - h, (SIZE[1] - h) // 2)), "bottom": BOTTOM - h}
    return [(max(0, x), max(0, y)) for y in (ys.values() if place == "auto" else [ys[place]]) for x in xs]


def _best(img: Image.Image, text: str, path: str, place: str) -> tuple[Image.Image, int, tuple[int, int], bool]:
    """The layout and place where the picture is calmest and the words are
    large and whole. (mask, letter size, corner, cut)"""
    k = 8
    grey = img.convert("L").resize((SIZE[0] // k, SIZE[1] // k), Image.BOX)
    edges, spots = grey.filter(ImageFilter.FIND_EDGES), _bright_spots(grey)
    found = None
    for room, big in SHAPES:
        laid = _lay_out(text, path, room, big)
        if laid is None:
            continue
        mask, px, cut = laid
        for x, y in _places(mask.size, place):
            box = (x // k, y // k, max(x // k + 1, (x + mask.width) // k), max(y // k + 1, (y + mask.height) // k))
            tone = ImageStat.Stat(grey.crop(box))
            m = tone.mean[0]
            cost = (4.0 * ImageStat.Stat(edges.crop(box)).mean[0] + 1.2 * tone.stddev[0] + 0.5 * min(m, 1.3 * (255 - m))
                    + 2.0 * ImageStat.Stat(spots.crop(box)).mean[0] + 1.6 * max(0, 124 - px) + 600 * cut)
            if found is None or cost < found[0]:
                found = (cost, mask, px, (x, y), cut)
    if found is None:
        raise CoverError("One of these words is too long for a cover. Try other words.")
    return found[1:]


# ---------- contrast, and the drawing ----------

_LINEAR = [(v / 255 / 12.92 if v / 255 <= 0.04045 else ((v / 255 + 0.055) / 1.055) ** 2.4) for v in range(256)]


def _luminance(c) -> float:  # noqa: ANN001 — three colour values
    return 0.2126 * _LINEAR[c[0]] + 0.7152 * _LINEAR[c[1]] + 0.0722 * _LINEAR[c[2]]


def _behind(img: Image.Image, letters: Image.Image, *more: Image.Image) -> list[tuple]:
    """Some thousand pixels of the picture under and right around the
    letters; with `more`, a mask's value at each as well."""
    x0, y0, x1, y1 = letters.getbbox() or (0, 0, 1, 1)
    box = (max(0, x0 - 5), max(0, y0 - 5), min(img.width, x1 + 5), min(img.height, y1 + 5))
    near = letters.crop(box).filter(ImageFilter.MaxFilter(9)).tobytes()
    raw, rest = img.crop(box).tobytes(), [m.crop(box).tobytes() for m in more]
    at = [i for i, m in enumerate(near) if m > 127]
    return [(*raw[3 * i:3 * i + 3], *(m[i] for m in rest)) for i in at[::max(1, len(at) // 4000)]]


def _reads(pixels: list[tuple], ink: tuple[int, int, int]) -> float:
    """The contrast (as in WCAG) the ink has on 99% of the pixels."""
    own = _luminance(ink)
    got = sorted((max(own, v) + 0.05) / (min(own, v) + 0.05) for v in map(_luminance, pixels))
    return got[len(got) // 100] if got else 21.0


def contrast(img: Image.Image, letters: Image.Image, ink: tuple[int, int, int]) -> float:
    return _reads(_behind(img, letters), ink)


def _cloud(letters: Image.Image, px: int) -> Image.Image:
    """A soft shade around the words: full behind them, no edge anywhere."""
    k = 8
    small = letters.resize((letters.width // k, letters.height // k), Image.BOX).point(lambda v: 255 if v > 8 else 0)
    grow = max(3, int(px * 0.9 / k) | 1)
    small = small.filter(ImageFilter.MaxFilter(grow)).filter(ImageFilter.MaxFilter(grow))
    small = small.filter(ImageFilter.GaussianBlur(px * 0.8 / k)).point(lambda v: min(255, int(v * 1.2)))
    return small.resize(letters.size, Image.BICUBIC)


def _shaded(img: Image.Image, cloud: Image.Image, strength: float, ink: tuple[int, int, int]) -> Image.Image:
    out = img.copy()
    if strength > 0:
        out.paste((0, 0, 0) if ink == LIGHT_INK else (255, 255, 255), (0, 0), cloud.point(lambda v: int(v * strength + 0.5)))
    return out


def _strength(pixels: list[tuple], ink: tuple[int, int, int]) -> float:
    """The weakest shade that leaves enough contrast (`pixels`: with the
    cloud's value at each)."""
    to = 0 if ink == LIGHT_INK else 255

    def enough(a: float) -> bool:
        return _reads([tuple(int(v + (to - v) * a * c / 255) for v in rgb) for *rgb, c in pixels], ink) >= DRAW_FOR

    if enough(0.0):
        return 0.0
    lo, hi = 0.0, 1.0
    for _ in range(6):
        mid = (lo + hi) / 2
        lo, hi = (lo, mid) if enough(mid) else (mid, hi)
    return hi


def draw(picture: Path, words: str, place: str = "auto") -> Cover:
    """The picture with the words on it, as a JPEG. CoverError when they
    can't be drawn."""
    text = tidy(words)
    if not text:
        raise CoverError("Type the words for the cover")
    if len(text) > MAX_WORDS:
        raise CoverError(f"At most {MAX_WORDS} letters fit on a cover")
    path = _font_for(text + "…")
    if _right_to_left(text) and not (features.check("raqm") and features.check("fribidi")):
        raise CoverError("This server can't draw words that are read from right to left")
    with Image.open(picture) as src:
        img = src.convert("RGB")
    if img.size != SIZE:
        img = img.resize(SIZE, Image.LANCZOS)
    mask, px, at, cut = _best(img, text, path, place)
    letters = Image.new("L", SIZE)
    letters.paste(mask, at)
    cloud = _cloud(letters, px)
    pixels = _behind(img, letters, cloud)
    light, dark = (_strength(pixels, ink) for ink in (LIGHT_INK, DARK_INK))
    # Dark letters only where they need clearly less help.
    ink, strength = (LIGHT_INK, light) if light <= dark + 0.12 else (DARK_INK, dark)
    out = _shaded(img, cloud, strength, ink)
    reads = contrast(out, letters, ink)
    out.paste(ink, (0, 0), letters)
    data = io.BytesIO()
    out.save(data, format="JPEG", quality=90)
    return Cover(data.getvalue(), cut, round(reads, 2), letters.getbbox())


# ---------- the files ----------


def plain_path(thumbnail: Path) -> Path:
    """Where the picture without words is kept: render_12.plain.jpg."""
    return thumbnail.with_name(f"{thumbnail.stem}.plain.jpg")


def bare(thumbnail: Path) -> Path:
    """The picture without words, whether or not there are some now."""
    plain = plain_path(thumbnail)
    return plain if plain.is_file() else thumbnail


def _put(data: bytes, to: Path) -> None:
    """Written beside it and moved over it: an upload that reads the cover
    meanwhile gets the whole old one or the whole new one."""
    part = to.with_name(f".{to.name}.{uuid.uuid4().hex}")
    try:
        part.write_bytes(data)
        os.replace(part, to)
    finally:
        part.unlink(missing_ok=True)


def keep_plain(thumbnail: Path) -> Path:
    """The bare picture, kept aside before words first go on the cover.
    Linked, which fails when it is already there: of two saves at once the
    second can't keep the first one's cover as the bare picture."""
    plain = plain_path(thumbnail)
    try:
        os.link(thumbnail, plain)
    except FileExistsError:
        pass
    except OSError:  # a disk without links
        if not plain.exists():
            part = plain.with_name(f".{plain.name}.{uuid.uuid4().hex}")
            shutil.copyfile(thumbnail, part)
            os.replace(part, plain)
    return plain


def use(thumbnail: Path, jpeg: Optional[bytes]) -> None:
    """Make `jpeg` the cover; None: the picture without words again."""
    plain = keep_plain(thumbnail)
    _put(plain.read_bytes() if jpeg is None else jpeg, thumbnail)
