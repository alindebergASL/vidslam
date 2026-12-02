"""Sound Studio PR4a: the render of a whole story (mix, master, export).

A render makes no paid call: it mixes the takes the clips job already made
(services/sound_clips.py), so it costs $0 and needs no new safety check.
It is refused while any clip of the current script is missing, stale (its
selected take was made for another fingerprint: an edited line, another
voice) or flagged with no usable audio (a provider refusal, a misread or
unreadable take, silence): Generate (or a new take) comes first.

The timeline (timeline) is shared with the preview mix (sound_clips.mix),
so the two can't drift: voice clips in script order from their real
durations, a breath after each (the exact silences between the pieces of a
line cut at its pauses; ASMR's longer gaps, sound_clips._asmr_gap), pauses
and pause-only lines as silence, sound effects `after` (advancing the
clock), `under` (at the last voice's start) or `+Ns` past it; a soft
style's sound effects lower and limited (sound_clips.SFX_MIX). Only takes
whose fingerprint is the current plan's are used by a render.

Each chapter is mixed on its own (mix_chapter) to a 48 kHz float WAV,
cached under the story's folder by a key of its own timeline, takes and
mix settings: editing one chapter re-mixes only that chapter, and a
cancelled or failed render resumes from the chapters already mixed. The
chapters are joined and mastered (master): a limiter set from a first
loudness reading, then two-pass loudnorm (linear) to the style's target
(config sound_master_targets: ASMR -28 LUFS / -3 dBTP, sleep -26 / -2,
others -20 / -1.5) and an EBU R128 check of the result (loudness_json).
The master is cached too (by the chapters' keys and the target), so a
render to another format only encodes it again.

Exports (export): M4A (AAC 192k) or MP3 (LAME 192k) with chapter markers
from an ffmetadata file, or WAV (24-bit) with a chapters.txt; optionally a
file per chapter. They live under the story's folder (deleted with the
story); a finished render keeps only the newest render of each format.

The render job (render_story) claims the story ('rendering', task
"render") as the clips job does: the claim is consumed, every write is
filtered on it, a heartbeat and a progress event follow every chapter, a
Cancel stops it before the next chapter, sweep_sound fails a dead one, and
nothing renders while clips are being made (or the other way round).
"""
from __future__ import annotations

import json
import logging
import math
import re
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from sqlalchemy.orm import Session

from .. import models
from ..config import get_settings
from . import sound_clips, sound_studio, story_script
from .sound_studio import RENDER_KEY, TASK_KEY
from .story_script import StoryDoc

log = logging.getLogger("avs.audio_mix")

FORMATS = ("m4a", "mp3", "wav")
MEDIA_TYPES = {"m4a": "audio/mp4", "mp3": "audio/mpeg", "wav": "audio/wav", "txt": "text/plain; charset=utf-8"}
# Part of every chapter's cache key: a change to how chapters are mixed
# makes them again.
MIX_VERSION = "chapter-mix-1"
MASTER_VERSION = "master-1"
# Inputs one ffmpeg amix takes at a time (more go through sub-mixes).
BATCH = 32
BITRATE = "192k"
# How far under the true-peak target the limiter before loudnorm sits (a
# sample-peak limiter: room for inter-sample peaks), so the linear gain
# stays linear.
LIMIT_MARGIN_DB = 1.0
STOPPED_NOTE = "Cancelled; Render again (or Resume) reuses the chapters already mixed."
FAILED_NOTE = "Rendering stopped: {}. Resume reuses the chapters already mixed."


class RenderBlocked(ValueError):
    """Some clip of the current script can't go into a render yet."""

    def __init__(self, message: str, blockers: Optional[list[dict]] = None) -> None:
        super().__init__(message)
        self.blockers = blockers or []


# ---------- the timeline (shared with the preview mix) ----------


@dataclass
class Placed:
    """One clip on the timeline: where it starts (seconds), its audio."""

    start: float
    path: str
    kind: str  # voice | sfx
    key: str = ""
    chapter: int = 0
    duration: float = 0.0
    fingerprint: str = ""


@dataclass
class Span:
    """One chapter of the timeline: from `start` to the next chapter's
    start (`end`); a sound running past that end lengthens the chapter."""

    index: int
    title: str
    start: float
    end: float = 0.0
    placed: list[Placed] = field(default_factory=list)

    @property
    def length(self) -> float:
        tail = max((p.start + p.duration for p in self.placed), default=self.start)
        return round(max(self.end - self.start, tail - self.start, 0.05), 3)

    def relative(self) -> list[tuple[float, Placed]]:
        """Its clips with their start inside the chapter (never before 0:
        a sound under a voice of the chapter before starts the chapter)."""
        return [(round(max(0.0, p.start - self.start), 3), p) for p in self.placed]


@dataclass
class Timeline:
    placed: list[Placed]
    end: float
    chapters: list[Span]

    @property
    def length(self) -> float:
        """The render's length: every chapter one after another."""
        return round(sum(s.length for s in self.chapters), 3)


