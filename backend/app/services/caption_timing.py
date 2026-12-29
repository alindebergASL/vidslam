"""Captions that follow the voice: when each word of a voiceover is spoken.

Two ways to know it, best first:

- the voice provider said so (TimedSpeech, ElevenLabs): kept next to the
  audio file, with the text that was read (keep_times);
- the recording itself (by_pauses): its pauses are matched to the script's
  sentence and clause ends, and the words between two pauses are spread by
  how long they are. Works for any voice, an uploaded one included.

follow() then places the captions on those words. It answers None when the
captions don't say what the voice says, or the recording can't be read:
the caller spreads them over the video as before (captions.py)."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from bisect import bisect_right
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Optional

from .captions import (
    CaptionTiming,
    ends_clause,
    ends_sentence,
    has_words,
    spoken_units,
    word_weight,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Spoken:
    """One word of the voiceover, as written, and when it is heard."""
    text: str
    start: float
    end: float


def _key(word: str) -> str:
    return "".join(ch for ch in word.casefold() if ch.isalnum())


def _words(text: str) -> list[str]:
    """What is said in the text (spoken_units)."""
    return [w for w in spoken_units(text or "") if has_words(w)]


# ---------- the provider's own times ----------


def _times_path(audio: Path) -> Path:
    return audio.with_name(audio.name + ".times.json")


def keep_times(audio: Path, data: bytes, text: str) -> None:
    """Next to a voiceover just written from `data`: the times the provider
    sent with it, if any. Never fails the voiceover."""
    times = getattr(data, "times", None)
    path = _times_path(audio)
    try:
        if not times:
            path.unlink(missing_ok=True)
            return
        path.write_text(json.dumps({
            "audio": hashlib.sha256(data).hexdigest(), "text": text,
            "starts": [round(s, 3) for s, _ in times], "ends": [round(e, 3) for _, e in times]}), encoding="utf-8")
    except OSError:
        log.warning("couldn't keep the word times of %s", audio)


def drop_times(audio: Path) -> None:
    _times_path(audio).unlink(missing_ok=True)


def _kept(audio: Path) -> Optional[list[Spoken]]:
    """The words of `audio` from the provider's times for each character."""
    try:
        d = json.loads(_times_path(audio).read_text(encoding="utf-8"))
        text, starts, ends = d["text"], d["starts"], d["ends"]
        if not len(text) == len(starts) == len(ends) or d["audio"] != hashlib.sha256(audio.read_bytes()).hexdigest():
            return None  # another recording's
        out: list[Spoken] = []
        for m in re.finditer(r"\S+", text):
            said = [i for i in range(*m.span()) if text[i].isalnum()]
            if said:
                out.append(Spoken(m.group(), float(starts[said[0]]), float(ends[said[-1]])))
            elif out:
                out[-1] = Spoken(f"{out[-1].text} {m.group()}", out[-1].start, out[-1].end)
        ok = all(a.start <= b.start and a.start <= a.end for a, b in zip(out, out[1:], strict=False))
        return out if out and ok and out[-1].end > 0 else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        log.warning("couldn't read the word times of %s", audio)
        return None


# ---------- from the recording's pauses ----------

_BREATH = 0.15  # a gap this long is no speech
_PAUSE = 0.2  # and this long says where in the script it is
# Letters per second of speech a script can be read at. Outside this the
# recording says something else (or is music, or silent).
_RATE = (5.0, 32.0)
_NEAR = 6.0  # how far (s) from its even-pace place a pause is looked for


def _gap_cost(word: str, pause: float) -> float:
    """How odd a pause of this length is after `word`."""
    if ends_sentence(word):
        return 0.0
    if ends_clause(word):
        return 0.4
    return 0.8 + 3.0 * min(pause, 1.0)  # a breath: a little less than leaving the pause out (`skipped`)


