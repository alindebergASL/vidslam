"""Sound Studio PR4a: the render of a whole story (mix, master, export).

A render makes no paid call and runs no check: it reads only the plan
(sound_clips.plan), the selected takes (SoundClip rows) and their files, so
it costs $0 and works over the monthly cap. It is refused while a clip of
the current script has no take, a take made for another fingerprint, or a
placeholder take (sound_clips.render_blocker); other flagged takes render
as they are. On a clean deployment it also needs a Generate on this server
for the current plan (progress_json["clean_checked"]).

The timeline (timeline) is shared with the preview mix (sound_clips.mix),
so the two can't drift: voice clips in script order from their real
durations, a breath after each (the exact silences between the pieces of a
line cut at its pauses; ASMR's longer gaps), pauses and pause-only lines as
silence, sound effects `after` (advancing the clock), `under` (at the last
voice's start) or `+Ns` past it. Chapters are self-contained: a cue before
a chapter's first line plays at the chapter's start, a chapter lasts until
its last sound ends, and the render leaves CHAPTER_GAP between chapters
(not for ASMR, whose chapter gap is in the clock already). [left] / [right]
voices sit at a constant-power pan (config sound_pan_gains). The render
adds the style's lead-in and tail.

The mix is made in bounded blocks (mix_blocks): a block is cut where
nothing earlier is still playing, after 32 events or 300 s, with at most
64 inputs per ffmpeg call (an amix graph costs the square of its inputs),
written as 48 kHz float WAV. The blocks are read in order by the concat
demuxer straight into the master; chapter markers are their cumulative
sample counts. The master (master) measures the loudness (ebur128), applies
one gain, limits the true peak at 192 kHz and writes 48 kHz 24-bit WAV,
then checks the result (one corrective pass) against the style's profile
(config sound_master_profiles). Exports: M4A (AAC 192k, +faststart) and
MP3 (CBR 192k) with chapters, every time; WAV with a chapters.txt, and a
file per chapter, on request.

Everything is made in a scratch folder (story folder/tmp/render-<id>/),
checked (the master's samples, every file's duration), and only then moved
into story folder/renders/<id>/; the scratch is deleted when the render
ends, by the sweeper and at the next render's start. A finished render
replaces every older one. There is no cache: Resume is a new render ($0).

The render job (render_story) holds the story's claim ('rendering') like
the clips job: the SoundRender row is made once the claim is taken, every
ffmpeg step runs through renderer._run with a timeout from the audio's
length and a stop check (a Cancel ends it within about a second), with a
heartbeat, a commit and a progress event between steps, and the result is
published by one UPDATE conditioned on the claim.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import logging
import math
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from sqlalchemy.orm import Session

from .. import models
from ..config import get_settings
from . import sound_clips, sound_studio, story_script
from .sound_studio import RENDER_KEY, TASK_KEY
from .story_script import StoryDoc

log = logging.getLogger("avs.audio_mix")

SR = 48000
MIX_VERSION = "render-mix-1"
# Blocks: cut at the first safe point past these; never more inputs than
# MAX_INPUTS in one ffmpeg call.
BLOCK_EVENTS = 32
BLOCK_SECONDS = 300.0
MAX_INPUTS = 64
BITRATE = "192k"
TITLE_MAX = 120
MEDIA_TYPES = {"m4a": "audio/mp4", "mp3": "audio/mpeg", "wav": "audio/wav"}
# Bytes a second of audio takes: a float stereo block, the 24-bit master,
# M4A + MP3 at 192k, one more 24-bit WAV, the per-chapter M4A + MP3.
DISK_BLOCKS, DISK_MASTER, DISK_EXPORTS, DISK_WAV, DISK_PARTS = 384000, 288000, 48000, 288000, 48000
DISK_MARGIN = 1.2
BEDS_WARNING = "Background beds and music aren't mixed yet; they come in a later update."
CLEAN_FIRST = ("Generate on this server first: the clips of this version of the script haven't been "
               "checked here.")
SWEPT = "Stopped unexpectedly; render again"
CANCELLED = "Cancelled; render again when you're ready (free)."
# How far a published file's duration may be from the timeline (seconds).
TOLERANCE = {"wav": 0.001, "m4a": 0.06, "mp3": 0.06}


class RenderBlocked(ValueError):
    """Some clip of the current script can't go into a render yet."""

    def __init__(self, message: str, blockers: Optional[list[dict]] = None) -> None:
        super().__init__(message)
        self.blockers = blockers or []


class Stopped(Exception):
    """Cancelled, or the claim was replaced: the render stops at once."""


class StepFailed(RuntimeError):
    """An ffmpeg step failed or timed out; the message names the step."""


# ---------- profiles and placement (config) ----------


def profile_for(style: str) -> tuple[str, dict]:
    """(name, {I, TP, lead_in, tail}) of a style's master: its own profile,
    else the one sound_master_profile_of names (whisper: asmr; meditation:
    sleep), else "default"."""
    s = get_settings()
    table = dict(s.sound_master_profiles or {})
    key = (style or "").lower()
    name = key if key in table else str((s.sound_master_profile_of or {}).get(key) or "default")
    if name not in table:
        name = "default"
    p = {"I": -20.0, "TP": -1.5, "lead_in": 0.5, "tail": 2.0, **(table.get(name) or {})}
    return name, {k: float(p[k]) for k in ("I", "TP", "lead_in", "tail")}


def pan_gains() -> dict[str, tuple[float, float]]:
    return {k: (float(v[0]), float(v[1])) for k, v in (get_settings().sound_pan_gains or {}).items()}


# ---------- the timeline (shared with the preview mix) ----------


@dataclass
class Event:
    """One take on the timeline (seconds from the start)."""

    start: float
    dur: float
    kind: str  # voice | sfx
    path: str
    row_id: Optional[int] = None
    cue_key: str = ""
    chapter: int = 0
    speaker: str = ""
    pan: str = "center"
    soft: bool = False

    @property
    def end(self) -> float:
        return self.start + self.dur


@dataclass
class ChapterSpan:
    index: int
    title: str
    start: float
    end: float


@dataclass
class Timeline:
    events: list[Event]
    chapters: list[ChapterSpan]
    length: float

    @property
    def samples(self) -> int:
        return samples(self.length)


def samples(seconds: float) -> int:
    return int(round(seconds * SR))


def chapter_title(doc: StoryDoc, index: int) -> str:
    for ch in doc.chapters:
        if ch.index == index:
            return (ch.title or "").strip()
    return ""


def _pan(doc: StoryDoc, clip) -> str:  # noqa: ANN001 — a sound_clips.Clip
    if clip.kind != "voice":
        return "center"
    pan = clip.item.pan
    if not pan:
        member = doc.cast.get(clip.item.speaker)
        pan = member.pan if member is not None else None
    return pan if pan in ("left", "right") else "center"