def chapter_title(doc: StoryDoc, index: int) -> str:
    for ch in doc.chapters:
        if ch.index == index and (ch.title or "").strip():
            return ch.title.strip()
    return "Opening" if index == 0 else f"Chapter {index}"


def timeline(doc: StoryDoc, clips: list, rows: dict, style: Optional[str] = None, *,
             current: bool = False) -> Timeline:
    """Where every clip of `clips` plays (the preview mix's spacing, see the
    module notes), from the real durations of `rows` ({cue key: take});
    `current`: a take whose fingerprint isn't its clip's is left out (a
    render refuses those first: blockers). The selection runs from the
    first to the last item with a clip, with the silences (pauses,
    pause-only lines) right next to it in the same chapter."""
    style = (doc.style if style is None else style or "").lower()
    if not doc.items:
        return Timeline([], 0.0, [])
    by_first: dict[str, list] = {}
    for c in clips:
        by_first.setdefault(c.item_keys[0], []).append(c)
    keys = {c.key for c in clips}

    def usable(c) -> bool:  # noqa: ANN001 — a sound_clips.Clip
        r = rows.get(c.key)
        if r is None:
            return False
        return not current or getattr(r, "fingerprint", None) == c.fingerprint

    first_idx = next((n for n, it in enumerate(doc.items) if it.key in by_first), 0)
    last_idx = max((n for n, it in enumerate(doc.items) if it.key in by_first), default=0)

    def silent(n: int) -> bool:
        # A pause, or a line with nothing to say: its silence belongs to the
        # mix even at the edge of the selection (build makes no clip for it).
        it = doc.items[n]
        return it.kind == "pause" or (it.kind == "speech" and story_script.silence_seconds(it) is not None)

    if by_first:
        chapter_first, chapter_last = doc.items[first_idx].chapter, doc.items[last_idx].chapter
        while first_idx > 0 and silent(first_idx - 1) and doc.items[first_idx - 1].chapter == chapter_first:
            first_idx -= 1
        while (last_idx + 1 < len(doc.items) and silent(last_idx + 1)
               and doc.items[last_idx + 1].chapter == chapter_last):
            last_idx += 1
    placed: list[Placed] = []
    spans: list[Span] = []
    t = 0.0
    last_start = 0.0
    for idx in range(first_idx, last_idx + 1):
        it = doc.items[idx]
        if not spans or spans[-1].index != it.chapter:
            spans.append(Span(index=it.chapter, title=chapter_title(doc, it.chapter), start=round(t, 3)))
        span = spans[-1]
        if it.kind == "pause":
            t += float(it.seconds or 0.0)
            continue
        silence = story_script.silence_seconds(it)
        if silence is not None:
            t += silence
            continue
        own = [c for c in by_first.get(it.key, []) if c.key in keys and usable(c)]
        for n, c in enumerate(own):
            row = rows[c.key]
            dur = float(row.duration_seconds or 0.0)
            if c.kind == "voice":
                start, kind = t, "voice"
                last_start = t
                if c.gap is not None:
                    gap = c.gap
                elif style == "asmr":
                    gap = sound_clips._asmr_gap(doc, idx, c, own[n + 1] if n + 1 < len(own) else None)
                else:
                    gap = sound_clips.BREATH
                t += dur + gap
            elif it.placement == "under":
                start, kind = last_start, "sfx"
            elif it.placement == "offset":
                start, kind = last_start + float(it.offset or 0.0), "sfx"
            else:
                start, kind = t, "sfx"
                t += dur
            p = Placed(start=start, path=str(row.path), kind=kind, key=c.key, chapter=it.chapter,
                       duration=dur, fingerprint=str(getattr(row, "fingerprint", "") or ""))
            placed.append(p)
            span.placed.append(p)
    for a, b in zip(spans, spans[1:], strict=False):
        a.end = b.start
    if spans:
        spans[-1].end = round(t, 3)
    return Timeline(placed, t, spans)


def input_chain(i: int, start: float, kind: str, soft: Optional[tuple[float, float]]) -> str:
    """The filter of input `i` of a mix graph: 48 kHz stereo, delayed to
    `start`; a soft style's sound effect lower and limited (SFX_MIX)."""
    ms = max(0, int(round(start * 1000)))
    level = (f"volume={soft[0]:g}dB,alimiter=limit={soft[1]:g}:level=0:latency=1,"
             if soft and kind == "sfx" else "")
    return (f"[{i}:a]aresample={sound_clips.SAMPLE_RATE},aformat=channel_layouts=stereo,{level}"
            f"adelay={ms}|{ms}[a{i}]")


# ---------- mixing a chapter ----------


def soft_of(style: str) -> Optional[tuple[float, float]]:
    return sound_clips.SFX_MIX.get((style or "").lower())


def chapter_key(span: Span, style: str) -> str:
    """What a chapter's mix is made from, hashed: its clips' places,
    takes (their files: a new take of the same clip is another mix) and
    lengths, the chapter's length and the mix settings."""
    from .sound_estimate import _digest

    return _digest(MIX_VERSION, sound_clips.SAMPLE_RATE, soft_of(style), span.length,
                   [(rel, p.kind, p.path, p.fingerprint, round(p.duration, 3)) for rel, p in span.relative()])