def by_pauses(words: list[str], total: float, silences: list[tuple[float, float]]) -> Optional[list[Spoken]]:
    """When each word is said in a recording `total` seconds long with these
    `silences`: the likeliest match of its pauses with the gaps between the
    words, given how long the words between them take to say."""
    gaps = sorted((max(a, 0.0), min(b, total)) for a, b in silences if min(b, total) - max(a, 0.0) >= _BREATH)
    # Speech only: (start, end) of each stretch between two silences.
    runs: list[tuple[float, float]] = []
    at = 0.0
    for a, b in gaps:
        if a > at + 0.02:
            runs.append((at, a))
        at = max(at, b)
    if total > at + 0.02:
        runs.append((at, total))
    said = sum(b - a for a, b in runs)
    if not words or said <= 0.2:
        return None
    # reach[k]: how much is to be said before word k. heard[r]: speech before run r.
    reach = [0.0]
    for w in words:
        reach.append(reach[-1] + word_weight(w))
    rate = reach[-1] / said
    if not _RATE[0] <= rate <= _RATE[1]:
        return None
    heard = [0.0]
    for a, b in runs:
        heard.append(heard[-1] + b - a)
    n = len(words)
    ends_before = [0]  # sentence ends before gap k (the gap after word k-1)
    for w in words:
        ends_before.append(ends_before[-1] + ends_sentence(w))

    # Pauses, each (speech before it, its length); then the end of the script.
    pauses = [(heard[r], runs[r][0] - runs[r - 1][1]) for r in range(1, len(runs))
              if runs[r][0] - runs[r - 1][1] >= _PAUSE]
    stops = [*pauses, (said, 0.0)]
    # best[j][k]: (cost, where from) with stop j at gap k.
    best: list[dict[int, tuple[float, Optional[tuple[int, int]]]]] = []
    skipped = [0.0]
    for _, length in pauses:
        skipped.append(skipped[-1] + 1.0 + 4.0 * min(length, 1.0))
    for j, (s, length) in enumerate(stops):
        last = j == len(pauses)
        ks = [n] if last else [k for k in range(1, n) if abs(reach[k] / rate - s) <= _NEAR]
        row: dict[int, tuple[float, Optional[tuple[int, int]]]] = {}
        for k in ks:
            here = 0.0 if last else _gap_cost(words[k - 1], length)
            found: tuple[float, Optional[tuple[int, int]]] = (float("inf"), None)
            for i in range(max(-1, j - 5) if not last else -1, j):
                before = {0: (0.0, None)} if i < 0 else best[i]
                s0 = 0.0 if i < 0 else stops[i][0]
                for k0, (c0, _) in before.items():
                    if k0 >= k:
                        continue
                    plan = (reach[k] - reach[k0]) / rate
                    off = (s - s0 - plan) / (0.12 + 0.12 * plan)
                    cost = (c0 + here + off * off + skipped[j] - skipped[i + 1]
                            + 0.8 * (ends_before[k - 1] - ends_before[k0]))
                    if cost < found[0]:
                        found = (cost, (i, k0))
            if found[1] is not None:
                row[k] = found
        best.append(row)
    if n not in best[-1]:
        return None
    # The way back: which gap each used pause is.
    anchors: list[tuple[float, int]] = [(said, n)]
    j, k = len(pauses), n
    while True:
        i, k0 = best[j][k][1] or (-1, 0)
        anchors.append((0.0 if i < 0 else stops[i][0], k0))
        if i < 0:
            break
        j, k = i, k0
    anchors.reverse()

    def clock(s: float, *, end: bool) -> float:
        """Speech time to time in the file. At a silence: where it begins
        for a word's `end`, where it is over for a start."""
        r = bisect_right(heard, s + (-1e-6 if end else 1e-6)) - 1
        r = min(max(r, 0), len(runs) - 1)
        return runs[r][0] + s - heard[r]

    out: list[Spoken] = []
    for (s0, k0), (s1, k1) in zip(anchors, anchors[1:], strict=False):
        per = (s1 - s0) / (reach[k1] - reach[k0])
        for k in range(k0, k1):
            out.append(Spoken(words[k], clock(s0 + (reach[k] - reach[k0]) * per, end=False),
                              clock(s0 + (reach[k + 1] - reach[k0]) * per, end=True)))
    return out


def spoken_words(script: str, audio: Optional[Path]) -> Optional[list[Spoken]]:
    """When each word of the voiceover `audio` is heard; None when that
    can't be told, for whatever reason: a video is never lost over its
    captions' timing. `script` is what it says; the provider's own times
    bring the text that was read."""
    from .hook_lab import detect_silences
    from .renderer import _probe_duration

    if audio is None or not audio.is_file():
        return None
    try:
        kept = _kept(audio)
        if kept is not None:
            return kept
        words = _words(script)
        total = _probe_duration(audio) if words else 0.0
        if total <= 0:
            return None
        return by_pauses(words, total, detect_silences(audio, min_seconds=_BREATH, timeout=120))
    except Exception:  # noqa: BLE001
        log.exception("couldn't tell when the words of %s are said", audio)
        return None


# ---------- captions on the words ----------

_SAME = 0.85  # how much of the captions and the voice must be the same words
_LINGER = 0.4  # a caption stays this long after its last word, for reading
_BRIDGE = 1.0  # a shorter gap than this is bridged: no flicker between captions


def follow(texts: list[str], spoken: Optional[list[Spoken]], *, opening: bool = True) -> Optional[list[CaptionTiming]]:
    """The captions `texts`, each from its first word to its last as heard
    in `spoken`; one without words (an emoji) joins the one before it. None
    when they aren't the same words. `opening`: they open
    the video, so the first is there from its first frame when the voice
    starts soon."""
    said = [(_key(s.text), s) for s in spoken or []]
    joined: list[str] = []
    ahead = ""
    for t in texts:
        if has_words(t):
            joined.append(ahead + t)
            ahead = ""
        elif joined:
            joined[-1] += " " + t.strip()
        else:
            ahead += t.strip() + " "
    texts = joined
    shown: list[tuple[str, int]] = [(_key(w), i) for i, t in enumerate(texts) for w in _words(t)]
    if not said or not shown:
        return None
    pairs: list[tuple[int, int]] = []
    for m in SequenceMatcher(None, [w for w, _ in shown], [w for w, _ in said], autojunk=False).get_matching_blocks():
        pairs += [(m.a + i, m.b + i) for i in range(m.size)]
    if len(pairs) < _SAME * max(len(shown), len(said)):
        return None
    first: dict[int, int] = {}
    last: dict[int, int] = {}
    begins = {}  # caption -> its first word's place in `shown`
    for at, (_, i) in enumerate(shown):
        begins.setdefault(i, at)
    for a, b in pairs:
        i = shown[a][1]
        # A first word that differs ("gonna" for "going to") still counts.
        first.setdefault(i, max(b - (a - begins[i]), last.get(i - 1, -1) + 1, 0))
        last[i] = b
    if len(first) != len(texts):
        return None
    out: list[CaptionTiming] = []
    for i, text in enumerate(texts):
        start = said[min(first[i], last[i])][1].start
        out.append(CaptionTiming(start=max(start, out[-1].start if out else 0.0),
                                 end=said[last[i]][1].end + _LINGER, text=text))
    if opening and out[0].start < _BRIDGE:
        out[0].start = 0.0
    for c, after in zip(out, out[1:], strict=False):
        if after.start - c.start < 0.05:
            return None  # two captions at once
        if c.end + _BRIDGE > after.start:
            c.end = after.start
    for c in out:
        c.start, c.end = round(c.start, 3), round(max(c.end, c.start + 0.05), 3)
    return out