def timeline(doc: StoryDoc, clips: list, rows: dict, style: Optional[str] = None, *, lead_in: float = 0.0,
             tail: float = 0.0, chapter_gap: Optional[float] = None) -> Timeline:
    """Where every clip of `clips` plays, from the real durations of `rows`
    ({cue key: take}; a clip with no row is left out), in the preview's
    spacing (module notes). The selection runs from the first to the last
    item with a clip, with the silences next to it in the same chapter.
    `lead_in` / `tail`: silence before and after (the render's; the preview
    passes none). `chapter_gap`: the silence between chapters, by default
    story_script.CHAPTER_GAP except for ASMR (its chapter gap is in the
    clock already); the preview passes 0.0 and keeps its own spacing."""
    style = (doc.style if style is None else style or "").lower()
    soft = style in sound_clips.SFX_MIX
    between = (0.0 if style == "asmr" else story_script.CHAPTER_GAP) if chapter_gap is None else chapter_gap
    items = doc.items
    if not items:
        return Timeline([], [], round(lead_in + tail, 6))
    by_first: dict[str, list] = {}
    for c in clips:
        by_first.setdefault(c.item_keys[0], []).append(c)
    keys = {c.key for c in clips}

    def own(idx: int) -> list:
        it = items[idx]
        if it.kind == "pause" or story_script.silence_seconds(it) is not None:
            return []
        return [c for c in by_first.get(it.key, []) if c.key in keys and rows.get(c.key) is not None]

    first_idx = next((n for n, it in enumerate(items) if it.key in by_first), 0)
    last_idx = max((n for n, it in enumerate(items) if it.key in by_first), default=0)

    def silent(n: int) -> bool:
        # A pause, or a line with nothing to say: its silence belongs to the
        # mix even at the edge of the selection (build makes no clip for it).
        it = items[n]
        return it.kind == "pause" or (it.kind == "speech" and story_script.silence_seconds(it) is not None)

    if by_first:
        chapter_first, chapter_last = items[first_idx].chapter, items[last_idx].chapter
        while first_idx > 0 and silent(first_idx - 1) and items[first_idx - 1].chapter == chapter_first:
            first_idx -= 1
        while last_idx + 1 < len(items) and silent(last_idx + 1) and items[last_idx + 1].chapter == chapter_last:
            last_idx += 1
    groups: list[tuple[int, list[int]]] = []
    for idx in range(first_idx, last_idx + 1):
        ch = items[idx].chapter
        if not groups or groups[-1][0] != ch:
            groups.append((ch, []))
        groups[-1][1].append(idx)

    events: list[Event] = []
    raw: list[tuple[int, float, bool]] = []
    t = float(lead_in)
    any_before = False
    for ch, idxs in groups:
        has = any(own(i) for i in idxs)
        if has and any_before:
            # The silence between chapters ends the chapter before.
            t += between
        start = t
        # Self-contained: a cue before the chapter's first line plays at its start.
        last_start = t
        mine: list[Event] = []
        for idx in idxs:
            it = items[idx]
            if it.kind == "pause":
                t += float(it.seconds or 0.0)
                continue
            silence = story_script.silence_seconds(it)
            if silence is not None:
                t += silence
                continue
            parts = own(idx)
            for n, c in enumerate(parts):
                row = rows[c.key]
                dur = float(row.duration_seconds or 0.0)
                if c.kind == "voice":
                    at = t
                    last_start = t
                    if c.gap is not None:
                        gap = c.gap
                    elif style == "asmr":
                        gap = sound_clips._asmr_gap(doc, idx, c, parts[n + 1] if n + 1 < len(parts) else None)
                    else:
                        gap = sound_clips.BREATH
                    t += dur + gap
                elif it.placement == "under":
                    at = last_start
                elif it.placement == "offset":
                    at = last_start + float(it.offset or 0.0)
                else:
                    at = t
                    t += dur
                e = Event(start=at, dur=dur, kind=c.kind, path=str(row.path), row_id=getattr(row, "id", None),
                          cue_key=c.key, chapter=ch, speaker=c.item.speaker if c.kind == "voice" else "",
                          pan=_pan(doc, c), soft=soft and c.kind == "sfx")
                mine.append(e)
                events.append(e)
        # A chapter lasts until its last sound ends (nothing is cut).
        t = max([t] + [e.end for e in mine])
        raw.append((ch, start, has))
        any_before = any_before or has
    length = t + float(tail)
    # Contiguous spans: a chapter with no events joins the one before (the
    # first ones: the one after); the first starts at 0 (the lead-in).
    spans: list[ChapterSpan] = []
    for ch, start, has in raw:
        if not has:
            continue
        if spans:
            spans[-1].end = start
        spans.append(ChapterSpan(index=ch, title=chapter_title(doc, ch), start=start, end=length))
    if spans:
        spans[0].start = 0.0
    return Timeline(events, spans, round(length, 6))


def channel_chain(e: Event) -> str:
    """A voice at its pan (constant power), anything else the stereo upmix
    (-3 dB a channel: the same loudness)."""
    g = pan_gains().get(e.pan) if e.kind == "voice" else None
    if g:
        return f"aformat=channel_layouts=mono,pan=stereo|c0={g[0]:g}*c0|c1={g[1]:g}*c0"
    return "aformat=channel_layouts=stereo"


def input_chain(i: int, start: float, e: Event, soft: Optional[tuple[float, float]]) -> str:
    """The filter of input `i` of a mix graph: 48 kHz, placed (channel_chain),
    a soft style's sound effect lower and limited (SFX_MIX), delayed to
    `start` (seconds into the graph)."""
    ms = max(0, int(round(start * 1000)))
    level = (f"volume={soft[0]:g}dB,alimiter=limit={soft[1]:g}:level=0:latency=1,"
             if soft and e.kind == "sfx" else "")
    return f"[{i}:a]aresample={SR},{channel_chain(e)},{level}adelay={ms}|{ms}[a{i}]"


def mix_key(tl: Timeline, style: str) -> str:
    """What a render's audio is made of, hashed: a finished render whose key
    isn't the story's now is out of date. The length and the chapters count
    too: a trailing pause or a renamed chapter changes the files without
    changing a take."""
    name, prof = profile_for(style)
    soft = sound_clips.SFX_MIX.get((style or "").lower())
    parts = [MIX_VERSION, name, prof, prof["lead_in"], prof["tail"], sorted(pan_gains().items()), soft,
             [(e.path, int(round(e.start * 1000)), e.kind, e.pan, e.soft) for e in tl.events],
             tl.samples,
             [(c.index, c.title, samples(c.start), samples(c.end)) for c in tl.chapters]]
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode("utf-8")).hexdigest()


# ---------- running ffmpeg ----------