def _mix_group(items: list[tuple[float, Placed]], out: Path, length: float, soft, td: Path, n: int) -> None:  # noqa: ANN001
    graph = [input_chain(i, rel, p.kind, soft) for i, (rel, p) in enumerate(items)]
    graph.append("".join(f"[a{i}]" for i in range(len(items)))
                 + f"amix=inputs={len(items)}:normalize=0:dropout_transition=0,"
                 f"apad=whole_dur={length:.3f},atrim=end={length:.3f}[out]")
    script = td / f"graph{n}.txt"
    script.write_text(";\n".join(graph))
    args: list[str] = []
    for _, p in items:
        args += ["-i", p.path]
    sound_clips._ffmpeg([*args, *sound_clips._graph_from_file(script), "-map", "[out]", "-ac", "2",
                         "-ar", str(sound_clips.SAMPLE_RATE), "-c:a", "pcm_f32le", str(out)], timeout=3600)


def mix_chapter(span: Span, out: Path, style: str) -> float:
    """One chapter as a 48 kHz float stereo WAV of exactly span.length
    seconds (no limiter: the master limits). More than BATCH clips are
    mixed in groups, then the groups together. Written next to `out` and
    moved in place, so a cache file is always whole. Returns its length."""
    length = span.length
    soft = soft_of(style)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.stem}-{uuid.uuid4().hex[:8]}.wav")
    items = span.relative()
    try:
        with tempfile.TemporaryDirectory() as td_:
            td = Path(td_)
            if not items:
                sound_clips._ffmpeg(["-f", "lavfi", "-i", f"anullsrc=r={sound_clips.SAMPLE_RATE}:cl=stereo",
                                     "-t", f"{length:.3f}", "-c:a", "pcm_f32le", str(tmp)])
            else:
                groups = [items[i:i + BATCH] for i in range(0, len(items), BATCH)]
                if len(groups) == 1:
                    _mix_group(groups[0], tmp, length, soft, td, 0)
                else:
                    parts = []
                    for n, g in enumerate(groups):
                        part = td / f"part{n}.wav"
                        _mix_group(g, part, length, soft, td, n)
                        parts.append(Placed(start=0.0, path=str(part), kind="mix", duration=length))
                    # The groups are already placed: summed as they are.
                    _mix_group([(0.0, p) for p in parts], tmp, length, None, td, len(groups))
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)
    return length


# ---------- the master ----------


def targets(style: str) -> tuple[float, float, str]:
    """(integrated LUFS, true peak dBTP, preset) of a style's master."""
    table = dict(get_settings().sound_master_targets or {})
    key = (style or "").lower()
    preset = key if key in table else "default"
    got = table.get(preset) or [-20.0, -1.5]
    return float(got[0]), float(got[1]), preset


_LOUDNORM_RE = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.S)


def _loudnorm_json(log_: str) -> dict:
    found = _LOUDNORM_RE.findall(log_ or "")
    if not found:
        raise RuntimeError("loudnorm printed no measurement")
    return json.loads(found[-1])


