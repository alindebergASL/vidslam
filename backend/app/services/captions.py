from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ..schemas.storyboard import CaptionChunk

# The end of a spoken sentence or clause, on the word before the pause.
SENTENCE_END = re.compile(r"""[.!?…][.!?…"'”’»)\]]*[-–—]*$""")
CLAUSE_END = re.compile(r"""[,;:–—-]["'”’»)\]]*[-–—]*$""")
# Words that belong to the next one: a caption doesn't end on them.
_LEADS_ON = frozenset("a an the and or but of to in on at by for from with my your his her its our their this that is are "
                      "was were be i".split())
_ABBREVIATION = re.compile(r"^(?:mr|mrs|ms|dr|prof|st|vs|etc|e\.g|i\.e|[a-z])\.$", re.I)


def has_words(text: str) -> bool:
    """Something in it is said: not only an emoji or a dash."""
    return any(ch.isalnum() for ch in text)


def spoken_units(text: str) -> list[str]:
    """The text's words, each with the emoji or lone dash after it (before
    it, at the start): those aren't said on their own. ["👇"] when there
    is nothing else."""
    out: list[str] = []
    ahead = ""
    for w in text.split():
        if has_words(w):
            out.append(ahead + w)
            ahead = ""
        elif out:
            out[-1] += " " + w
        else:
            ahead += w + " "
    return out or ([ahead.strip()] if ahead else [])


def _said(unit: str) -> str:
    """The word itself, without the emoji around it."""
    return next((w for w in unit.split() if has_words(w)), unit)


def ends_sentence(word: str) -> bool:
    word = _said(word)
    return bool(SENTENCE_END.search(word)) and not _ABBREVIATION.match(word)


def ends_clause(word: str) -> bool:
    return bool(CLAUSE_END.search(word) or CLAUSE_END.search(_said(word)))


def word_weight(word: str) -> float:
    """About how long a word takes to say, in letters: a digit is a word of
    its own ("7" is "seven")."""
    return 1.0 + sum(4.0 if c.isdigit() else 1.0 for c in word if c.isalnum())


def _cut_cost(words: list[str], ideal: int) -> float:
    """How badly these words read as one caption."""
    cost = 0.4 * max(ideal - len(words), 0) ** 2 + (2.0 if len(words) == 1 else 0.0)
    cost += 0.6 * sum(1 for w in words[:-1] if ends_clause(w))  # rather cut at the comma
    if ends_sentence(words[-1]) or ends_clause(words[-1]):
        return cost
    last = _said(words[-1])
    return cost + (2.0 if last.lower() in _LEADS_ON or _ABBREVIATION.match(last) else 1.0)


def chunk_texts(script: str, max_words: int = 5) -> list[str]:
    """The script as caption texts of at most `max_words` words. A caption
    ends where a sentence does. A longer sentence is cut where it reads
    best: at a comma, into parts of about the same size, not after "the" or
    "a". A one-word sentence joins the next one: alone it would only flash
    by. An emoji stays with the word before it."""
    sentences: list[list[str]] = [[]]
    for w in spoken_units(script):
        sentences[-1].append(w)
        if len(sentences[-1]) > 1 and ends_sentence(w):
            sentences.append([])
    out: list[str] = []
    ideal = max(max_words - 1, 1)
    for words in sentences:
        # best[k]: the cheapest way to cut the first k words, and its last cut.
        best: list[tuple[float, int]] = [(0.0, 0)]
        for k in range(1, len(words) + 1):
            best.append(min((best[i][0] + _cut_cost(words[i:k], ideal), i) for i in range(max(0, k - max_words), k)))
        cuts, k = [], len(words)
        while k > 0:
            cuts.append((best[k][1], k))
            k = best[k][1]
        out += [" ".join(words[a:b]) for a, b in reversed(cuts)]
    return out


def chunk_script(script: str, total_seconds: float, max_words: int = 5) -> list[CaptionChunk]:
    """Split a script into mobile-friendly caption chunks (chunk_texts) with
    start hints across total_seconds, each chunk's share as long as its
    words. Used to (re)derive captions when the spoken script is edited; the
    render moves them to where the voice says them (caption_timing.py)."""
    texts = chunk_texts(script, max_words)
    weights = [sum(word_weight(w) for w in t.split()) for t in texts]
    per = total_seconds / sum(weights) if texts else 0.0
    return [CaptionChunk(start_hint=round(sum(weights[:i]) * per, 2), text=t) for i, t in enumerate(texts)]