Runner = Callable[..., str]
FF = ["ffmpeg", "-hide_banner", "-nostdin", "-y"]


def _checked(rc: int, log_: str, step: str, out: Optional[Path]) -> str:
    if rc == 0:
        return log_
    if out is not None:
        Path(out).unlink(missing_ok=True)
    if rc == -2:
        raise Stopped()
    why = "timed out" if rc == -1 else f"ffmpeg exited {rc}: {' '.join((log_ or '').split())[-300:]}"
    raise StepFailed(f"{step} failed ({why})")


def plain_run(cmd: list[str], *, seconds: float, step: str, out: Optional[Path] = None) -> str:
    """Run one step with no stop check: renderer._run with a timeout from the
    audio's length. A failure removes `out` and raises StepFailed."""
    from . import renderer

    rc, log_ = renderer._run(cmd, timeout=max(120.0, 0.5 * float(seconds)))
    return _checked(rc, log_, step, out)


# ---------- the mix, in bounded blocks ----------


@dataclass
class Block:
    start: float
    end: float
    events: list[Event] = field(default_factory=list)

    @property
    def n(self) -> int:
        return samples(self.end) - samples(self.start)


def cut_blocks(tl: Timeline) -> list[Block]:
    """The timeline in blocks: every chapter boundary is a cut; inside a
    chapter, a cut at the first event that starts once every earlier event
    of the chapter has ended, when the block holds BLOCK_EVENTS events or
    BLOCK_SECONDS. With no safe cut the block grows (logged)."""
    if not tl.chapters:
        return [Block(0.0, tl.length, sorted(tl.events, key=lambda e: e.start))] if tl.length > 0 else []
    starts = [s.start for s in tl.chapters]
    per: list[list[Event]] = [[] for _ in tl.chapters]
    for e in tl.events:
        per[max(0, bisect.bisect_right(starts, e.start + 1e-9) - 1)].append(e)
    blocks: list[Block] = []
    for span, evs in zip(tl.chapters, per, strict=True):
        evs.sort(key=lambda e: e.start)
        begin = span.start
        cur: list[Event] = []
        latest = span.start
        warned = False
        for e in evs:
            full = len(cur) >= BLOCK_EVENTS or (bool(cur) and e.start - begin >= BLOCK_SECONDS)
            if full and latest <= e.start + 1e-9 and e.start > begin:
                blocks.append(Block(begin, e.start, cur))
                begin, cur = e.start, []
            elif len(cur) >= MAX_INPUTS and not warned:
                warned = True
                log.warning("render: no safe cut after %d events at %.1f s; the block grows", len(cur), begin)
            cur.append(e)
            latest = max(latest, e.end)
        blocks.append(Block(begin, span.end, cur))
    return blocks


def _graph(lines: list[str], path: Path) -> list[str]:
    path.write_text(";\n".join(lines))
    return sound_clips._graph_from_file(path)


def _mix_inputs(evs: list[Event], offset: float, n: int, out: Path, soft, run: Runner, step: str,  # noqa: ANN001
                graph_path: Path) -> None:
    lines = [input_chain(i, e.start - offset, e, soft) for i, e in enumerate(evs)]
    lines.append("".join(f"[a{i}]" for i in range(len(evs)))
                 + f"amix=inputs={len(evs)}:normalize=0:dropout_transition=0,apad=whole_len={n},"
                   f"atrim=end_sample={n}[out]")
    args: list[str] = []
    for e in evs:
        args += ["-i", e.path]
    run([*FF, "-loglevel", "error", *args, *_graph(lines, graph_path), "-map", "[out]", "-c:a", "pcm_f32le",
         "-ar", str(SR), str(out)], seconds=n / SR, step=step, out=out)


def mix_block(block: Block, out: Path, style: str, *, run: Runner = plain_run, step: str = "mixing") -> Path:
    """One block as a 48 kHz float stereo WAV of exactly block.n samples (no
    limiter: the master limits). More than MAX_INPUTS events are mixed in
    groups first, then summed."""
    soft = sound_clips.SFX_MIX.get((style or "").lower())
    n = block.n
    if not block.events:
        run([*FF, "-loglevel", "error", "-f", "lavfi", "-i", f"anullsrc=r={SR}:cl=stereo", "-af",
             f"atrim=end_sample={n}", "-c:a", "pcm_f32le", "-ar", str(SR), str(out)],
            seconds=n / SR, step=step, out=out)
        return out
    if len(block.events) <= MAX_INPUTS:
        _mix_inputs(block.events, block.start, n, out, soft, run, step, out.with_suffix(".graph.txt"))
        return out
    # The groups' own files come on top of what the render was sized for.
    groups = math.ceil(len(block.events) / MAX_INPUTS)
    need = int(DISK_MARGIN * groups * (n / SR) * DISK_BLOCKS)
    free = int(shutil.disk_usage(out.parent).free)
    if free < need:
        raise StepFailed(f"{step} failed (not enough disk space for its {groups} sub-mixes: about "
                         f"{need / 1e9:.2f} GB needed, {free / 1e9:.2f} GB free)")
    parts: list[Path] = []
    for g in range(0, len(block.events), MAX_INPUTS):
        part = out.with_name(f"{out.stem}-g{g // MAX_INPUTS}.wav")
        _mix_inputs(block.events[g:g + MAX_INPUTS], block.start, n, part, soft, run, step,
                    part.with_suffix(".graph.txt"))
        parts.append(part)
    summed = [Event(start=block.start, dur=block.end - block.start, kind="mix", path=str(p)) for p in parts]
    _mix_inputs(summed, block.start, n, out, None, run, step, out.with_suffix(".graph.txt"))
    for p in parts:
        p.unlink(missing_ok=True)
    return out


def mix_blocks(tl: Timeline, scratch: Path, style: str, *, run: Runner = plain_run,
               on_block: Optional[Callable[[int, int, Block], None]] = None) -> tuple[list[Path], list[Block]]:
    """Every block of the timeline mixed into `scratch` (b00000.wav ...), in
    order; `on_block(n, total, block)` before each."""
    scratch.mkdir(parents=True, exist_ok=True)
    blocks = cut_blocks(tl)
    paths: list[Path] = []
    for n, b in enumerate(blocks):
        if on_block is not None:
            on_block(n, len(blocks), b)
        paths.append(mix_block(b, scratch / f"b{n:05d}.wav", style, run=run, step=f"mixing block {n + 1}"))
    return paths, blocks


def concat_list(paths: list[Path], out: Path) -> Path:
    """The concat demuxer's list. Absolute paths: the demuxer reads a relative
    entry from the list's own folder, so a relative data folder (./data)
    would have its prefix doubled."""
    out.write_text("".join("file '" + str(Path(p).resolve()).replace("'", "'\\''") + "'\n" for p in paths))
    return out