def _f(v: object, default: float) -> float:
    try:
        x = float(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return x if math.isfinite(x) else default


def _concat_input(paths: list[Path], td: Path) -> list[str]:
    lst = td / "chapters.txt"
    lst.write_text("".join("file '" + str(p).replace("'", "'\\''") + "'\n" for p in paths))
    return ["-f", "concat", "-safe", "0", "-i", str(lst)]


_EBU = {
    "I": re.compile(r"Integrated loudness:\s*\n\s*I:\s*(-?[\d.]+|-inf)\s*LUFS"),
    "LRA": re.compile(r"Loudness range:\s*\n\s*LRA:\s*(-?[\d.]+|-inf)\s*LU"),
    "TP": re.compile(r"True peak:\s*\n\s*Peak:\s*(-?[\d.]+|-inf)\s*dBFS"),
}


def loudness(path: Path) -> dict:
    """EBU R128 of a file: integrated loudness (LUFS), loudness range (LU)
    and true peak (dBTP), from ffmpeg's ebur128 summary."""
    log_ = sound_clips._ffmpeg(["-i", str(path), "-af", "ebur128=peak=true", "-f", "null", "-"], timeout=3600)
    out = {}
    for k, rx in _EBU.items():
        found = rx.findall(log_)
        v = found[-1] if found else "-inf"
        out[k] = None if v == "-inf" else round(float(v), 2)
    return out


def master(paths: list[Path], out: Path, style: str) -> dict:
    """The chapters joined and mastered into a 48 kHz 24-bit stereo WAV:
    a first loudness reading sets a limiter so the peaks will sit under the
    true-peak target after the gain; then loudnorm measures the limited
    audio and applies its gain linearly (two passes); then an EBU R128
    reading of the result. Returns loudness_json."""
    target_i, target_tp, preset = targets(style)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.stem}-{uuid.uuid4().hex[:8]}.wav")
    base = f"loudnorm=I={target_i:g}:TP={target_tp:g}:LRA=11:print_format=json"
    try:
        with tempfile.TemporaryDirectory() as td_:
            td = Path(td_)
            src = _concat_input(paths, td)
            first = _loudnorm_json(sound_clips._ffmpeg([*src, "-af", base, "-f", "null", "-"], timeout=3600))
            input_i = _f(first.get("input_i"), -70.0)
            if input_i <= -69.0:
                # Silence: nothing to measure or lift.
                sound_clips._ffmpeg([*src, "-ac", "2", "-ar", str(sound_clips.SAMPLE_RATE), "-c:a", "pcm_s24le",
                                     str(tmp)], timeout=3600)
                measured: dict = first
                applied = "none"
                limit_db = 0.0
            else:
                gain = target_i - input_i
                limit_db = max(-24.0, min(-0.1, target_tp - gain - LIMIT_MARGIN_DB))
                limiter = f"alimiter=limit={10 ** (limit_db / 20.0):.5f}:level=0:latency=1"
                measured = _loudnorm_json(sound_clips._ffmpeg(
                    [*src, "-af", f"{limiter},{base}", "-f", "null", "-"], timeout=3600))
                lra = min(20.0, max(11.0, math.ceil(_f(measured.get("input_lra"), 0.0) + 1.0)))
                second = (f"{limiter},loudnorm=I={target_i:g}:TP={target_tp:g}:LRA={lra:g}"
                          f":measured_I={_f(measured.get('input_i'), input_i):.2f}"
                          f":measured_TP={_f(measured.get('input_tp'), 0.0):.2f}"
                          f":measured_LRA={_f(measured.get('input_lra'), 0.0):.2f}"
                          f":measured_thresh={_f(measured.get('input_thresh'), -70.0):.2f}"
                          f":offset={_f(measured.get('target_offset'), 0.0):.2f}"
                          f":linear=true:print_format=json,aresample={sound_clips.SAMPLE_RATE}")
                log_ = sound_clips._ffmpeg([*src, "-af", second, "-ac", "2", "-ar", str(sound_clips.SAMPLE_RATE),
                                            "-c:a", "pcm_s24le", str(tmp)], timeout=3600)
                try:
                    applied = str(_loudnorm_json(log_).get("normalization_type") or "")
                except (RuntimeError, ValueError):
                    applied = ""
        check = loudness(tmp)
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)
    return {"I": check["I"], "TP": check["TP"], "LRA": check["LRA"], "target_I": target_i, "target_TP": target_tp,
            "preset": preset, "input_I": round(input_i, 2), "limit_db": round(limit_db, 2),
            "normalization": applied}


# ---------- export ----------


def _meta_escape(s: str) -> str:
    return re.sub(r"([=;#\\\n])", r"\\\1", " ".join(str(s or "").split()))


def ffmetadata(title: str, chapters: list[dict]) -> str:
    """An ffmetadata file: the title and one [CHAPTER] per chapter (ms)."""
    out = [";FFMETADATA1", f"title={_meta_escape(title)}"]
    for ch in chapters:
        out += ["", "[CHAPTER]", "TIMEBASE=1/1000", f"START={int(round(ch['start'] * 1000))}",
                f"END={int(round(ch['end'] * 1000))}", f"title={_meta_escape(ch['title'])}"]
    return "\n".join(out) + "\n"