# ASS style presets per `caption_style` value used in the project model.
# Colors are ASS &HBBGGRR& (alpha=00 opaque).
_STYLES: dict[str, dict] = {
    "clean_white": {
        "Fontname": "DejaVu Sans",
        "Fontsize": "56",
        "PrimaryColour": "&H00FFFFFF",
        "OutlineColour": "&H00202020",
        "BorderStyle": "1",
        "Outline": "3",
        "Shadow": "0",
        "Alignment": "2",  # bottom center
        "MarginV": "220",
        "Bold": "0",
    },
    "influencer_bold": {
        "Fontname": "DejaVu Sans",
        "Fontsize": "72",
        "PrimaryColour": "&H0000FFFF",  # bright yellow-ish (BGR yellow = 00FFFF)
        "OutlineColour": "&H00000000",
        "BorderStyle": "1",
        "Outline": "6",
        "Shadow": "2",
        "Alignment": "2",
        "MarginV": "260",
        "Bold": "1",
    },
    "minimal_lower_third": {
        "Fontname": "DejaVu Sans",
        "Fontsize": "44",
        "PrimaryColour": "&H00FFFFFF",
        "OutlineColour": "&H80000000",
        "BorderStyle": "3",  # opaque box
        "Outline": "0",
        "Shadow": "0",
        "Alignment": "1",  # bottom left
        "MarginL": "60",
        "MarginV": "180",
        "Bold": "0",
    },
}


@dataclass
class CaptionTiming:
    start: float
    end: float
    text: str


def hints_usable(chunks: list[CaptionChunk]) -> bool:
    """The chunks' start hints form a timeline: the first is 0, the rest are
    > 0 and strictly increasing (two equal hints would show two captions
    at once). (A single chunk at 0 is spread like the rest.)"""
    if len(chunks) < 2 or float(chunks[0].start_hint or 0) != 0.0:
        return False
    prev = 0.0
    for c in chunks[1:]:
        h = float(c.start_hint or 0)
        if h <= 0 or h <= prev:
            return False
        prev = h
    return True


def chunks_to_timed(
    chunks: list[CaptionChunk], total_duration: float
) -> list[CaptionTiming]:
    """Place caption chunks on the timeline by their start_hint when the
    hints make a timeline (the first at 0, every later one after the
    previous one) that starts its last caption before
    `total_duration` (each clamped to it); otherwise spread
    them evenly across `total_duration`."""
    if not chunks:
        return []
    n = len(chunks)
    timed: list[CaptionTiming] = []
    # Hints past the end (planned for a longer video) would pile the last
    # captions up at the end: spread evenly instead.
    if hints_usable(chunks) and float(chunks[-1].start_hint) < total_duration:
        starts = [min(max(float(c.start_hint), 0.0), total_duration) for c in chunks]
    else:
        slice_len = total_duration / n
        starts = [i * slice_len for i in range(n)]
    for i, ch in enumerate(chunks):
        start = starts[i]
        end = starts[i + 1] if i + 1 < n else total_duration
        end = max(end, start + 0.5)
        if i + 1 < n and starts[i + 1] > start:
            end = min(end, starts[i + 1])  # never on screen with the next one
        timed.append(CaptionTiming(start=start, end=end, text=ch.text))
    return timed


def _fmt_ts(t: float) -> str:
    if t < 0:
        t = 0
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t - (h * 3600 + m * 60)
    return f"{h:01d}:{m:02d}:{s:05.2f}"


def hex_to_ass_color(hex_color: str) -> str:
    """Convert a #RRGGBB (or #RGB) hex string to an ASS &HAABBGGRR (opaque) color."""
    h = hex_color.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) != 6:
        return "&H00FFFFFF"
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H00{b}{g}{r}".upper()


def write_ass(
    out_path: Path,
    *,
    timed: list[CaptionTiming],
    style_name: str = "clean_white",
    width: int = 1080,
    height: int = 1920,
    primary_color: str | None = None,
) -> Path:
    style = dict(_STYLES.get(style_name, _STYLES["clean_white"]))
    if primary_color:
        # Brand-driven caption color overrides the preset's PrimaryColour so the
        # whole video carries the palette, not just the end card.
        style["PrimaryColour"] = hex_to_ass_color(primary_color)
    style_line = ",".join(
        [
            "AVS",
            style["Fontname"],
            style["Fontsize"],
            style["PrimaryColour"],
            "&H000000FF",
            style["OutlineColour"],
            "&H00000000",
            style["Bold"],
            "0",
            "0",
            "0",
            "100",
            "100",
            "0",
            "0",
            style["BorderStyle"],
            style["Outline"],
            style["Shadow"],
            style["Alignment"],
            style.get("MarginL", "60"),
            style.get("MarginL", "60"),
            style["MarginV"],
            "1",
        ]
    )
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {width}\n"
        f"PlayResY: {height}\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: {style_line}\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events = []
    for t in timed:
        # Escape commas and newlines minimally; ASS uses \N for newline.
        text = t.text.replace("\n", "\\N").replace(",", "‚")
        events.append(
            f"Dialogue: 0,{_fmt_ts(t.start)},{_fmt_ts(t.end)},AVS,,0,0,0,,{text}"
        )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return out_path


def available_styles() -> list[str]:
    return list(_STYLES.keys())