# ---------- the master ----------


_EBU = {
    "I": re.compile(r"Integrated loudness:\s*\n\s*I:\s*(-?[\d.]+|-?inf|nan)\s*LUFS"),
    "LRA": re.compile(r"Loudness range:\s*\n\s*LRA:\s*(-?[\d.]+|-?inf|nan)\s*LU"),
    "TP": re.compile(r"True peak:\s*\n\s*Peak:\s*(-?[\d.]+|-?inf|nan)\s*dBFS"),
}


def parse_ebur128(log_: str) -> dict:
    out: dict = {}
    for k, rx in _EBU.items():
        found = rx.findall(log_ or "")
        try:
            x = float(found[-1]) if found else float("-inf")
        except ValueError:
            x = float("-inf")
        out[k] = round(x, 2) if math.isfinite(x) else None
    return out


def measure(src: list[str], seconds: float, *, run: Runner = plain_run, step: str = "measuring") -> dict:
    """EBU R128 of an input: integrated loudness I, range LRA, true peak TP."""
    log_ = run([*FF, "-nostats", *src, "-af", "ebur128=peak=true:framelog=quiet", "-f", "null", "-"],
               seconds=seconds, step=step)
    return parse_ebur128(log_ or "")


def _clamp(x: float, lim: float) -> float:
    return max(-lim, min(lim, x))


def master(paths: list[Path], out: Path, style: str, *, run: Runner = plain_run, seconds: Optional[float] = None,
           on_step: Optional[Callable[[str], None]] = None) -> dict:
    """The blocks (`paths`, read by the concat demuxer) mastered into `out`, a
    48 kHz 24-bit stereo WAV: M1 measures (ebur128); M2 applies one gain to
    the profile's loudness (at most ±20 dB) and limits the true peak
    (alimiter at 192 kHz, TP - 1 dB); M3 checks the result and, more than
    0.5 LU off, runs M2 once more with the difference (at most ±3 dB). A true
    peak still above the target fails. Returns loudness_json."""
    name, prof = profile_for(style)
    target_i, target_tp = prof["I"], prof["TP"]
    out.parent.mkdir(parents=True, exist_ok=True)
    lst = concat_list(paths, out.with_name(f"{out.stem}.list.txt"))
    src = ["-f", "concat", "-safe", "0", "-i", str(lst)]
    secs = float(seconds if seconds is not None else sum(probe(p).get("duration") or 0.0 for p in paths))
    step = on_step or (lambda s: None)
    step("measuring")
    m_in = measure(src, secs, run=run, step="measuring the loudness")
    audible = m_in["I"] is not None and m_in["I"] > -69.0
    gain = _clamp(target_i - m_in["I"], 20.0) if audible else 0.0
    limit = 10 ** ((target_tp - 1.0) / 20.0)

    def m2(g: float) -> None:
        step("mastering")
        run([*FF, "-loglevel", "error", *src, "-af",
             f"volume={g:.2f}dB,aresample=192000,alimiter=limit={limit:.5f}:level=0:latency=1,aresample={SR}",
             "-c:a", "pcm_s24le", "-ar", str(SR), "-rf64", "auto", str(out)],
            seconds=secs, step="mastering", out=out)

    def m3() -> dict:
        step("checking")
        return measure(["-i", str(out)], secs, run=run, step="checking the master")

    m2(gain)
    m_out = m3()
    passes = 1
    if audible and m_out["I"] is not None and abs(m_out["I"] - target_i) > 0.5:
        gain += _clamp(target_i - m_out["I"], 3.0)
        m2(gain)
        m_out = m3()
        passes = 2
    if m_out["TP"] is not None and m_out["TP"] > target_tp:
        out.unlink(missing_ok=True)
        raise StepFailed(f"mastering failed (the true peak {m_out['TP']:g} dBTP stays above {target_tp:g})")
    return {"profile": name, "target_I": target_i, "target_TP": target_tp, "in": m_in, "gain_db": round(gain, 2),
            "out": m_out, "sample_rate": SR, "passes": passes}


# ---------- probing ----------


def probe(path: Path) -> dict:
    """{duration, duration_ts, sample_rate, codec, bit_rate} of a file's
    first audio stream (the format's duration when the stream has none)."""
    from . import renderer

    rc, log_ = renderer._run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                              "stream=duration,duration_ts,sample_rate,codec_name,bit_rate:format=duration,bit_rate",
                              "-of", "json", str(path)], timeout=120)
    try:
        data = json.loads(log_[log_.index("{"):]) if rc == 0 else {}
    except ValueError:
        data = {}
    st = (data.get("streams") or [{}])[0]
    fmt = data.get("format") or {}

    def num(*vals: object) -> Optional[float]:
        for v in vals:
            try:
                x = float(v)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if math.isfinite(x):
                return x
        return None

    return {"duration": num(st.get("duration"), fmt.get("duration")), "duration_ts": num(st.get("duration_ts")),
            "sample_rate": num(st.get("sample_rate")), "codec": st.get("codec_name"),
            "bit_rate": num(st.get("bit_rate"), fmt.get("bit_rate"))}


# ---------- export ----------


_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def clean_title(title: str, fallback: str = "") -> str:
    """A story or chapter title as metadata: no backslash or control
    character, whitespace collapsed, at most TITLE_MAX characters."""
    s = _CONTROL_RE.sub(" ", str(title or "").replace("\\", " "))
    s = " ".join(s.split())[:TITLE_MAX].strip()
    return s or fallback


def _meta_value(s: str) -> str:
    return re.sub(r"([=;#])", r"\\\1", s)


def chapter_list(tl: Timeline) -> list[dict]:
    """{index, title, start, end, start_sample, end_sample} of every chapter
    (an empty title: "Chapter N")."""
    out = []
    for n, ch in enumerate(tl.chapters, start=1):
        a, b = samples(ch.start), samples(ch.end)
        out.append({"index": ch.index, "title": clean_title(ch.title, f"Chapter {n}"), "start": round(a / SR, 3),
                    "end": round(b / SR, 3), "start_sample": a, "end_sample": b})
    return out


def ffmetadata(title: str, chapters: list[dict]) -> str:
    """An ffmetadata file: the title and one [CHAPTER] per chapter, in
    samples (TIMEBASE=1/48000)."""
    lines = [";FFMETADATA1", f"title={_meta_value(clean_title(title, 'Story'))}"]
    for ch in chapters:
        lines += ["", "[CHAPTER]", f"TIMEBASE=1/{SR}", f"START={ch['start_sample']}", f"END={ch['end_sample']}",
                  f"title={_meta_value(ch['title'])}"]
    return "\n".join(lines) + "\n"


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
        return ["-c:a", "aac", "-b:a", BITRATE, "-ar", str(SR), "-movflags", "+faststart"]
    if fmt == "mp3":
        return ["-c:a", "libmp3lame", "-b:a", BITRATE, "-ar", str(SR)]
    return ["-c:a", "pcm_s24le", "-ar", str(SR), "-rf64", "auto"]