def _clock(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    h, rest = divmod(ms, 3_600_000)
    m, rest = divmod(rest, 60_000)
    s, ms = divmod(rest, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def chapters_txt(chapters: list[dict]) -> str:
    return "".join(f"{_clock(ch['start'])} {ch['title']}\n" for ch in chapters)


def _codec(fmt: str) -> list[str]:
    if fmt == "m4a":
        return ["-c:a", "aac", "-b:a", BITRATE, "-movflags", "+faststart"]
    if fmt == "mp3":
        return ["-c:a", "libmp3lame", "-b:a", BITRATE, "-id3v2_version", "3"]
    return ["-c:a", "pcm_s24le"]


def _slug(s: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", s or "").strip("-").lower()
    return s[:40] or "chapter"


def export(master_wav: Path, chapters: list[dict], fmt: str, out_dir: Path, title: str,
           per_chapter: bool) -> list[dict]:
    """The master as `fmt` in `out_dir` (chapter markers for M4A and MP3,
    a chapters.txt with WAV) and, with `per_chapter`, one file per chapter.
    Returns the files ({name, kind, size, chapter})."""
    out_dir.mkdir(parents=True, exist_ok=True)
    files: list[dict] = []
    with tempfile.TemporaryDirectory() as td_:
        meta = Path(td_) / "meta.txt"
        meta.write_text(ffmetadata(title, chapters), encoding="utf-8")
        main = out_dir / f"story.{fmt}"
        args = ["-i", str(master_wav)]
        if fmt in ("m4a", "mp3"):
            args += ["-i", str(meta), "-map", "0:a", "-map_metadata", "1", "-map_chapters", "1"]
        else:
            args += ["-map", "0:a", "-metadata", f"title={' '.join((title or '').split())}"]
        sound_clips._ffmpeg([*args, *_codec(fmt), str(main)], timeout=3600)
        files.append({"name": main.name, "kind": "main", "chapter": None})
        if fmt == "wav":
            txt = out_dir / "chapters.txt"
            txt.write_text(chapters_txt(chapters), encoding="utf-8")
            files.append({"name": txt.name, "kind": "chapters", "chapter": None})
        if per_chapter:
            n = len(chapters)
            for i, ch in enumerate(chapters, start=1):
                part = out_dir / f"{i:02d}-{_slug(ch['title'])}.{fmt}"
                sound_clips._ffmpeg(["-ss", f"{ch['start']:.3f}", "-t", f"{ch['end'] - ch['start']:.3f}",
                                     "-i", str(master_wav), "-map", "0:a",
                                     "-metadata", f"title={' '.join(ch['title'].split())}",
                                     "-metadata", f"track={i}/{n}", *_codec(fmt), str(part)], timeout=3600)
                files.append({"name": part.name, "kind": "chapter", "chapter": ch["index"]})
    for f in files:
        f["size"] = (out_dir / f["name"]).stat().st_size
        f["media_type"] = MEDIA_TYPES.get(f["name"].rsplit(".", 1)[-1], "application/octet-stream")
    return files


# ---------- what a render uses, and what blocks it ----------


def _usable_audio(row: models.SoundClip) -> bool:
    """A take with real audio: not a stand-in for a refused, misread or
    unreadable clip, not silent."""
    params = row.params_json or {}
    qa = params.get("qa") or {}
    return not (qa.get("silent") or qa.get("unreadable") or params.get("rejected"))


def blockers(db: Session, story: models.SoundStory, clips: list) -> list[dict]:
    """The clips of the current script a render can't use yet: missing (no
    take), outdated (its take was made for another text, voice or setting)
    or flagged with no usable audio. Empty: it can render."""
    rows = sound_clips._rows(db, story.id)
    by_key: dict[str, models.SoundClip] = {}
    for r in rows:
        if sound_clips._usable(r):
            by_key[r.cue_key] = r
    out = []
    for c in clips:
        r = by_key.get(c.key)
        if r is None:
            state = "missing"
        elif r.fingerprint != c.fingerprint:
            state = "outdated"
        elif r.status == "flagged" and not _usable_audio(r):
            state = "unusable"
        else:
            continue
        out.append({"key": c.key, "kind": c.kind, "state": state, "chapter": c.chapter, "lines": list(c.lines)})
    return out


def flagged_in_use(db: Session, story: models.SoundStory, clips: list) -> int:
    rows = {r.cue_key: r for r in sound_clips._rows(db, story.id) if sound_clips._usable(r)}
    keys = {c.key: c.fingerprint for c in clips}
    return sum(1 for k, r in rows.items() if k in keys and r.fingerprint == keys[k] and r.status == "flagged")


def blocked_message(bad: list[dict]) -> str:
    counts: dict[str, int] = {}
    for b in bad:
        counts[b["state"]] = counts.get(b["state"], 0) + 1
    words = {"missing": "not made yet", "outdated": "made for an older version of the script or another voice",
             "unusable": "flagged with no usable audio"}
    parts = [f"{n} {'clip' if n == 1 else 'clips'} {words[s]}" for s, n in counts.items()]
    return ("Can't render yet: " + "; ".join(parts) + ". Generate the voices and sound effects first "
            "(or make a new take of a flagged clip), then render.")


def current_rows(db: Session, story: models.SoundStory, clips: list) -> dict[str, models.SoundClip]:
    fp = {c.key: c.fingerprint for c in clips}
    return {r.cue_key: r for r in sound_clips._rows(db, story.id)
            if sound_clips._usable(r) and fp.get(r.cue_key) == r.fingerprint}


def render_dir(story_id: int) -> Path:
    return sound_clips.story_dir(story_id) / "render"


def _master_key(tl: Timeline, style: str) -> str:
    from .sound_estimate import _digest

    target_i, target_tp, _ = targets(style)
    return _digest(MASTER_VERSION, [chapter_key(s, style) for s in tl.chapters],
                   [(s.index, s.title) for s in tl.chapters], target_i, target_tp)


def _master_paths(story_id: int, key: str) -> tuple[Path, Path]:
    d = render_dir(story_id) / "masters"
    return d / f"{key[:40]}.wav", d / f"{key[:40]}.json"


def _master_meta(story_id: int, key: str) -> Optional[dict]:
    wav, meta = _master_paths(story_id, key)
    if not (wav.exists() and meta.exists()):
        return None
    try:
        return json.loads(meta.read_text())
    except ValueError:
        return None


def plan_render(db: Session, story: models.SoundStory) -> tuple[StoryDoc, list, list[dict]]:
    doc, clips = sound_clips.plan(story)
    return doc, clips, blockers(db, story, clips)


def estimate(db: Session, story: models.SoundStory, fmt: str = "m4a") -> dict:
    """What a render costs ($0: no paid call) and what would block it: the
    clips that aren't ready, a job on the story, a cancelled clip still in
    flight. With nothing blocking: the chapters, the length, and how much is
    already mixed (a render to another format reuses the master)."""
    doc, clips, bad = plan_render(db, story)
    reasons: list[str] = []
    if not clips:
        reasons.append("There is nothing to render: the script has no lines or sound effects.")
    elif bad:
        reasons.append(blocked_message(bad))
    if story.status in sound_studio.BUSY:
        reasons.append("This story is busy; wait or cancel first.")
    elif sound_clips.in_flight(story):
        reasons.append("The last clip of a cancelled run is still being made; try again in a moment.")
    out = {"currency": "USD", "total": 0.0, "is_estimate": True,
           "lines": [{"item": "Mix, master and export (on this server, no paid calls)", "qty": 1, "unit": "render",
                      "unit_cost": 0.0, "cost": 0.0}],
           "blockers": bad, "blocked": " ".join(reasons), "can_render": not reasons, "format": fmt,
           "chapters": 0, "duration": 0.0, "chapters_mixed": 0, "reuses_master": False,
           "flagged": flagged_in_use(db, story, clips) if clips else 0,
           "note": "Rendering mixes the clips already made: it costs nothing. Edit a chapter and only that "
                   "chapter is mixed again."}
    if clips and not bad:
        style = sound_studio.style_of(story)
        tl = timeline(doc, clips, current_rows(db, story, clips), style, current=True)
        cache = render_dir(story.id) / "chapters"
        out.update({"chapters": len(tl.chapters), "duration": tl.length,
                    "chapters_mixed": sum(1 for s in tl.chapters if (cache / f"{chapter_key(s, style)[:40]}.wav")
                                          .exists()),
                    "reuses_master": _master_meta(story.id, _master_key(tl, style)) is not None})
    return out


# ---------- the render job ----------


class Stopped(Exception):
    """Cancelled (or the claim was replaced) before the next chapter."""


def _progress(story: models.SoundStory, **fields) -> dict:  # noqa: ANN003
    progress = dict(story.progress_json or {})
    progress[RENDER_KEY] = {**(progress.get(RENDER_KEY) or {}), **fields}
    return progress


def render_story(db: Session, story_id: int, gen: str) -> None:
    """The render job's body (the claim consumed by the caller; `gen` is
    the generation it holds): every chapter mixed (or found in the cache),
    a progress event after each, the master, the export. Ends with the
    render 'completed' and the story 'completed', or the render 'cancelled'
    / 'failed' and the story back to what it was."""
    story = db.get(models.SoundStory, story_id)
    if story is None:
        return
    info = dict((story.progress_json or {}).get(RENDER_KEY) or {})
    render = db.get(models.SoundRender, int(info.get("id") or 0)) if info.get("id") else None
    if render is None:
        _release(db, story_id, gen, "failed", "The render to make is gone.")
        return
    fmt = str(info.get("format") or "m4a")
    per_chapter = bool(info.get("per_chapter"))
    style = sound_studio.style_of(story)
    rid = render.id

    def alive() -> bool:
        return sound_studio._alive(story_id, gen)

    def save(**fields) -> None:  # noqa: ANN003
        db.refresh(story)
        done = sound_studio._held(db.query(models.SoundStory), story_id, gen).update(
            {"progress_json": _progress(story, **fields), "heartbeat_at": datetime.utcnow()},
            synchronize_session=False)
        if done != 1:
            db.rollback()
            raise sound_studio._Superseded()
        db.commit()
        db.refresh(story)

    try:
        doc, clips, bad = plan_render(db, story)
        if not clips:
            raise RenderBlocked("There is nothing to render: the script has no lines or sound effects.")
        if bad:
            raise RenderBlocked(blocked_message(bad), bad)
        tl = timeline(doc, clips, current_rows(db, story, clips), style, current=True)
        db.query(models.SoundRender).filter(models.SoundRender.id == rid).update(
            {"status": "rendering", "script_version": story.script_version or 0, "error": ""},
            synchronize_session=False)
        db.commit()
        sound_studio.story_event(db, story, "started", detail="Render")
        db.commit()
        mkey = _master_key(tl, style)
        meta = _master_meta(story_id, mkey)
        master_reused = meta is not None
        mixed = reused = 0
        total = len(tl.chapters)
        if meta is None:
            cache = render_dir(story_id) / "chapters"
            paths: list[Path] = []
            chapters: list[dict] = []
            at = 0.0
            for n, span in enumerate(tl.chapters):
                if not alive():
                    raise Stopped()
                path = cache / f"{chapter_key(span, style)[:40]}.wav"
                if path.exists():
                    reused += 1
                else:
                    mix_chapter(span, path, style)
                    mixed += 1
                paths.append(path)
                chapters.append({"index": span.index, "title": span.title, "start": round(at, 3),
                                 "end": round(at + span.length, 3)})
                at += span.length
                save(done=n + 1, total=total, mixed=mixed, reused=reused, stage="mixing")
                sound_studio.story_event(db, story, "progress",
                                         detail=f"Render: {n + 1} of {total} chapters mixed")
                db.commit()
            if not alive():
                raise Stopped()
            save(stage="mastering")
            wav, meta_path = _master_paths(story_id, mkey)
            loud = master(paths, wav, style)
            meta = {"chapters": chapters, "loudness": loud, "duration": round(at, 3),
                    "chapter_files": [p.name for p in paths]}
            meta_path.write_text(json.dumps(meta))
        else:
            save(done=total, total=total, mixed=0, reused=total, stage="exporting", master_reused=True)
        if not alive():
            raise Stopped()
        save(stage="exporting")
        out_dir = render_dir(story_id) / str(rid)
        shutil.rmtree(out_dir, ignore_errors=True)
        wav, _ = _master_paths(story_id, mkey)
        files = export(wav, meta["chapters"], fmt, out_dir, story.title or f"Story {story_id}", per_chapter)
        duration = sound_clips._duration(out_dir / files[0]["name"]) or float(meta["duration"])
        db.query(models.SoundRender).filter(models.SoundRender.id == rid).update(
            {"status": "completed", "error": "",
             "files_json": {"format": fmt, "per_chapter": per_chapter, "master": mkey, "items": files,
                            "mixed": mixed, "reused": reused, "master_reused": master_reused},
             "chapters_json": meta["chapters"], "loudness_json": meta["loudness"],
             "duration_seconds": round(duration, 3)}, synchronize_session=False)
        db.commit()
        _release(db, story_id, gen, "completed", "", rid=rid)
        prune(db, story_id, keep=rid)
    except (Stopped, sound_studio._Superseded):
        db.rollback()
        log.info("sound story %s: render stopped (cancelled or claimed again)", story_id)
        _mark(db, rid, "cancelled", STOPPED_NOTE, only_active=True)
        _release(db, story_id, gen, "cancelled", STOPPED_NOTE, rid=rid)
    except RenderBlocked as e:
        db.rollback()
        _mark(db, rid, "failed", str(e))
        _release(db, story_id, gen, "failed", str(e), rid=rid)
    except Exception as e:  # noqa: BLE001
        db.rollback()
        log.exception("sound story %s: render failed", story_id)
        msg = FAILED_NOTE.format(" ".join(str(e).split())[:300])
        _mark(db, rid, "failed", msg)
        _release(db, story_id, gen, "failed", msg, rid=rid)


def _mark(db: Session, rid: int, status: str, error: str, *, only_active: bool = False) -> None:
    q = db.query(models.SoundRender).filter(models.SoundRender.id == rid)
    if only_active:
        q = q.filter(models.SoundRender.status.in_(("queued", "rendering")))
    q.update({"status": status, "error": error}, synchronize_session=False)
    db.commit()


def _release(db: Session, story_id: int, gen: str, outcome: str, error: str, *, rid: Optional[int] = None) -> None:
    """Give the story back: 'completed' after a render, else the status it
    had (a render's error stays on the render). Only while this job still
    holds it; a Cancel already gave it back (then only the job's generation
    is let go, so the story no longer counts as in flight)."""
    story = db.get(models.SoundStory, story_id)
    if story is None:
        return
    db.refresh(story)
    progress = dict(story.progress_json or {})
    info = {**(progress.get(RENDER_KEY) or {}), "finished": outcome == "completed", "outcome": outcome,
            "error": error}
    progress[RENDER_KEY] = info
    previous = str(progress.get("previous") or "ready")
    back = "completed" if outcome == "completed" else (previous if previous not in sound_studio.BUSY else "ready")
    done = sound_studio._mine(db.query(models.SoundStory), story_id, gen).update(
        {"status": back, "claim_token": "", "progress_json": progress, "error": ""}, synchronize_session=False)
    if done != 1:
        sound_studio._held(db.query(models.SoundStory), story_id, gen).update(
            {"claim_token": ""}, synchronize_session=False)
    db.commit()
    if done == 1:
        db.refresh(story)
        sound_studio.story_event(db, story, outcome, detail="Render", error=error if outcome == "failed" else "")
        db.commit()


def prune(db: Session, story_id: int, *, keep: int) -> None:
    """After a finished render: only the newest finished render of each
    format is kept (with its files), and the newest render that stopped;
    chapter mixes and masters no kept render uses are deleted."""
    R = models.SoundRender
    rows = db.query(R).filter(R.story_id == story_id).order_by(R.id.desc()).all()
    seen: set[str] = set()
    kept_stopped = False
    drop: list[models.SoundRender] = []
    for r in rows:
        if r.status == "completed":
            fmt = str((r.files_json or {}).get("format") or "")
            if fmt in seen:
                drop.append(r)
            seen.add(fmt)
        elif r.status in ("failed", "cancelled"):
            if kept_stopped or r.id < keep:
                drop.append(r)
            kept_stopped = True
    base = render_dir(story_id)
    for r in drop:
        shutil.rmtree(base / str(r.id), ignore_errors=True)
        db.delete(r)
    db.commit()
    kept = [r for r in rows if r not in drop and r.status == "completed"]
    masters = {str((r.files_json or {}).get("master") or "")[:40] for r in kept}
    used: set[str] = set()
    for m in masters:
        meta = _master_meta(story_id, m) if m else None
        used.update((meta or {}).get("chapter_files") or [])
    for p in (base / "masters").glob("*"):
        if p.stem not in masters:
            p.unlink(missing_ok=True)
    for p in (base / "chapters").glob("*.wav"):
        if p.name not in used:
            p.unlink(missing_ok=True)


# ---------- starting, resuming, output ----------


def can_resume(db: Session, story: models.SoundStory) -> Optional[models.SoundRender]:
    """The newest render, when it stopped (cancelled or failed): Resume
    renders it again with the chapters already mixed."""
    last = (db.query(models.SoundRender).filter(models.SoundRender.story_id == story.id)
            .order_by(models.SoundRender.id.desc()).first())
    return last if last is not None and last.status in ("cancelled", "failed") else None


def start(db: Session, story: models.SoundStory, fmt: str, per_chapter: bool) -> tuple[models.SoundRender, str]:
    """Check, then queue a render (a new SoundRender, the story claimed
    'rendering'). Raises RenderBlocked (a clip isn't ready: nothing is
    claimed) or LookupError (the story is busy)."""
    from ..workers.jobs import story_render_job

    if fmt not in FORMATS:
        raise ValueError(f"unknown format {fmt!r}")
    _, clips, bad = plan_render(db, story)
    if not clips:
        raise RenderBlocked("There is nothing to render: the script has no lines or sound effects.")
    if bad:
        raise RenderBlocked(blocked_message(bad), bad)
    render = models.SoundRender(story_id=story.id, status="queued", script_version=story.script_version or 0,
                                files_json={"format": fmt, "per_chapter": bool(per_chapter)})
    db.add(render)
    db.commit()
    db.refresh(story)
    try:
        job_id = sound_studio.enqueue_claimed(
            db, story, story_render_job, task=RENDER_KEY, status="rendering",
            progress_extra={RENDER_KEY: {"id": render.id, "format": fmt, "per_chapter": bool(per_chapter),
                                         "done": 0, "total": 0, "stage": "queued", "finished": False,
                                         "error": ""}})
    except Exception:
        db.rollback()
        db.query(models.SoundRender).filter(models.SoundRender.id == render.id).delete(synchronize_session=False)
        db.commit()
        raise
    db.refresh(render)
    return render, job_id


def file_path(story_id: int, render: models.SoundRender, name: str) -> Optional[tuple[Path, str]]:
    """(path, media type) of one file of a finished render, by its listed
    name only (nothing else under the folder is served)."""
    for f in (render.files_json or {}).get("items") or []:
        if f.get("name") == name:
            path = render_dir(story_id) / str(render.id) / name
            if path.exists():
                return path, str(f.get("media_type") or "application/octet-stream")
    return None


def render_out(r: models.SoundRender, story: Optional[models.SoundStory] = None) -> dict:
    files = r.files_json or {}
    base = f"/api/sound/stories/{r.story_id}/renders/{r.id}/files"
    items = [{**f, "url": f"{base}/{f['name']}"} for f in files.get("items") or []]
    out = {"id": r.id, "status": r.status, "format": files.get("format") or "", "per_chapter":
           bool(files.get("per_chapter")), "script_version": r.script_version or 0, "error": r.error or "",
           "duration": r.duration_seconds, "size": next((f["size"] for f in items if f.get("kind") == "main"), None),
           "files": items, "chapters": r.chapters_json or [], "loudness": r.loudness_json or None,
           "url": next((f["url"] for f in items if f.get("kind") == "main"), None),
           "mixed": files.get("mixed"), "reused": files.get("reused"),
           "master_reused": bool(files.get("master_reused")),
           "created_at": r.created_at.isoformat() if r.created_at else None,
           "updated_at": r.updated_at.isoformat() if r.updated_at else None}
    if story is not None:
        out["current"] = (r.script_version or 0) == (story.script_version or 0)
    return out


def renders_out(db: Session, story: models.SoundStory) -> dict:
    rows = (db.query(models.SoundRender).filter(models.SoundRender.story_id == story.id)
            .order_by(models.SoundRender.id.desc()).limit(20).all())
    info = (story.progress_json or {}).get(RENDER_KEY) or {}
    running = story.status == "rendering" and (story.progress_json or {}).get(TASK_KEY) == RENDER_KEY
    return {"renders": [render_out(r, story) for r in rows],
            "progress": {"running": running, "id": info.get("id"), "done": int(info.get("done") or 0),
                         "total": int(info.get("total") or 0), "stage": info.get("stage") or "",
                         "format": info.get("format") or ""},
            "can_resume": can_resume(db, story) is not None and story.status not in sound_studio.BUSY,
            "formats": list(FORMATS)}


def delete_files(story_id: int) -> None:
    shutil.rmtree(render_dir(story_id), ignore_errors=True)


def probe_chapters(path: Path) -> list[dict]:
    """The chapters ffprobe reads in a file (for checks)."""
    proc = subprocess.run(["ffprobe", "-v", "error", "-show_chapters", "-of", "json", str(path)],
                          capture_output=True, text=True)
    try:
        return list(json.loads(proc.stdout or "{}").get("chapters") or [])
    except ValueError:
        return []