def _verify(path: Path, fmt: str, expected: float, step: str) -> dict:
    got = probe(path)
    dur = got.get("duration")
    if dur is None or abs(dur - expected) > TOLERANCE[fmt] + 1e-9 or int(got.get("sample_rate") or 0) != SR:
        path.unlink(missing_ok=True)
        raise StepFailed(f"{step} failed (the file is {dur} s at {got.get('sample_rate')} Hz, "
                         f"not {expected:.3f} s at {SR} Hz)")
    return {"bytes": path.stat().st_size, "duration": round(dur, 3)}


def export(master_wav: Path, chapters: list[dict], scratch: Path, title: str, *, wav: bool = False,
           per_chapter: bool = False, run: Runner = plain_run,
           on_step: Optional[Callable[[str], None]] = None) -> dict:
    """The master as story.m4a and story.mp3 (chapters from an ffmetadata
    file); with `wav`, story.wav and chapters.txt; with `per_chapter`,
    chNN.m4a / chNN.mp3 cut at the chapter samples (one gain for the whole
    story). All in `scratch`, each checked against the timeline. Returns
    the files part of files_json (names relative to the render's folder)."""
    step = on_step or (lambda s: None)
    total = (chapters[-1]["end_sample"] if chapters else samples(probe(master_wav).get("duration") or 0.0)) / SR
    meta = scratch / "chapters.ffmeta"
    meta.write_text(ffmetadata(title, chapters), encoding="utf-8")
    files: dict = {}
    for fmt in ("m4a", "mp3"):
        label = f"encoding {fmt.upper()}"
        step(label)
        out = scratch / f"story.{fmt}"
        run([*FF, "-loglevel", "error", "-i", str(master_wav), "-i", str(meta), "-map", "0:a", "-map_metadata", "1",
             "-map_chapters", "1", *_codec(fmt), str(out)], seconds=total, step=label, out=out)
        files[fmt] = {"path": out.name, **_verify(out, fmt, total, label)}
    if wav:
        step("encoding WAV")
        out = scratch / "story.wav"
        run([*FF, "-loglevel", "error", "-i", str(master_wav), "-map", "0:a", "-metadata",
             f"title={clean_title(title, 'Story')}", *_codec("wav"), str(out)], seconds=total,
            step="encoding WAV", out=out)
        files["wav"] = {"path": out.name, **_verify(out, "wav", total, "encoding WAV")}
        txt = scratch / "chapters.txt"
        txt.write_text(chapters_txt(chapters), encoding="utf-8")
        files["chapters_txt"] = {"path": txt.name, "bytes": txt.stat().st_size}
    if per_chapter:
        parts: dict[str, list] = {"m4a": [], "mp3": []}
        for n, ch in enumerate(chapters, start=1):
            secs = (ch["end_sample"] - ch["start_sample"]) / SR
            for fmt in ("m4a", "mp3"):
                label = f"encoding chapter {n} {fmt.upper()}"
                step(label)
                out = scratch / f"ch{n:02d}.{fmt}"
                run([*FF, "-loglevel", "error", "-i", str(master_wav), "-af",
                     f"atrim=start_sample={ch['start_sample']}:end_sample={ch['end_sample']},asetpts=PTS-STARTPTS",
                     "-map_metadata", "-1", "-metadata", f"title={ch['title']}", "-metadata",
                     f"track={n}/{len(chapters)}", *_codec(fmt), str(out)], seconds=secs, step=label, out=out)
                parts[fmt].append({"index": ch["index"], "n": n, "title": ch["title"], "path": out.name,
                                   **_verify(out, fmt, secs, label)})
        files["per_chapter"] = parts
    return files


def render_files(tl: Timeline, scratch: Path, style: str, title: str, *, wav: bool = False,
                 per_chapter: bool = False, run: Runner = plain_run,
                 on_step: Optional[Callable[[str, dict], None]] = None) -> dict:
    """Mix, master and export a timeline in `scratch` (nothing published).
    Returns {files, chapters, loudness, duration, samples}."""
    report = on_step or (lambda s, info: None)
    chapters = chapter_list(tl)
    starts = [c["start"] for c in chapters]

    def on_block(n: int, total: int, b: Block) -> None:
        pos = max(0, bisect.bisect_right(starts, round(b.start, 3) + 1e-9) - 1) + 1 if chapters else 1
        report("mixing", {"blocks_done": n, "blocks_total": total, "chapter": pos})

    paths, blocks = mix_blocks(tl, scratch, style, run=run, on_block=on_block)
    total = sum(b.n for b in blocks)
    report("mastering", {"blocks_done": len(blocks), "blocks_total": len(blocks)})
    master_wav = scratch / "master.wav"
    loud = master(paths, master_wav, style, run=run, seconds=total / SR, on_step=lambda s: report(s, {}))
    got = probe(master_wav)
    if int(got.get("duration_ts") or -1) != total:
        raise StepFailed(f"mastering failed (the master has {got.get('duration_ts')} samples, not {total})")
    for p in paths:
        p.unlink(missing_ok=True)
    files = export(master_wav, chapters, scratch, title, wav=wav, per_chapter=per_chapter, run=run,
                   on_step=lambda s: report(s, {}))
    return {"files": files, "chapters": [{k: c[k] for k in ("index", "title", "start", "end")} for c in chapters],
            "loudness": loud, "duration": round(total / SR, 3), "samples": total}


# ---------- what a render uses, and what blocks it ----------


def plan_render(db: Session, story: models.SoundStory) -> tuple[StoryDoc, list, dict, list[dict]]:
    """(doc, clips, {cue key: selected take}, blockers) of the story now.
    Reads only the plan and the take rows: no check, no provider."""
    doc, clips = sound_clips.plan(story)
    rows = sound_clips.selected_takes(db, story.id)
    bad = []
    for c in clips:
        why = sound_clips.render_blocker(c, rows.get(c.key))
        if why:
            bad.append({"key": c.key, "kind": c.kind, "chapter": c.chapter, "lines": list(c.lines),
                        "speaker": c.item.speaker if c.kind == "voice" else "",
                        "text": (c.item.text if c.kind == "voice" else c.item.prompt)[:80], "reason": why})
    return doc, clips, rows, bad


def blocked_message(bad: list[dict]) -> str:
    shown = []
    for b in bad[:5]:
        where = f"line {b['lines'][0]}" if b.get("lines") else "a cue"
        who = f" ({b['speaker']})" if b.get("speaker") else (" (sound effect)" if b.get("kind") == "sfx" else "")
        shown.append(f"{where}{who}: {b['reason']}")
    more = f"; and {len(bad) - 5} more" if len(bad) > 5 else ""
    n = len(bad)
    return f"Can't render yet: {n} clip{'s' if n != 1 else ''} not ready. " + "; ".join(shown) + more + "."


CLEAN_PREFIX = 16


def _checked_set(story: models.SoundStory) -> set[str]:
    got = (story.progress_json or {}).get("clean_checked")
    return {str(x) for x in got} if isinstance(got, list) else set()


def clean_checked(story: models.SoundStory, clips: list) -> list[str]:
    """progress_json["clean_checked"] after a Generate on this server checked
    `clips`: the fingerprints (their first CLEAN_PREFIX hex characters)
    checked here so far, with these added, sorted."""
    return sorted(_checked_set(story) | {c.fingerprint[:CLEAN_PREFIX] for c in clips})


def clean_ok(story: models.SoundStory, clips: list) -> bool:
    """On a clean deployment, whether every clip of the current plan was
    checked by a Generate on this server (its fingerprint in
    progress_json["clean_checked"]): deleting a line needs no new Generate,
    a take made elsewhere does. Elsewhere: yes."""
    from . import explicit_check

    if not explicit_check.active():
        return True
    have = _checked_set(story)
    return all(c.fingerprint[:CLEAN_PREFIX] in have for c in clips)


def warnings_for(doc: StoryDoc, story: models.SoundStory) -> list[str]:
    if doc.beds or str((story.settings_json or {}).get("music_prompt") or "").strip():
        return [BEDS_WARNING]
    return []


def render_timeline(doc: StoryDoc, clips: list, rows: dict, style: str) -> Timeline:
    _, prof = profile_for(style)
    return timeline(doc, clips, rows, style, lead_in=prof["lead_in"], tail=prof["tail"])


def disk_need(seconds: float, *, wav: bool, per_chapter: bool) -> int:
    per_second = DISK_BLOCKS + DISK_MASTER + DISK_EXPORTS + (DISK_WAV if wav else 0) + \
        (DISK_PARTS if per_chapter else 0)
    return int(DISK_MARGIN * seconds * per_second)


def story_root(story_id: int) -> Path:
    """The story's folder (not made here)."""
    return get_settings().data_path / "sound" / "stories" / str(int(story_id))


def disk_free(story_id: int) -> int:
    path = story_root(story_id)
    while not path.exists() and path != path.parent:
        path = path.parent
    return int(shutil.disk_usage(path).free)


def disk_message(need: int, free: int) -> str:
    return (f"Not enough disk space to render: about {need / 1e9:.1f} GB is needed and {free / 1e9:.1f} GB is "
            "free. Delete stories you no longer need, or ask for more space.")


def in_flight_message(story: models.SoundStory) -> str:
    """What a cancelled job still in flight is: a render when the story's task
    is the render and the claim held is the render's own (render_story
    records it; a render not started yet has none), else a clip (a later
    regenerate or preview lock gives the task back as "render" but holds a
    claim of its own)."""
    progress = story.progress_json or {}
    claim = (progress.get(RENDER_KEY) or {}).get("claim")
    if progress.get(TASK_KEY) == RENDER_KEY and (not claim or claim == (story.claim_token or "")):
        return "The cancelled render is still stopping; try again in a moment."
    return "The last clip of the cancelled run is still being made; try again in a moment."


def estimate(db: Session, story: models.SoundStory, *, wav: bool = False, per_chapter: bool = False) -> dict:
    """What a render costs ($0) and what would block it now: clips not ready
    (render_blocker), a job on the story or one still stopping, the clean
    guard, the disk. With the length, chapters, estimated sizes, warnings
    and the flagged takes it would use as they are."""
    doc, clips, rows, bad = plan_render(db, story)
    style = sound_studio.style_of(story)
    reasons: list[str] = []
    if not clips:
        reasons.append("There is nothing to render: the script has no lines or sound effects.")
    elif bad:
        reasons.append(blocked_message(bad))
    elif not clean_ok(story, clips):
        reasons.append(CLEAN_FIRST)
    busy = story.status in sound_studio.BUSY
    flying = not busy and sound_clips.in_flight(story)
    if busy:
        reasons.append("This story is busy; wait or cancel first.")
    elif flying:
        reasons.append(in_flight_message(story))
    tl = render_timeline(doc, clips, rows, style) if clips else Timeline([], [], 0.0)
    need = disk_need(tl.length, wav=wav, per_chapter=per_chapter)
    free = disk_free(story.id)
    if clips and free < need:
        reasons.append(disk_message(need, free))
    fp = {c.key: c.fingerprint for c in clips}
    flagged = sum(1 for k, r in rows.items() if k in fp and r.fingerprint == fp[k] and r.status == "flagged"
                  and not sound_clips.placeholder(r))
    d = tl.length
    return {"currency": "USD", "total": 0.0, "is_estimate": True,
            "lines": [{"item": "Mix, master and export (on this server, no paid calls)", "qty": 1, "unit": "render",
                       "unit_cost": 0.0, "cost": 0.0}],
            "blockers": bad, "blocked": " ".join(reasons), "can_render": not reasons, "flagged_used": flagged,
            # Only waiting on a job (busy, or a cancelled one still stopping):
            # asking again shortly may find it free.
            "busy": busy, "in_flight": flying,
            "waiting_only": bool(reasons) and len(reasons) == int(busy) + int(flying),
            "warnings": warnings_for(doc, story), "duration": round(d, 2), "chapters": len(tl.chapters),
            "profile": profile_for(style)[0],
            "sizes": {"m4a": int(d * 24000), "mp3": int(d * 24000), "wav": int(d * DISK_WAV) if wav else 0,
                      "per_chapter": int(d * DISK_PARTS) if per_chapter else 0},
            "disk": {"free": free, "needed": need, "ok": free >= need},
            "note": "Rendering mixes the clips already made: it costs nothing and makes no paid call."}


# ---------- folders ----------


def scratch_dir(story_id: int, rid: int) -> Path:
    return story_root(story_id) / "tmp" / f"render-{int(rid)}"


def renders_dir(story_id: int) -> Path:
    return story_root(story_id) / "renders"


def clear_scratch(story_id: int) -> None:
    tmp = story_root(story_id) / "tmp"
    if tmp.exists():
        for p in tmp.glob("render-*"):
            shutil.rmtree(p, ignore_errors=True)


# ---------- the render job ----------


def _progress(story: models.SoundStory, **fields) -> dict:  # noqa: ANN003
    progress = dict(story.progress_json or {})
    progress[RENDER_KEY] = {**(progress.get(RENDER_KEY) or {}), **fields}
    return progress


def _back(story: models.SoundStory) -> str:
    return sound_studio.render_back(story.progress_json or {})


def render_story(db: Session, story_id: int, gen: str, *, wav: bool = False, per_chapter: bool = False) -> None:
    """The render job's body (the claim consumed by the caller; `gen` is its
    generation): the row, the blocks, the master, the exports, checked, then
    published by one UPDATE conditioned on the claim. Ends with the story
    back to the status it had and the row completed, cancelled or failed;
    the scratch folder is deleted on every exit."""
    from . import renderer

    S = models.SoundStory
    story = db.get(S, story_id)
    if story is None:
        return
    render = models.SoundRender(story_id=story_id, status="rendering", script_version=story.script_version or 0,
                                files_json={"wav": bool(wav), "per_chapter": bool(per_chapter)})
    db.add(render)
    db.commit()
    rid = render.id
    # Renders that stopped keep no files: the newest one says why until
    # this one is made.
    for old in (db.query(models.SoundRender).filter(models.SoundRender.story_id == story_id,
                                                    models.SoundRender.status.in_(("failed", "cancelled")))
                .all()):
        shutil.rmtree(renders_dir(story_id) / str(old.id), ignore_errors=True)
        db.delete(old)
    db.commit()
    clear_scratch(story_id)
    scratch = scratch_dir(story_id, rid)
    style = sound_studio.style_of(story)
    title = story.title or f"Story {story_id}"
    beat = {"at": time.monotonic()}
    said: dict = {"chapter": 0}
    nchapters = {"n": 0}

    def alive() -> bool:
        return sound_studio._alive(story_id, gen)

    def heartbeat(**fields) -> None:  # noqa: ANN003
        db.refresh(story)
        values: dict = {"heartbeat_at": datetime.utcnow()}
        if fields:
            values["progress_json"] = _progress(story, **fields)
        done = sound_studio._mine(db.query(S), story_id, gen).update(values, synchronize_session=False)
        db.commit()
        if done != 1:
            raise Stopped()
        beat["at"] = time.monotonic()

    def should_stop() -> bool:
        if not alive():
            return True
        if time.monotonic() - beat["at"] >= 60.0:
            # A long step still beats (sweep_sound leaves a fresh story alone).
            from ..db import SessionLocal

            s = SessionLocal()
            try:
                sound_studio._mine(s.query(S), story_id, gen).update(
                    {"heartbeat_at": datetime.utcnow()}, synchronize_session=False)
                s.commit()
            finally:
                s.close()
            beat["at"] = time.monotonic()
        return False

    def run(cmd: list[str], *, seconds: float, step: str, out: Optional[Path] = None) -> str:
        if not alive():
            raise Stopped()
        rc, log_ = renderer._run(cmd, timeout=max(120.0, 0.5 * float(seconds)), should_stop=should_stop)
        return _checked(rc, log_, step, out)

    def on_step(step: str, info: dict) -> None:
        heartbeat(step=step, **info)
        detail = None
        if step == "mixing":
            ch = int(info.get("chapter") or 0)
            if ch and ch != said["chapter"]:
                said["chapter"] = ch
                detail = f"Render: chapter {ch} of {nchapters['n']}"
        elif step in ("mastering", "encoding MP3", "encoding M4A", "encoding WAV") and step not in said:
            said[step] = True
            detail = f"Render: {step}"
        if detail:
            db.refresh(story)
            sound_studio.story_event(db, story, "progress", detail=detail)
            db.commit()

    outcome, error = "failed", ""
    published = False
    try:
        heartbeat(render_id=rid, claim=gen, step="planning", blocks_done=0, blocks_total=0, chapter=0, outcome="",
                  error="")
        db.refresh(story)
        sound_studio.story_event(db, story, "started", detail="Render")
        db.commit()
        doc, clips, rows, bad = plan_render(db, story)
        if not clips:
            raise RenderBlocked("There is nothing to render: the script has no lines or sound effects.")
        if bad:
            raise RenderBlocked(blocked_message(bad), bad)
        if not clean_ok(story, clips):
            raise RenderBlocked(CLEAN_FIRST)
        tl = render_timeline(doc, clips, rows, style)
        nchapters["n"] = len(tl.chapters)
        key = mix_key(tl, style)
        made = render_files(tl, scratch, style, title, wav=wav, per_chapter=per_chapter, run=run, on_step=on_step)
        if not alive():
            raise Stopped()
        # Moved next to each other, then published by one conditional UPDATE.
        final = renders_dir(story_id) / str(rid)
        final.mkdir(parents=True, exist_ok=True)
        files = made["files"]
        names = [files[f]["path"] for f in ("m4a", "mp3", "wav", "chapters_txt") if f in files]
        names += [p["path"] for fmt in ("m4a", "mp3") for p in (files.get("per_chapter") or {}).get(fmt, [])]
        for name in names:
            os.replace(scratch / name, final / name)
        db.refresh(story)
        progress = _progress(story, step="done", outcome="completed", error="")
        # The render row first, then the story (the order Cancel locks them
        # in): either one matching nothing (cancelled, claimed again) and
        # nothing is published.
        row_done = db.query(models.SoundRender).filter(
            models.SoundRender.id == rid, models.SoundRender.status == "rendering").update(
            {"status": "completed", "error": "",
             "files_json": {"mix_key": key, "wav": bool(wav), "per_chapter": bool(per_chapter), **files},
             "chapters_json": made["chapters"], "loudness_json": made["loudness"],
             "duration_seconds": made["duration"], "script_version": story.script_version or 0},
            synchronize_session=False)
        done = 0
        if row_done == 1:
            done = sound_studio._mine(db.query(S), story_id, gen).update(
                {"status": _back(story), "claim_token": "", "progress_json": progress, "error": ""},
                synchronize_session=False)
        if row_done != 1 or done != 1:
            db.rollback()
            shutil.rmtree(final, ignore_errors=True)
            raise Stopped()
        db.commit()
        published = True
        outcome = "completed"
        db.refresh(story)
        sound_studio.story_event(db, story, "completed", detail="Render")
        db.commit()
        prune(db, story_id, keep=rid)
    except (Stopped, sound_studio._Superseded):
        db.rollback()
        outcome, error = "cancelled", CANCELLED
        log.info("sound story %s: render %s stopped (cancelled or claimed again)", story_id, rid)
    except RenderBlocked as e:
        db.rollback()
        error = str(e)
    except StepFailed as e:
        db.rollback()
        error = f"Rendering stopped: {e}. Nothing was charged; render again."
        log.warning("sound story %s: render %s failed: %s", story_id, rid, e)
    except Exception as e:  # noqa: BLE001
        db.rollback()
        log.exception("sound story %s: render %s failed", story_id, rid)
        error = f"Rendering stopped: {' '.join(str(e).split())[:300]}. Nothing was charged; render again."
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        try:
            if not published:
                _finish(db, story_id, gen, rid, outcome, error)
            # Not in flight any more, whatever happened (this job's generation only).
            sound_studio._held(db.query(S), story_id, gen).update({"claim_token": ""}, synchronize_session=False)
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            log.exception("sound story %s: render %s couldn't be closed", story_id, rid)


def _finish(db: Session, story_id: int, gen: str, rid: int, outcome: str, error: str) -> None:
    """A render that didn't publish: its row cancelled or failed (it keeps
    no files), and the story back to the status it had while this job still
    holds it (a Cancel already gave it back)."""
    S = models.SoundStory
    shutil.rmtree(renders_dir(story_id) / str(rid), ignore_errors=True)
    db.query(models.SoundRender).filter(models.SoundRender.id == rid,
                                        models.SoundRender.status.in_(("rendering", "queued"))).update(
        {"status": outcome, "error": error}, synchronize_session=False)
    story = db.get(S, story_id)
    if story is None:
        db.commit()
        return
    db.refresh(story)
    progress = _progress(story, step="done", outcome=outcome, error=error)
    done = sound_studio._mine(db.query(S), story_id, gen).update(
        {"status": _back(story), "claim_token": "", "progress_json": progress, "error": ""},
        synchronize_session=False)
    db.commit()
    if done == 1:
        db.refresh(story)
        sound_studio.story_event(db, story, "failed" if outcome == "failed" else "cancelled", detail="Render",
                                 error=error if outcome == "failed" else "")
        db.commit()


def prune(db: Session, story_id: int, *, keep: int) -> None:
    """After a finished render: every older render row goes, with its files;
    a newer one and one still rendering stay (decided in Python: no JSON
    column in SQL)."""
    R = models.SoundRender
    rows = db.query(R).filter(R.story_id == story_id).order_by(R.created_at.desc(), R.id.desc()).all()
    mine = next((r for r in rows if r.id == keep), None)
    if mine is None:
        return
    for r in rows:
        older = (r.created_at or datetime.min, r.id) < (mine.created_at or datetime.min, mine.id)
        if older and r.status != "rendering":
            shutil.rmtree(renders_dir(story_id) / str(r.id), ignore_errors=True)
            db.delete(r)
    db.commit()


# ---------- output ----------


def file_for(story_id: int, render: models.SoundRender, fmt: str,
             chapter: Optional[int] = None) -> Optional[tuple[Path, str]]:
    """(path, media type) of one file of a finished render, from its
    files_json only; None for an unknown format or chapter."""
    files = render.files_json or {}
    if fmt not in MEDIA_TYPES:
        return None
    if chapter is None:
        entry = files.get(fmt)
    else:
        entry = next((p for p in ((files.get("per_chapter") or {}).get(fmt) or [])
                      if isinstance(p, dict) and p.get("n") == chapter), None)
    if not isinstance(entry, dict) or not entry.get("path"):
        return None
    path = renders_dir(story_id) / str(render.id) / Path(str(entry["path"])).name
    return (path, MEDIA_TYPES[fmt]) if path.is_file() else None


def chapters_file(story_id: int, render: models.SoundRender) -> Optional[Path]:
    entry = (render.files_json or {}).get("chapters_txt")
    if not isinstance(entry, dict):
        return None
    path = renders_dir(story_id) / str(render.id) / Path(str(entry.get("path") or "")).name
    return path if path.is_file() else None


def ascii_slug(s: str) -> str:
    """An ASCII file name stem: accents dropped, anything else a dash."""
    import unicodedata

    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()
    return s[:60].strip("-") or "story"


def render_out(r: models.SoundRender, *, outdated: Optional[bool] = None) -> dict:
    files = r.files_json or {}
    base = f"/api/sound/stories/{r.story_id}/renders/{r.id}"
    out_files = []
    for fmt in ("m4a", "mp3", "wav"):
        f = files.get(fmt)
        if isinstance(f, dict):
            out_files.append({"format": fmt, "chapter": None, "bytes": f.get("bytes"), "duration": f.get("duration"),
                              "url": f"{base}/file?format={fmt}"})
    parts = []
    for fmt in ("m4a", "mp3"):
        for p in (files.get("per_chapter") or {}).get(fmt) or []:
            parts.append({"format": fmt, "chapter": p.get("n"), "index": p.get("index"), "title": p.get("title"),
                          "bytes": p.get("bytes"), "duration": p.get("duration"),
                          "url": f"{base}/file?format={fmt}&chapter={p.get('n')}"})
    txt = files.get("chapters_txt")
    out = {"id": r.id, "status": r.status, "error": r.error or "", "script_version": r.script_version or 0,
           "duration": r.duration_seconds, "files": out_files, "chapter_files": parts,
           "chapters_txt": ({"url": f"{base}/chapters.txt", "bytes": txt.get("bytes")}
                            if isinstance(txt, dict) else None),
           "chapters": r.chapters_json or [], "loudness": r.loudness_json or None,
           "wav": bool(files.get("wav")), "per_chapter": bool(files.get("per_chapter")),
           "created_at": r.created_at.isoformat() if r.created_at else None,
           "updated_at": r.updated_at.isoformat() if r.updated_at else None}
    if outdated is not None:
        out["outdated"] = outdated
    return out


def current_key(db: Session, story: models.SoundStory) -> tuple[Optional[str], bool]:
    """(the mix key of the story now, whether any clip blocks a render)."""
    doc, clips, rows, bad = plan_render(db, story)
    if not clips:
        return None, True
    style = sound_studio.style_of(story)
    return mix_key(render_timeline(doc, clips, rows, style), style), bool(bad)


def renders_out(db: Session, story: models.SoundStory) -> dict:
    """The newest finished render (`outdated` when its mix key isn't the
    story's now, or a clip now blocks a render), the newest render of any
    outcome, and the progress of one running."""
    R = models.SoundRender
    newest = (R.created_at.desc(), R.id.desc())
    done = db.query(R).filter(R.story_id == story.id, R.status == "completed").order_by(*newest).first()
    last = db.query(R).filter(R.story_id == story.id).order_by(*newest).first()
    out_done = None
    if done is not None:
        key, blocked = current_key(db, story)
        out_done = render_out(done, outdated=blocked or key != (done.files_json or {}).get("mix_key"))
    info = (story.progress_json or {}).get(RENDER_KEY) or {}
    running = story.status == "rendering" and (story.progress_json or {}).get(TASK_KEY) == RENDER_KEY
    return {"render": out_done, "last": render_out(last) if last is not None else None,
            "progress": {"running": running, "render_id": info.get("render_id"), "step": info.get("step") or "",
                         "blocks_done": int(info.get("blocks_done") or 0),
                         "blocks_total": int(info.get("blocks_total") or 0),
                         "chapter": int(info.get("chapter") or 0)}}
