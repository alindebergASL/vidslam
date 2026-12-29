"""Sound Studio clips: the voices and one-shot sound effects of a story.

A story's script (services/story_script.py) is cut into clips (build):
consecutive lines of the same speaker with the same tags and placement
merge into one voice clip of at most MAX_CLIP_CHARS characters (a longer
line is split at sentence ends; a run too long for one clip is cut after
anchor lines chosen by their own keys, so an edit moves only the cuts next
to it), and every `[sfx: ...]` cue is a sound clip. Cue lines (sound effects, pauses, beds) are never sent to a voice.
A line with nothing to say (only pause or manner tags) is a silence, never
a clip; a line with pause tags inside is cut there into one clip per piece,
each with the line's leading tags, the pauses' exact silences between them
(story_script.pause_pieces). A soft style (asmr, sleep) sends its sound
prompts with soft wording (soft_prompt), mixes them lower (SFX_MIX), reads
at the style's pace (sound_estimate.voice_speed) and de-esses its voices
(DEESS); an ASMR story also gets steady voice settings and longer silences.
A provider's 4xx on one clip (but 401, 402, 429) flags that clip and the
run goes on.

Every clip has a fingerprint: the text and tags, the voice, provider,
model, voice settings, seed and output format of a voice clip; the prompt,
seconds, loop and model of a sound. A finished clip with the same
fingerprint is reused for free, so editing one line re-bills only the clip
it is in, and Resume pays only for the clips still missing.

The clips job (story_clips_job, a claim with status 'generating') goes
clip by clip: before each paid call it re-reads the story's status in a
fresh session (a Cancel stops it there) and asks spend.over_budget_with
about that one call (over the cap: a failure Resume continues, "Budget
reached; raise the cap and resume"). Each clip is committed as soon as it
is made, then a progress event goes out.

Each voice clip is post-processed with ffmpeg (process_voice): 48 kHz
pcm_f32le WAV, silence trimmed at both ends, for whispered styles a 70 Hz
high-pass and a de-esser, then an EBU R128 measurement and a gain so every
clip of one character sits at the same loudness. A QA gate (qa) checks the
duration per character against the style's band, silence and clipping; a
failure is retried once with a new seed, a second failure is flagged on
the clip (shown in the editor), never a failure of the story.

One-shot sound effects (loop=False, through the guarded sound provider)
are cached in sound_assets by (normalised prompt, seconds, loop, model):
the same door sounds the same in every story and is paid for once.

Background beds and music are clips too, made and paid for by Generate (the
render stays free): one bed clip per distinct `@bed` prompt (a 30 s
seamless loop from the sound provider for an ambience bed, a piece from
the music provider for a music bed; settings `beds` off leaves them out),
a story-level bed from an ambient preset for an ASMR or sleep story with
no `@bed` cue (settings bed_preset: the exact vetted preset text, sent with
no context and no added words), and the story's music (settings
music_prompt), made in parts when the provider's longest call is shorter
(each part paid and cached on its own, so Resume pays only for the parts
still missing). A missing or outdated bed or music take blocks the render
like a voice clip (render_blocker).

Safety: prepare() runs, before anything is queued or paid, the checks a
save runs (sound_studio.check_script_text: the spoken words, what no voice
reads, the whole-story minors check and, on a clean deployment, the
explicit-content check), then story_script.check_story over the clips as
they will be sent (bed prompts with their soft wording, the story's music
prompt), with the voice each character is read with, whose pass the
provider guards require for every line, sound, bed and music prompt: each
of those calls passes the story's context. Only an exact vetted preset bed
goes without one.
"""
from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import logging
import math
import random
import re
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

from sqlalchemy.orm import Session

from .. import models
from ..config import get_settings
from . import sound_estimate, sound_studio, story_script
from .sound_studio import CLIPS_KEY, PREVIEW_KEY, REGEN_KEY, TASK_KEY
from .story_script import Item, StoryDoc

log = logging.getLogger("avs.sound_clips")

# The longest voice clip, in characters (under the safety check's windows,
# so every clip is judged whole).
MAX_CLIP_CHARS = 1800
# What ElevenLabs is asked for (part of the fingerprint).
OUTPUT_FORMAT = "mp3_44100_128"
SAMPLE_RATE = 48000
ELEVENLABS_MODELS = ("eleven_v4", "eleven_v3", "eleven_v4_turbo")
VOICE_PROVIDERS = ("elevenlabs", "openrouter", "mock")
# Styles read in a whisper: high-pass and de-esser, a quieter target.
WHISPER_STYLES = ("asmr", "whisper", "sleep", "meditation")
WHISPER_TAGS = frozenset({"whispers", "whispering", "breathy", "close to the mic", "murmurs"})
# Loudness of every clip of a character (LUFS) before the mix and master.
TARGET_LUFS = -20.0
WHISPER_TARGET_LUFS = -24.0
# The duration per spoken character a clip may have (seconds), by style.
SLOW_BAND = (0.035, 0.30)
DEFAULT_BAND = (0.025, 0.22)
SHORT_CHARS = 25
SHORT_BAND = (0.3, 8.0)
BREATH = 0.3
PREVIEW_MAX_MINUTES = 3
# A run of one speaker's lines longer than one clip is cut after the lines
# whose key hashes to 0 modulo this (and wherever the next line would not
# fit): the cuts follow the lines themselves, not the running length, so an
# edit moves at most the cuts next to it (see build).
ANCHOR_EVERY = 4
# The version of the post-processing (process_voice): part of a voice
# clip's fingerprint with the whisper chain, the loudness target and the
# sample rate, so a clip made under other settings is made again.
PROCESSING = "voice-post-2"
# What a clip whose audio the provider returned unreadable is flagged with.
UNREADABLE = "The provider returned unreadable audio."

BUDGET_REACHED = "Budget reached; raise the cap and resume"

# A background bed: one seamless loop this long (sound_estimate's "n x 30 s
# loop"), looped under its span by the render.
BED_UNIT_SECONDS = 30.0
# Settings bed_preset: the ambient sound preset it uses, for these styles,
# when the script has no @bed cue.
BED_PRESETS = {"rain": "rain", "fire": "fireplace"}
BED_PRESET_STYLES = ("asmr", "sleep")
# The cue key of the story's music (settings music_prompt).
MUSIC_KEY = "music"
# What a bed and music clip is (for messages).
KIND_LABELS = {"sfx": "sound effect", "bed": "background bed", "music": "music"}

# What the soft styles add to a sound effect's prompt (the prompt sent, so
# the checks judge it and its fingerprint and cache key carry it: an old
# loud take is never reused for them). Milder for sleep; other styles send
# the prompt as written.
SFX_SOFT_WORDS = {
    "asmr": "soft and muffled, distant, heard from indoors, gentle, no sharp or loud attack",
    "sleep": "soft and gentle, low volume",
}
# Where the preview mix puts a soft style's sound effects against the voice:
# (gain dB, peak limit as a linear level) so no transient jumps out.
SFX_MIX = {"asmr": (-9.0, 0.25), "sleep": (-5.0, 0.4)}
# The de-esser a soft style's voice clips get (process_voice; part of the
# fingerprint). Other whispered styles keep the plain "deesser".
DEESS = {"asmr": "deesser=i=0.4:m=0.5:f=0.45", "sleep": "deesser=i=0.2:m=0.4:f=0.45"}
# ASMR spacing in the preview mix (seconds after a voice clip, by what comes
# next), stretched by up to ASMR_SLOWDOWN toward the end of the story.
ASMR_GAPS = {"part": 1.2, "line": 1.5, "paragraph": 4.0, "chapter": 8.0}
ASMR_SLOWDOWN = 0.25
# A provider's refusal of one clip (an HTTP 4xx but these) flags that clip
# and the run goes on; these, a 5xx or a network error stop the run.
STOPPING_STATUSES = (401, 402, 429)
PROVIDER_NAMES = {"elevenlabs": "ElevenLabs", "openrouter": "OpenRouter"}


class BudgetReached(RuntimeError):
    """The next paid call would go past the monthly cap."""


class Stopped(Exception):
    """Cancelled (or the claim was replaced) before the next paid call."""


class NothingToVoice(ValueError):
    """The script has no line or sound to make."""


class VoiceNotAllowed(ValueError):
    """A character's voice id isn't a valid id or (adult features on) isn't
    one of the voices the provider lists."""


class VoiceListUnavailable(RuntimeError):
    """The provider's voice list couldn't be read, so a voice can't be checked."""


# A provider voice id (as schemas.sound.VOICE_ID_RE): it goes into a URL path.
VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# A voice whose name, description or labels say this sounds like a child:
# never used for any speaker where adult features are on. A bare "young" is
# not a child: ElevenLabs gives many adult voices the age label "young"
# (young adult); "a young girl" is still caught by "girl".
CHILD_VOICE_RE = re.compile(r"\b(child|children|childlike|childish|kid|kids|kiddo|kiddie|youngster|youngsters|"
                            r"teen|teens|teenage|teenager|teenagers|tween|tweens|boy|boys|girl|girls|little|"
                            r"toddler|toddlers|baby|babies|infant)\b", re.I)
# What a clip is flagged with when a voice read something other than its line.
MISREAD = "The voice didn't read the line as written (not kept)."


# ---------- building the clips ----------


@dataclass
class Clip:
    """One clip to make: a voice clip (one or more lines merged, or a part
    of a long line), a sound effect, a background bed or the music."""

    key: str
    kind: str  # voice | sfx | bed | music
    chapter: int
    seq: int
    item: Item
    item_keys: list[str] = field(default_factory=list)
    lines: list[int] = field(default_factory=list)
    part: int = 0
    provider: str = ""
    model: str = ""
    voice_id: str = ""
    seed: Optional[int] = None
    voice_settings: Optional[dict] = None
    fingerprint: str = ""
    chars: int = 0
    cost: float = 0.0
    seconds: float = 0.0
    asset_key: str = ""
    # Post-processing of a voice clip (in the fingerprint).
    whisper: bool = False
    target: float = TARGET_LUFS
    deess: str = ""
    # The speed sent to the voice (None: none sent).
    speed: Optional[float] = None
    # A piece of a line cut at its pause tags: the line as written (judged
    # whole) and the silence after the piece (else a breath).
    whole: Optional[Item] = None
    gap: Optional[float] = None
    # The prompt a sound effect, bed or music is sent with (soft_prompt).
    sent_prompt: str = ""
    # A bed: its layer (ambience | music) and every @bed cue that starts it
    # (judged where each comes); `preset`: an exact vetted ambient preset
    # (sent with no context). A bed or music: the seconds made, and for
    # music (or a music bed) each part's length (one call each).
    layer: str = ""
    occurrences: list[Item] = field(default_factory=list)
    preset: bool = False
    length: float = 0.0
    parts: list[float] = field(default_factory=list)

    @property
    def text(self) -> str:
        return self.item.voice_text if self.kind == "voice" else (self.sent_prompt or self.item.prompt)

    @property
    def music(self) -> bool:
        """Made by the music provider: the story's music, or a music bed."""
        return self.kind == "music" or (self.kind == "bed" and self.layer == "music")

    def to_out(self) -> dict:
        it = self.item
        out = {"key": self.key, "kind": self.kind, "chapter": self.chapter, "seq": self.seq,
               "lines": list(self.lines), "items": list(self.item_keys), "part": self.part,
               "cost": round(self.cost, 4), "est_seconds": round(self.seconds, 1)}
        if self.kind == "voice":
            out.update({"speaker": it.speaker, "tags": list(it.tags), "text": it.text, "chars": self.chars,
                        "provider": self.provider, "model": self.model})
        elif self.kind in ("bed", "music"):
            out.update({"prompt": self.sent_prompt or it.prompt, "layer": self.layer, "seconds": self.length,
                        "loop": True, "preset": self.preset, "parts": len(self.parts)})
        else:
            out.update({"prompt": it.prompt, "seconds": float(it.seconds or story_script.DEFAULT_SFX_SECONDS),
                        "placement": it.placement, "asset_id": it.asset_id})
        return out


def soft_prompt(prompt: str, style: str) -> str:
    """The prompt a sound effect is sent with: for a soft style
    (SFX_SOFT_WORDS) the prompt with its soft wording added, deterministic
    (else, or when that would pass story_script.PROMPT_MAX_CHARS, as
    written)."""
    words = SFX_SOFT_WORDS.get((style or "").lower())
    prompt = " ".join(str(prompt or "").split())
    if not words or not prompt:
        return prompt
    out = f"{prompt.rstrip(' .,;')}, {words}"
    return out if len(out) <= story_script.PROMPT_MAX_CHARS else prompt


def _norm_prompt(prompt: str) -> str:
    return " ".join(str(prompt or "").lower().split())


def sound_model() -> str:
    """The model one-shot sounds are made with (part of the cache key)."""
    s = get_settings()
    return "mock/sound" if s.music_is_mocked() else str(s.elevenlabs_sound_model_id)


def sfx_key(prompt: str, seconds: float, loop: bool, model: str, variation: "int | str" = 0) -> str:
    """The cache key of a generated sound (SoundAsset.key_hash): the same
    prompt (normalised), length, loop and model is the same sound. A
    variation past the first (the effects tool's 1-3) is its own sound; a
    regenerated cue passes a nonce (regen_variation), so it is always a
    new sound, never one of the effects tool's or another story's."""
    parts: list = [_norm_prompt(prompt), round(float(seconds), 2), bool(loop), str(model or "")]
    if isinstance(variation, str) and variation:
        parts.append(variation)
    elif variation:
        parts.append(int(variation))
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()


def regen_variation(story_id: int) -> str:
    """The variation of a regenerated sound cue: its own key, never cached."""
    return f"regen:{int(story_id)}:{uuid.uuid4().hex}"


def bed_key(layer: str, sent_prompt: str) -> str:
    """The cue key of a bed clip: one per layer and prompt as sent, however
    many @bed cues start it."""
    return "b" + hashlib.sha1(f"{layer}\0{_norm_prompt(sent_prompt)}".encode("utf-8")).hexdigest()[:23]


def _made_with(base: str, model: str, seconds: float, loop: bool, parts: list[float]) -> str:
    """A bed's or the music's fingerprint: what it says (`base`) and how it
    is made (the model and its route, the length, loop and the parts), so
    a take made another way (another model, a mock take on a real
    provider, another length) is made again, as a sound effect's is."""
    return sound_estimate._digest(base, "made-with", str(model or ""), round(float(seconds), 2), bool(loop),
                                  [round(float(p), 1) for p in parts])


def bed_fingerprint(item: Item, model: Optional[str] = None) -> str:
    """The fingerprint of a bed clip (`item`: its @bed cue with the prompt
    as sent): the bed's own (sound_estimate.cue_fingerprint) and how it is
    made: an ambience bed's sound model and BED_UNIT_SECONDS loop, a music
    bed's music model, length and parts."""
    base = sound_estimate.cue_fingerprint(item)
    if item.layer == "music":
        secs = music_seconds()
        return _made_with(base, music_model(), secs, True, music_parts(secs))
    return _made_with(base, sound_model() if model is None else model, BED_UNIT_SECONDS, True, [])


def music_clip_fingerprint(prompt: str) -> str:
    """The fingerprint of the story's music: its prompt
    (sound_estimate.music_fingerprint), the music model, length and parts."""
    secs = music_seconds()
    return _made_with(sound_estimate.music_fingerprint(prompt), music_model(), secs, True, music_parts(secs))


def last_heard(doc: StoryDoc) -> int:
    """The index of the story's last item that is heard (a line with words
    or a sound cue), -1 for none: a bed cue after it is never heard, so it
    isn't made or paid for. The same rule as the bus's fade-out
    (audio_mix.plan_bus fades out from the end of the last line or sound):
    a bed cued before the last heard item plays until the bus fades out."""
    return max((n for n, it in enumerate(doc.items)
                if it.kind == "sfx" or (it.kind == "speech" and story_script.silence_seconds(it) is None)),
               default=-1)


def preset_prompt(name: str) -> str:
    """The exact text of an ambient sound preset as the app sends it (vetted:
    services/vetted_audio.py), "" for an unknown one."""
    from . import ambient

    pid = BED_PRESETS.get(str(name or ""))
    preset = next((p for p in ambient.SOUND_PRESETS if p.id == pid), None)
    return (preset.prompt + ambient.SOUND_PRESET_SUFFIX) if preset and preset.prompt else ""


def bed_preset(settings: Optional[dict], style: str) -> str:
    """The preset a story-level bed uses (settings bed_preset), "" for none:
    beds on, an ASMR or sleep story."""
    settings = settings or {}
    if settings.get("beds") is False or (style or "").lower() not in BED_PRESET_STYLES:
        return ""
    name = str(settings.get("bed_preset") or "")
    return name if name in BED_PRESETS else ""


def music_model() -> str:
    """The route and model a story's music is made with (part of the cache
    key of each part)."""
    from .model_registry import active_model, provider_for

    m = str(active_model("music") or "")
    return f"{provider_for('music', m)}/{m}"


def music_seconds() -> float:
    return max(10.0, float(get_settings().sound_music_seconds or 60.0))


def music_parts(seconds: float) -> list[float]:
    """The lengths of the calls one piece of `seconds` is made of: one when
    the provider's longest call allows, else equal parts that crossfade
    into it (as ambient.music_parts)."""
    from . import ambient
    from .renderer import MUSIC_JOIN_CROSSFADE

    cap = float(ambient.music_cap_seconds())
    if seconds <= cap:
        return [round(float(seconds), 1)]
    n = math.ceil((seconds - MUSIC_JOIN_CROSSFADE) / (cap - MUSIC_JOIN_CROSSFADE))
    each = (seconds + MUSIC_JOIN_CROSSFADE * (n - 1)) / n
    return [round(min(cap, each), 1)] * n


def music_part_text(prompt: str, i: int, n: int) -> str:
    """What part `i` (0-based) of `n` is sent with: the prompt alone for one
    part, else with the app's fixed part note (registry.music_part_prompt,
    which the guard leaves out of its checks)."""
    from ..providers.registry import music_part_prompt

    return prompt if n <= 1 else music_part_prompt(prompt, i + 1, n)


def music_part_keys(clip: "Clip", variation: "int | str" = 0) -> list[str]:
    """The cache key of every part of a music clip (sfx_key of each part as
    sent): a part made before, by any story, is free."""
    model = music_model()
    n = len(clip.parts)
    return [sfx_key(music_part_text(clip.text, i, n), secs, False, model, variation)
            for i, secs in enumerate(clip.parts)]


_SENTENCE_RE = re.compile(r"(?<=[.!?…])\s+|(?<=[.!?…][\"'”’)])\s+")


def split_text(text: str, limit: int) -> list[str]:
    """`text` in pieces of at most `limit` characters, cut at sentence ends
    (a sentence longer than that between words)."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return [text]
    out: list[str] = []
    buf = ""
    for sent in _SENTENCE_RE.split(text):
        while len(sent) > limit:
            cut = sent.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            if buf:
                out.append(buf)
                buf = ""
            out.append(sent[:cut].strip())
            sent = sent[cut:].strip()
        if not sent:
            continue
        if buf and len(buf) + 1 + len(sent) > limit:
            out.append(buf)
            buf = sent
        else:
            buf = f"{buf} {sent}".strip()
    if buf:
        out.append(buf)
    return [p for p in out if p]


def _lead(tags: list[str]) -> str:
    return "".join(f"[{t}] " for t in tags)


def _mergeable(a: Item, b: Item) -> bool:
    return (a.speaker == b.speaker and list(a.tags) == list(b.tags) and a.pan == b.pan
            and a.chapter == b.chapter and not a.instructions and not b.instructions
            and bool(a.text.strip()) and bool(b.text.strip()))


def _wpm(style: str) -> float:
    return float(story_script.WPM_BY_STYLE.get((style or "").lower(), story_script.DEFAULT_WPM))


def _whispered(tags: Iterable[str], style: str) -> bool:
    return (style or "").lower() in WHISPER_STYLES or bool(set(tags) & WHISPER_TAGS)


def _loudness_target(speaker: str, cast: Optional[dict], style: str) -> float:
    member = (cast or {}).get(speaker) if isinstance(cast, dict) else None
    if isinstance(member, dict) and isinstance(member.get("loudness"), (int, float)):
        return max(-40.0, min(-10.0, float(member["loudness"])))
    return WHISPER_TARGET_LUFS if (style or "").lower() in WHISPER_STYLES else TARGET_LUFS


def _anchor(key: str) -> bool:
    """A line a long run is cut after (from its own key, see build)."""
    return int(hashlib.sha1(key.encode("utf-8")).hexdigest()[:8], 16) % ANCHOR_EVERY == 0


def _size(items: list[tuple[int, Item]], lead: str) -> int:
    return len(lead) + sum(len(" ".join(i.text.split())) + 1 for _, i in items)


def _pack(run: list[tuple[int, Item]]) -> list[list[tuple[int, Item]]]:
    """A run of mergeable lines in clips: the whole run when it fits in one,
    else cut after every anchor line (_anchor) and wherever the next line
    would not fit. The cuts come from the lines, not from where the run
    started, so an edit that grows or shrinks one line changes its own clip
    and at most the next ones up to the next anchor, never the rest of a
    long single-narrator chapter."""
    if not run:
        return []
    lead = _lead(run[0][1].tags)
    if _size(run, lead) <= MAX_CLIP_CHARS:
        return [run]
    out: list[list[tuple[int, Item]]] = []
    chunk: list[tuple[int, Item]] = []
    for pair in run:
        if chunk and _size(chunk + [pair], lead) > MAX_CLIP_CHARS:
            out.append(chunk)
            chunk = []
        chunk.append(pair)
        if _anchor(pair[1].key):
            out.append(chunk)
            chunk = []
    if chunk:
        out.append(chunk)
    return out


def build(doc: StoryDoc, cast: Optional[dict] = None, settings: Optional[dict] = None) -> list[Clip]:
    """The clips of a parsed story, in order (see the module notes)."""
    settings = dict(settings or {})
    cast = cast if isinstance(cast, dict) else {}
    style = str(settings.get("style") or doc.style or "")
    wpm = _wpm(doc.style or str(settings.get("style") or ""))
    clips: list[Clip] = []
    run: list[tuple[int, Item]] = []
    # Script beds (settings beds): one clip per layer and prompt as sent,
    # for the cues that start before the last line or sound (last_heard: a
    # bed after it would never be heard, so it isn't made or paid for).
    beds_on = settings.get("beds") is not False
    beds: dict[str, Clip] = {}
    heard = last_heard(doc)

    def make(item: Item, raw: str, keys: list[str], lines: list[int], seq: int, part: int) -> Clip:
        item.key = "c" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:23]
        whisper = _whispered(item.tags, style)
        target = _loudness_target(item.speaker, cast, style)
        p = sound_estimate.voice_params(item.speaker, cast, settings)
        eleven = p["provider"] == "elevenlabs"
        vs = (sound_estimate.default_voice_settings(item.speaker, cast, settings) if eleven
              else p.get("voice_settings")) or None
        clip = Clip(key=item.key, kind="voice", chapter=item.chapter, seq=seq, item=item, item_keys=keys,
                    lines=lines, part=part, provider=p["provider"], model=p["model"], voice_id=p["voice"],
                    seed=int(p["seed"]) if isinstance(p.get("seed"), (int, float)) else None,
                    voice_settings=vs, whisper=whisper, target=target,
                    deess=DEESS.get(style.lower(), "") if whisper else "",
                    # Only ElevenLabs takes a speed (an OpenRouter voice reads
                    # at its own pace: nothing is sent, nothing in the hash).
                    speed=sound_estimate.voice_speed(item.speaker, cast, settings) if eleven else None)
        # The post-processing is in it too: a clip made with another
        # whisper chain, loudness target or sample rate is made again.
        parts: list = ["voice-clip", item.voice_text, item.tags, clip.voice_id, clip.provider, clip.model,
                       clip.voice_settings, clip.seed, OUTPUT_FORMAT, item.instructions,
                       PROCESSING, SAMPLE_RATE, whisper, round(target, 2)]
        # Added only when set, so the clips of every other story keep theirs.
        if clip.speed is not None:
            parts.append(["speed", clip.speed])
        if clip.deess:
            parts.append(["deess", clip.deess])
        clip.fingerprint = sound_estimate._digest(*parts)
        clip.chars = sound_estimate.billed_chars(item, clip.provider, clip.model)
        clip.cost = clip.chars / 1000.0 * sound_estimate.voice_rate(clip.provider, clip.model)
        clip.seconds = story_script.item_seconds(item, wpm)
        return clip

    def voice(items: list[tuple[int, Item]]) -> None:
        first = items[0][1]
        lead = _lead(first.tags)
        joined = " ".join(" ".join(i.text.split()) for _, i in items)
        pieces = split_text(joined, max(200, MAX_CLIP_CHARS - len(lead))) if joined else [""]
        keys = [i.key for _, i in items]
        for part, piece in enumerate(pieces):
            item = Item(kind="speech", line=first.line, chapter=first.chapter, speaker=first.speaker,
                        tags=list(first.tags), pan=first.pan, text=piece, instructions=first.instructions)
            raw = "\0".join(keys) + f"\0{part if len(pieces) > 1 else ''}"
            clips.append(make(item, raw, keys, sorted({i.line for _, i in items}), items[0][0] * 100 + part, part))

    def paused(n: int, line: Item, pieces: list[tuple[Item, float]]) -> None:
        """A line cut at its pause tags: a clip per piece, the pause's
        exact silence after each."""
        for part, (item, gap) in enumerate(pieces):
            clip = make(item, f"{line.key}\0pause-piece\0{part}", [line.key], [line.line], n * 100 + part, part)
            # The last piece with no pause after it: the usual gap.
            clip.whole, clip.gap = line, (gap if gap > 0 or part < len(pieces) - 1 else None)
            clip.seconds += max(0.0, gap - BREATH)
            clips.append(clip)

    def flush() -> None:
        nonlocal run
        for chunk in _pack(run):
            voice(chunk)
        run = []

    model = sound_model()
    for n, it in enumerate(doc.items):
        if it.kind == "comment":
            continue
        if it.kind == "speech" and story_script.silence_seconds(it) is not None:
            # Nothing to say (only pause or manner tags): a silence in the
            # mix, never a clip (no paid call, nothing to estimate).
            flush()
            continue
        if it.kind == "speech" and len(it.voice_text) <= MAX_CLIP_CHARS:
            pieces = story_script.pause_pieces(it)
            if pieces:
                flush()
                paused(n, it, pieces)
                continue
        if it.kind == "speech":
            # ASMR: a paragraph (a blank line in the script) ends a clip, so
            # the mix can leave its longer silence there (_asmr_gap).
            if run and _mergeable(run[-1][1], it) and not (style.lower() == "asmr"
                                                           and _blank_between(doc, run[-1][1].line, it.line)):
                run.append((n, it))
                continue
            flush()
            run = [(n, it)]
            continue
        flush()
        if it.kind == "sfx":
            secs = float(it.seconds or story_script.DEFAULT_SFX_SECONDS)
            clip = Clip(key=it.key, kind="sfx", chapter=it.chapter, seq=n * 100, item=it, item_keys=[it.key],
                        lines=[it.line], provider="library" if it.asset_id else "", model=model,
                        seconds=secs if it.placement == "after" else 0.0)
            clip.sent_prompt = "" if it.asset_id else soft_prompt(it.prompt, style)
            clip.asset_key = "" if it.asset_id else sfx_key(clip.sent_prompt, secs, False, model)
            clip.fingerprint = sound_estimate._digest("sfx-clip", it.asset_id or "", _norm_prompt(clip.sent_prompt),
                                                      secs, False, "" if it.asset_id else model)
            clip.cost = 0.0 if it.asset_id else secs * float(get_settings().cost_sound_per_second)
            clips.append(clip)
        elif it.kind == "bed" and it.action == "start" and it.prompt and beds_on and n < heard:
            sent = soft_prompt(it.prompt, style)
            key = bed_key(it.layer, sent)
            if key in beds:
                beds[key].occurrences.append(it)
                beds[key].item_keys.append(it.key)
                beds[key].lines.append(it.line)
                continue
            clip = _bed_clip(key, it, sent, n * 100, model)
            beds[key] = clip
            clips.append(clip)
    flush()
    preset = bed_preset(settings, style)
    if preset and not any(it.kind == "bed" and it.action == "start" for it in doc.items):
        # A story-level bed: the exact vetted preset, never reworded.
        prompt = preset_prompt(preset)
        item = Item(kind="bed", line=0, chapter=doc.chapters[0].index if doc.chapters else 0,
                    key=f"bedpreset-{preset}", layer="ambience", action="start", prompt=prompt)
        clip = _bed_clip(f"bedpreset-{preset}", item, prompt, 10 ** 9, model)
        clip.preset, clip.item_keys, clip.lines = True, [], []
        clips.append(clip)
    for prompt in sound_studio.music_prompts(settings):
        # The story's music: its prompt exactly as check_story judges it.
        item = Item(kind="bed", line=0, chapter=0, key=MUSIC_KEY, layer="music", action="start", prompt=prompt)
        secs = music_seconds()
        parts = music_parts(secs)
        clip = Clip(key=MUSIC_KEY, kind="music", chapter=0, seq=10 ** 9 + 1, item=item, item_keys=[], lines=[],
                    model=music_model(), sent_prompt=prompt, layer="music", length=secs, parts=parts,
                    fingerprint=music_clip_fingerprint(prompt),
                    cost=len(parts) * float(get_settings().cost_music_per_generation))
        clips.append(clip)
    return clips


def _bed_clip(key: str, it: Item, sent: str, seq: int, model: str) -> Clip:
    """A bed clip: an ambience bed is one BED_UNIT_SECONDS seamless loop
    from the sound provider (cached like a sound effect), a music bed a
    piece from the music provider (in parts, as the story's music). The
    fingerprint: bed_fingerprint of the prompt as sent."""
    s = get_settings()
    clip = Clip(key=key, kind="bed", chapter=it.chapter, seq=seq, item=it, item_keys=[it.key], lines=[it.line],
                sent_prompt=sent, layer=it.layer, occurrences=[it],
                fingerprint=bed_fingerprint(dataclasses.replace(it, prompt=sent), model))
    if it.layer == "music":
        clip.model = music_model()
        clip.length = music_seconds()
        clip.parts = music_parts(clip.length)
        clip.cost = len(clip.parts) * float(s.cost_music_per_generation)
    else:
        clip.model = model
        clip.length = BED_UNIT_SECONDS
        clip.asset_key = sfx_key(sent, BED_UNIT_SECONDS, True, model)
        clip.cost = float(s.cost_sound_per_generation)
    return clip


def plan(story: models.SoundStory) -> tuple[StoryDoc, list[Clip]]:
    doc = sound_studio.parse_story(story)
    return doc, build(doc, story.cast_json, story.settings_json)


def clip_doc(doc: StoryDoc, clips: list[Clip], library: Optional[dict[int, str]] = None) -> StoryDoc:
    """The story as its clips will be sent (merged lines, split parts, the
    sound and bed prompts): what check_story judges and its pass covers. A
    Library cue (`[sfx: #id]`) is judged by its sound's own prompt
    (`library`: {asset id: prompt}) where it comes in the story, with the
    cast in view, as a described sound is. Each @bed cue a bed clip makes
    is judged with the prompt exactly as sent (a soft style's wording
    added). The story's music is judged from its music_prompts (prepare);
    a preset bed is an exact vetted text, sent with no context."""
    library = library or {}
    # In story order: each line, sound and bed cue is judged in its own
    # window, where it comes (a bed cue repeated later with it).
    at = {}
    for n, it in enumerate(doc.items):
        at.setdefault(it.key, n)
    placed: list[tuple[int, int, Item]] = []

    def put(key: str, item: Item) -> None:
        placed.append((at.get(key, len(doc.items)), len(placed), item))

    whole: set[str] = set()
    for c in clips:
        if c.kind == "voice" and c.whole is not None:
            # A line voiced in pieces is judged whole, as written (the pass
            # covers each piece: story_script.check_story).
            if c.whole.key not in whole:
                whole.add(c.whole.key)
                put(c.whole.key, c.whole)
        elif c.kind == "voice":
            put(c.item_keys[0] if c.item_keys else c.item.key, c.item)
        elif c.kind == "sfx" and c.item.prompt:
            # Judged as it is sent (with a soft style's wording).
            put(c.item.key, dataclasses.replace(c.item, prompt=c.sent_prompt or c.item.prompt))
        elif c.kind == "sfx" and c.item.asset_id and library.get(int(c.item.asset_id)):
            put(c.item.key, dataclasses.replace(c.item, prompt=library[int(c.item.asset_id)], asset_id=None))
        elif c.kind == "bed" and not c.preset:
            for it in c.occurrences:
                put(it.key, dataclasses.replace(it, prompt=c.sent_prompt))
    items = [it for _, _, it in sorted(placed, key=lambda x: (x[0], x[1]))]
    return StoryDoc(chapters=[], cast=doc.cast, beds=[], items=items, warnings=[], est_seconds=doc.est_seconds,
                    style=doc.style)


def voices_for(doc: StoryDoc, cast: Optional[dict], settings: Optional[dict]) -> dict:
    """{NAME: {"voice_id", "provider"}}: the voice each character is read
    with (check_story binds its pass to them)."""
    out = {}
    for name in doc.cast:
        p = sound_estimate.voice_params(name, cast, settings)
        out[name] = {"voice_id": p["voice"], "provider": p["provider"]}
    return out


# ---------- safety, gates and prices ----------


def _voice_words(v: dict) -> str:
    parts: list = [v.get("name"), v.get("description")]
    labels = v.get("labels")
    if isinstance(labels, dict):
        parts += list(labels.values())
    elif isinstance(labels, (list, tuple)):
        parts += list(labels)
    return " ".join(str(p) for p in parts if p).replace("_", " ").replace("-", " ")


def child_voice(v: dict) -> bool:
    """Whether a listed voice's name, description or labels say it sounds
    like a child (CHILD_VOICE_RE: a child, kid, teen, boy, girl, toddler or
    baby; not a bare "young", which labels many adult voices)."""
    return bool(CHILD_VOICE_RE.search(_voice_words(v)))


def voice_choices(provider: str = "", model: str = "") -> dict:
    """The voices a character can be given on this route (free to ask):
    {"voices": [{"voice_id", "name", "preview_url", "about"}], "usual": the
    name of the voice used when none is chosen, or "", "usual_ok": whether
    a character can be left on it}. A voice check_voices would refuse (a child's, where adult features are on) or
    with an id it wouldn't take is left out. Raises as get_tts_for does, or
    VoiceListUnavailable."""
    from ..providers.registry import get_tts_for
    from . import content_mode
    from .provider_keys import ProviderUnavailable

    try:
        tts = get_tts_for(provider, model)
        listed = tts.list_voices() or []
        usual_id = str(tts.resolve_voice("") or "")
    except (ProviderUnavailable, ValueError):
        raise
    except Exception as e:  # noqa: BLE001 — a provider error
        log.warning("voice list of %s could not be read: %s", provider or "the default", str(e)[:300])
        raise VoiceListUnavailable("The voice list couldn't be read; try again.") from None
    grown = content_mode.features()
    out, usual, usual_ok = [], "", True
    for v in listed:
        vid = str(v.get("voice_id") or "") if isinstance(v, dict) else ""
        if not VOICE_ID_RE.match(vid):
            continue
        name = str(v.get("name") or vid)
        if grown and child_voice(v):
            usual_ok = usual_ok and vid != usual_id
            continue
        if vid == usual_id:
            usual = name
        labels = v.get("labels") if isinstance(v.get("labels"), dict) else {}
        about = [str(labels.get(k) or "").replace("_", " ").strip()
                 for k in ("gender", "age", "accent", "descriptive", "description")]
        out.append({"voice_id": vid, "name": name, "preview_url": str(v.get("preview_url") or ""),
                    "about": ", ".join(dict.fromkeys(x for x in about if x))[:120]})
    return {"voices": sorted(out, key=lambda x: x["name"].lower()), "usual": usual, "usual_ok": usual_ok}


def check_voices(names: Iterable[str], cast: Optional[dict], settings: Optional[dict]) -> None:
    """The voice every character in `names` is read with: a valid id
    (VoiceNotAllowed); and where adult features are on, one of the voices
    the provider lists (list_voices: VoiceNotAllowed otherwise, the mock
    reads any id) whose name and labels don't say it is a child's voice
    (child_voice)
    (UnsafeScriptError, for any speaker). The usual voice (no id) is judged
    the same way when the provider lists it; one it doesn't list, or whose
    list can't be read, is the deployment's own choice and is taken.
    VoiceListUnavailable when the list a chosen voice needs can't be read."""
    from ..providers.mock_tts import MockTTSProvider
    from ..providers.registry import get_tts_for, unwrap
    from . import content_mode
    from .provider_keys import ProviderUnavailable
    from .safety import UnsafeScriptError

    routes: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for name in names:
        p = sound_estimate.voice_params(name, cast, settings)
        vid = str(p.get("voice") or "").strip()
        if vid and not VOICE_ID_RE.match(vid):
            raise VoiceNotAllowed(f"{name}'s voice id isn't a valid voice id (1-64 letters, digits, '_' or '-').")
        routes.setdefault((p["provider"], p["model"]), []).append((name, vid))
    if not routes or not content_mode.features():
        return
    for (provider, model), members in sorted(routes.items()):
        chosen = any(vid for _, vid in members)
        usual_id = ""
        try:
            tts = get_tts_for(provider, model)
            listed = tts.list_voices() or []
            if not all(vid for _, vid in members) and hasattr(tts, "resolve_voice"):
                usual_id = str(tts.resolve_voice("") or "")
        except Exception as e:  # noqa: BLE001 — nothing can be checked
            if not chosen:
                log.warning("the usual %s voice could not be checked: %s", provider, str(e)[:300])
                continue
            if isinstance(e, ProviderUnavailable):
                raise
            if isinstance(e, ValueError):  # an unknown provider, an OpenRouter voice without a model
                raise VoiceNotAllowed(str(e)) from None
            raise VoiceListUnavailable(f"The {provider} voice list couldn't be read, so the voices can't be "
                                       f"checked; try again. ({str(e)[:120]})") from None
        by_id = {str(v.get("voice_id") or ""): v for v in listed if isinstance(v, dict)}
        any_id = isinstance(unwrap(tts), MockTTSProvider)
        for name, vid in members:
            v = by_id.get(vid or usual_id)
            if not vid:
                if v is not None and child_voice(v):
                    raise UnsafeScriptError(f"{name} has no voice chosen, and this service's usual voice is "
                                            "labelled as a child's voice; pick an adult voice from the list.")
                continue
            if v is None:
                if any_id:
                    continue
                raise VoiceNotAllowed(f"{name}'s voice {vid} isn't one of the {provider} voices; pick one "
                                      "from the list, or add it to your voices there first.")
            if child_voice(v):
                raise UnsafeScriptError(f"{name}'s voice is labelled as a child's voice; pick an "
                                        "adult voice.")


def prepare(story: models.SoundStory) -> tuple[StoryDoc, list[Clip], "story_script.StoryCheck"]:
    """Every check before anything is voiced or generated (a refusal costs
    $0): the checks a save runs (sound_studio.check_script_text), then
    check_story over the clips as they will be sent, with each
    character's voice. Returns (doc, clips, the story check whose context
    and pass go to every provider call). Raises UnsafeScriptError,
    NothingToVoice, VoiceNotAllowed or VoiceListUnavailable (check_voices)."""
    settings = dict(story.settings_json or {})
    style = str(settings.get("style") or "")
    if not (story.script_text or "").strip():
        raise NothingToVoice("There is no script to voice yet.")
    doc = sound_studio.check_script_text(story.script_text or "", style=style, title=story.title or "",
                                         premise=story.premise or "", settings=settings)
    doc = doc or sound_studio.parse_story(story)
    clips = build(doc, story.cast_json, settings)
    if not clips:
        raise NothingToVoice("There is nothing to voice: the script has no lines or sound effects.")
    check_voices(doc.cast, story.cast_json, settings)
    library = library_prompts(story, clips)
    # The music prompt too: every music call is sent with this check.
    check = story_script.check_story(clip_doc(doc, clips, library), title=story.title or "",
                                     premise=story.premise or "", voices=voices_for(doc, story.cast_json, settings),
                                     music_prompts=sound_studio.music_prompts(settings))
    return doc, clips, check


def library_prompts(story: models.SoundStory, clips: Iterable[Clip]) -> dict[int, str]:
    """{asset id: prompt} of every Library sound the clips use, for
    check_story to judge with this story's cast and facts (a Library sound
    was checked alone when it was made, never next to this story's lines).
    A sound that is gone is NothingToVoice; one with no prompt to judge
    (nothing says what it is) is refused (UnsafeScriptError)."""
    from sqlalchemy.orm import object_session

    from .safety import UnsafeScriptError

    ids = sorted({int(c.item.asset_id) for c in clips if c.kind == "sfx" and c.item.asset_id})
    if not ids:
        return {}
    db = object_session(story)
    own = db is None
    if own:
        from ..db import SessionLocal

        db = SessionLocal()
    try:
        rows = {a.id: a for a in db.query(models.SoundAsset).filter(models.SoundAsset.id.in_(ids)).all()}
    finally:
        if own:
            db.close()
    out: dict[int, str] = {}
    for i in ids:
        a = rows.get(i)
        if a is None or not a.path or not Path(a.path).exists():
            raise NothingToVoice(f"Library sound #{i} isn't there any more; pick another or describe the sound.")
        prompt = " ".join(str(a.prompt or "").split())
        if not prompt:
            raise UnsafeScriptError(f"Library sound #{i} has no description, so it can't be checked with this "
                                    "story; describe the sound in the cue instead.")
        out[i] = prompt
    return out


def require_providers(clips: Iterable[Clip]) -> None:
    """The providers the clips need must be servable (ProviderUnavailable,
    a 409, before anything is claimed). Raises ValueError for an unknown
    provider or an OpenRouter voice without a model."""
    from . import provider_gate

    routes = {(c.provider, c.model) for c in clips if c.kind == "voice"}
    for provider, model in sorted(routes):
        if provider not in VOICE_PROVIDERS:
            raise ValueError(f"unknown voice provider: {provider!r}")
        if provider == "mock":
            continue
        if provider == "openrouter" and not model:
            raise ValueError("an OpenRouter voice needs a model")
        provider_gate.require_model("tts", "elevenlabs" if provider == "elevenlabs" else model)
    if any((c.kind == "sfx" and not c.item.asset_id) or (c.kind == "bed" and not c.music) for c in clips):
        provider_gate.require_sound()
    if any(c.music for c in clips):
        from .model_registry import require

        require("music")


def _rows(db: Session, story_id: int) -> list[models.SoundClip]:
    return (db.query(models.SoundClip).filter(models.SoundClip.story_id == story_id)
            .order_by(models.SoundClip.id).all())


def _has_audio(row: models.SoundClip) -> bool:
    """A finished take (done or flagged) whose audio is still there."""
    return bool(row.status in ("done", "flagged") and row.path and Path(row.path).exists())


def _usable(row: models.SoundClip) -> bool:
    return bool(row.selected and _has_audio(row))


# What a render (services/audio_mix.py) says about a clip it can't use.
MISSING_TAKE = "not made yet"
CHANGED_TAKE = "changed since it was made"
NO_AUDIO_TAKE = "no usable audio: make a new take, pick another take or edit the line"


def placeholder(row: models.SoundClip) -> bool:
    """A take that stands in for audio the provider never gave: a refusal,
    a misread or unreadable take, or silence (a short silence, flagged)."""
    params = row.params_json or {}
    qa_ = params.get("qa") or {}
    return bool(params.get("rejected") or qa_.get("unreadable") or qa_.get("silent"))


def selected_takes(db: Session, story_id: int) -> dict[str, models.SoundClip]:
    """{cue key: its selected take with audio}."""
    return {r.cue_key: r for r in _rows(db, story_id) if _usable(r)}


def render_blocker(clip: Clip, row: Optional[models.SoundClip]) -> Optional[str]:
    """Why a render can't use `clip` with `row`, its cue's selected take
    (None: it can). A placeholder isn't fixed by Generate (reuse keeps
    returning the selected take), so it says what is. Other flagged takes
    (outside the duration band, clipped, a kept retry) render as they are."""
    if row is None or not _usable(row):
        return MISSING_TAKE
    if row.fingerprint != clip.fingerprint:
        return CHANGED_TAKE
    if placeholder(row):
        return NO_AUDIO_TAKE
    return None


def _cached_assets(db: Session, keys: Iterable[str]) -> dict[str, models.SoundAsset]:
    keys = [k for k in set(keys) if k]
    if not keys:
        return {}
    rows = db.query(models.SoundAsset).filter(models.SoundAsset.key_hash.in_(keys)).all()
    return {r.key_hash: r for r in rows if r.path and Path(r.path).exists()}


def is_done(clip: Clip, rows: list[models.SoundClip]) -> bool:
    """Any finished take with the clip's fingerprint, selected or not, of
    this cue or another (reuse selects or copies it for free)."""
    return any(_has_audio(r) and r.fingerprint == clip.fingerprint for r in rows)


def estimate(db: Session, story: models.SoundStory, *, clips: Optional[list[Clip]] = None,
             keys: Optional[set[str]] = None, regenerate: bool = False) -> dict:
    """What making the clips costs now (the estimate line shape): voices by
    model and characters, sounds by the second, ambience beds per 30 s
    loop, music per part (every part a call). A clip already made (the
    same fingerprint), a sound, bed or music part in the shared cache, or a
    library sound is $0. `keys`: only those clips (a preview, a
    regenerate); `regenerate`: price them as new takes (nothing is
    reused)."""
    s = get_settings()
    if clips is None:
        clips = plan(story)[1]
    chosen = [c for c in clips if keys is None or c.key in keys]
    rows = [] if regenerate else _rows(db, story.id)
    cached = {} if regenerate else _cached_assets(db, (c.asset_key for c in chosen))
    groups: dict[tuple[str, str], dict] = {}
    sfx_secs = 0.0
    sfx_n = 0
    beds_n = 0
    music_tracks = 0
    music_parts_n = 0
    # Music parts are cached by what each part sends: two clips that send
    # the same parts (a music bed and the story's music with one prompt)
    # pay for them once.
    priced_parts: set[str] = set()
    skipped = 0
    stale = 0
    seen: set[str] = set()
    # Two clips with the same fingerprint (the same line in the same voice)
    # are made once: the second reuses the first for free.
    made: set[str] = set()
    for c in chosen:
        if c.kind == "sfx" and c.item.asset_id:
            # A Library sound costs nothing, a new take of it too.
            skipped += 1
            continue
        # A regenerated sound has its own key (regen_variation): always paid.
        if not regenerate and (is_done(c, rows) or (c.kind in ("sfx", "bed") and c.asset_key in cached)):
            skipped += 1
            # Free to fix, but the cue still plays another take (a voice
            # switched back, a new cue copying another's audio): Generate
            # puts the matching one in place at $0.
            if not any(r.cue_key == c.key and r.selected and _has_audio(r) and r.fingerprint == c.fingerprint
                       for r in rows):
                stale += 1
            continue
        if c.kind == "voice" and not regenerate:
            if c.fingerprint in made:
                skipped += 1
                continue
            made.add(c.fingerprint)
        if c.music:
            # Every part is a call; a part already in the cache is free
            # (Resume after the budget stopped the music part-way).
            keys_ = music_part_keys(c)
            have = {} if regenerate else _cached_assets(db, keys_)
            missing = [k for k in keys_ if k not in have and k not in priced_parts]
            if c.fingerprint in made or not missing:
                skipped += 1
                continue
            made.add(c.fingerprint)
            priced_parts.update(missing)
            music_tracks += 1
            music_parts_n += len(missing)
            continue
        if c.kind == "bed":
            if c.asset_key in seen:
                skipped += 1
                continue
            seen.add(c.asset_key)
            beds_n += 1
            continue
        if c.kind == "voice":
            g = groups.setdefault((c.provider, c.model), {"chars": 0, "speakers": [], "clips": 0})
            g["chars"] += c.chars
            g["clips"] += 1
            if c.item.speaker not in g["speakers"]:
                g["speakers"].append(c.item.speaker)
        else:
            if c.asset_key in seen:
                skipped += 1
                continue
            seen.add(c.asset_key)
            sfx_secs += float(c.item.seconds or story_script.DEFAULT_SFX_SECONDS)
            sfx_n += 1
    lines: list[dict] = []
    for (provider, model), g in sorted(groups.items()):
        rate = sound_estimate.voice_rate(provider, model) / 1000.0
        who = ", ".join(n.title() for n in g["speakers"][:4]) + (" …" if len(g["speakers"]) > 4 else "")
        label = (f"Voice: {who} ({provider}{' ' + model if model else ''}, {g['clips']} clip"
                 f"{'s' if g['clips'] != 1 else ''}, {g['chars']:,} characters)")
        lines.append(sound_estimate._line(label, g["chars"], "char", rate))
    if sfx_n:
        lines.append(sound_estimate._line(f"Sound effects ({sfx_n}, {sfx_secs:g} s)", sfx_secs, "sec",
                                          float(s.cost_sound_per_second)))
    if beds_n:
        lines.append(sound_estimate._line(f"Ambience beds ({beds_n} \u00d7 {BED_UNIT_SECONDS:g} s loop)", beds_n,
                                          "sound", float(s.cost_sound_per_generation)))
    if music_parts_n:
        lines.append(sound_estimate._line(
            f"Music ({music_tracks} piece{'s' if music_tracks != 1 else ''}, {music_parts_n} "
            f"part{'s' if music_parts_n != 1 else ''})", music_parts_n, "part",
            float(s.cost_music_per_generation)))
    if skipped:
        lines.append(sound_estimate._line(f"Already made ({skipped} clip{'s' if skipped != 1 else ''})",
                                          skipped, "clip", 0.0))
    total = round(sum(line["cost"] for line in lines), 4)
    return {"currency": "USD", "total": total, "lines": lines, "is_estimate": True, "clips": len(chosen),
            "missing": len(chosen) - skipped, "stale": stale,
            "note": "Clips already made cost nothing again. A clip that fails its check is retried once "
                    "(paid again). Background beds and music are made here too, so mixing and export are "
                    "free."}


# ---------- audio ----------


@functools.lru_cache(maxsize=1)
def _script_option_removed() -> bool:
    """Whether this ffmpeg dropped -filter_complex_script (removed in
    ffmpeg 8; "-/filter_complex <file>" reads the graph from a file since
    7.1). Read once from the help text."""
    try:
        out = subprocess.run(["ffmpeg", "-hide_banner", "-h", "long"], capture_output=True, text=True,
                             errors="replace", timeout=30).stdout
    except Exception:  # noqa: BLE001 — no ffmpeg to ask: keep the long-standing option
        return False
    return "filter_complex_script" not in out


def _graph_from_file(path: Path) -> list[str]:
    """The ffmpeg arguments that read a filter graph from `path`, for
    whichever ffmpeg is installed."""
    if _script_option_removed():
        return ["-/filter_complex", str(path)]
    return ["-filter_complex_script", str(path)]


def _ffmpeg(args: list[str], timeout: float = 600.0) -> str:
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-y", *args], capture_output=True, text=True,
                          errors="replace", timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {proc.stderr[-600:]}")
    return proc.stderr


_STAT_RE = {
    "peak": re.compile(r"Peak level dB:\s*(-?[\d.]+|-inf)"),
    "rms": re.compile(r"RMS level dB:\s*(-?[\d.]+|-inf)"),
    "peak_count": re.compile(r"Peak count:\s*([\d.]+)"),
    "samples": re.compile(r"Number of samples:\s*([\d.]+)"),
    "lufs": re.compile(r"I:\s*(-?[\d.]+)\s*LUFS"),
}


def _num(pattern: re.Pattern, text: str, default: float) -> float:
    found = pattern.findall(text or "")
    if not found:
        return default
    v = found[-1]
    return float("-inf") if v == "-inf" else float(v)


# Shorter than this, EBU R128's 400 ms gate leaves no block and reports
# -70 LUFS: such a clip is measured looped (measure).
SHORT_LOUDNESS_SECONDS = 0.4


def measure(path: Path) -> dict:
    """Loudness and levels of an audio file: integrated loudness (LUFS),
    peak and RMS (dBFS), the samples at full scale and the duration. The
    levels are read on a 16-bit copy, where a decoded MP3's overshoots
    saturate at full scale, so a clipped take shows as many samples at the
    peak (its own decode gives them distinct values just over it). A clip
    under SHORT_LOUDNESS_SECONDS is measured looped, so a short "Yes." gets
    its real loudness rather than -70."""
    try:
        log_ = _ffmpeg(["-i", str(path), "-af", "ebur128=peak=sample,aformat=sample_fmts=s16,astats=metadata=0",
                        "-f", "null", "-"])
    except RuntimeError:
        return {"lufs": -70.0, "peak": float("-inf"), "rms": float("-inf"), "peak_count": 0.0, "samples": 0.0,
                "duration": 0.0}
    out = {k: _num(rx, log_, 0.0 if k in ("peak_count", "samples") else float("-inf"))
           for k, rx in _STAT_RE.items()}
    if out["lufs"] == float("-inf"):
        out["lufs"] = -70.0
    out["duration"] = _duration(path)
    if 0.0 < out["duration"] < SHORT_LOUDNESS_SECONDS:
        loops = int(math.ceil(1.2 / out["duration"]))
        try:
            looped = _ffmpeg(["-stream_loop", str(loops), "-i", str(path), "-af", "ebur128", "-f", "null", "-"])
            lufs = _num(_STAT_RE["lufs"], looped, -70.0)
            out["lufs"] = -70.0 if lufs == float("-inf") else lufs
        except RuntimeError:
            pass
    return out


def _duration(path: Path) -> float:
    proc = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                           "default=noprint_wrappers=1:nokey=1", str(path)], capture_output=True, text=True)
    try:
        return max(0.0, float((proc.stdout or "0").strip() or 0.0))
    except ValueError:
        return 0.0


def _clipped(stats: dict) -> bool:
    samples = max(1.0, float(stats.get("samples") or 0.0))
    peak = stats.get("peak")
    return float(float("-inf") if peak is None else peak) >= -0.1 and \
        float(stats.get("peak_count") or 0.0) >= max(20.0, samples * 0.0005)


def _silent(stats: dict) -> bool:
    return float(stats.get("duration") or 0.0) < 0.2 or float(stats.get("rms") or float("-inf")) < -60.0


_TRIM = ("silenceremove=start_periods=1:start_duration=0:start_threshold=-50dB:detection=peak,areverse,"
         "silenceremove=start_periods=1:start_duration=0:start_threshold=-50dB:detection=peak,areverse")


# The limiter after the loudness gain: -1 dBFS.
LIMIT = round(10 ** (-1.0 / 20.0), 4)


def process_voice(raw: bytes, out: Path, *, whisper: bool, target: float, deess: str = "") -> dict:
    """A provider's voice audio as a clip: 48 kHz pcm_f32le mono WAV,
    silence trimmed at both ends, a 70 Hz high-pass and a de-esser for a
    whisper, then the whole gain to `target` LUFS and a limiter at -1 dBFS
    where the peaks would go past it (a whisper or a breath with high peaks
    still reaches the character's loudness). Raises RuntimeError when the
    audio can't be decoded (make_clip treats that as a failed check)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "in.audio"
        src.write_bytes(raw)
        raw_stats = measure(src)
        # `deess`: a soft style's own de-esser (DEESS) in place of the plain one.
        chain = [_TRIM] + (["highpass=f=70", deess or "deesser"] if whisper else [])
        mid = Path(td) / "mid.wav"
        _ffmpeg(["-i", str(src), "-af", ",".join(chain), "-ac", "1", "-ar", str(SAMPLE_RATE),
                 "-c:a", "pcm_f32le", str(mid)])
        stats = measure(mid) if mid.exists() and mid.stat().st_size > 100 else \
            {"lufs": -70.0, "peak": float("-inf"), "rms": float("-inf"), "duration": 0.0}
        silent = _silent(stats)
        gain = 0.0
        if not silent:
            gain = max(-20.0, min(20.0, target - float(stats["lufs"])))
        if mid.exists() and mid.stat().st_size > 100:
            chain = [f"volume={gain:.2f}dB"]
            if float(stats.get("peak") or float("-inf")) + gain > -1.0:
                chain.append(f"alimiter=limit={LIMIT}:level=0:latency=1")
            _ffmpeg(["-i", str(mid), "-af", ",".join(chain), "-ac", "1", "-ar", str(SAMPLE_RATE),
                     "-c:a", "pcm_f32le", str(out)])
        else:
            _ffmpeg(["-f", "lavfi", "-i", f"anullsrc=r={SAMPLE_RATE}:cl=mono", "-t", "0.05", "-c:a", "pcm_f32le",
                     str(out)])
    return {"duration": round(float(stats.get("duration") or 0.0), 3), "lufs": round(float(stats["lufs"]), 2),
            "gain_db": round(gain, 2), "target_lufs": target, "silent": silent, "clipped": _clipped(raw_stats)}


def process_sound(src: Path, out: Path) -> dict:
    """A sound effect as a clip: 48 kHz pcm_f32le stereo WAV."""
    out.parent.mkdir(parents=True, exist_ok=True)
    _ffmpeg(["-i", str(src), "-ac", "2", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_f32le", str(out)])
    stats = measure(out)
    return {"duration": round(float(stats.get("duration") or 0.0), 3), "lufs": round(float(stats["lufs"]), 2),
            "silent": _silent(stats), "clipped": _clipped(stats)}


def band(style: str) -> tuple[float, float]:
    return SLOW_BAND if (style or "").lower() in WHISPER_STYLES else DEFAULT_BAND


def qa(clip: Clip, stats: dict, style: str) -> Optional[str]:
    """Why a clip fails its check (None when it passes): silent, clipped,
    or a duration per character outside the style's band."""
    if stats.get("silent"):
        return "The clip came back silent."
    if stats.get("clipped"):
        return "The clip is clipped (distorted)."
    if clip.kind != "voice":
        return None
    chars = len(story_script.strip_tags(clip.item.text))
    dur = float(stats.get("duration") or 0.0)
    if chars <= 0:
        return None
    if chars < SHORT_CHARS:
        lo, hi = SHORT_BAND
        if not (lo <= dur <= hi):
            return f"The clip is {dur:.1f} s long, outside {lo:g}-{hi:g} s for so short a line."
        return None
    lo, hi = band(style)
    per = dur / chars
    if not (lo <= per <= hi):
        return (f"The clip is {dur:.1f} s for {chars} characters ({per:.3f} s each), outside the "
                f"{lo:g}-{hi:g} s the style allows.")
    return None


def _placeholder(out: Path) -> dict:
    """A short silence where a clip's audio couldn't be read (flagged)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    _ffmpeg(["-f", "lavfi", "-i", f"anullsrc=r={SAMPLE_RATE}:cl=mono", "-t", "0.05", "-c:a", "pcm_f32le", str(out)])
    return {"duration": 0.05, "lufs": -70.0, "silent": True, "clipped": False, "unreadable": True}


def story_dir(story_id: int) -> Path:
    d = get_settings().data_path / "sound" / "stories" / str(int(story_id))
    d.mkdir(parents=True, exist_ok=True)
    return d


def assets_dir() -> Path:
    d = get_settings().data_path / "sound" / "assets"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------- making clips ----------


def _new_seed() -> int:
    return random.SystemRandom().randrange(1, 2 ** 31)


def _retry_seed(clip: Clip, seed: Optional[int]) -> int:
    base = seed if seed is not None else int(clip.fingerprint[:8] or "0", 16)
    return (base + 7919) % (2 ** 31) or 1


def generate_sound(db: Session, prompt: str, seconds: float, *, loop: bool = False, variation: "int | str" = 0,
                   context: str = "", story_id: Optional[int] = None,
                   check_budget: Optional[Callable[[float], None]] = None) -> tuple[models.SoundAsset, bool]:
    """A generated sound, from the shared cache when the same prompt,
    length, loop and model was made before (free), else through the
    guarded sound provider (paid; the prompt is checked there, with the
    story's `context` and pass for a story sound). Returns (asset, cached).

    The paid sound is committed at once, on its own file: two runs that
    make the same sound together both pay (neither saw the other's yet),
    but the second finds the first's row (the key is unique), uses it and
    drops its own file instead of failing after paying. `db` is committed
    here: call it with nothing else pending."""
    from ..providers.registry import get_sound, unwrap

    s = get_settings()
    model = sound_model()
    key = sfx_key(prompt, seconds, loop, model, variation)
    hit = _cached_assets(db, [key]).get(key)
    if hit is not None:
        return hit, True
    cost = float(s.cost_sound_per_generation) if loop else float(seconds) * float(s.cost_sound_per_second)
    if check_budget is not None:
        check_budget(cost)
    provider = get_sound()
    audio = provider.generate(prompt=prompt, duration_seconds=float(seconds), loop=bool(loop), context=context)
    # Its own file: never written over one another row points to.
    path = assets_dir() / f"{key[:32]}-{uuid.uuid4().hex[:8]}.mp3"
    path.write_bytes(audio)
    inner = unwrap(provider)
    fields = {"kind": "ambience" if loop else "sfx", "name": " ".join(prompt.split())[:200], "prompt": prompt,
              "seconds": float(seconds), "loop": bool(loop), "provider": str(getattr(inner, "name", "") or ""),
              "model": model, "path": str(path), "source": "generated", "story_id": story_id,
              "cost_usd": round(cost, 6)}
    return _save_asset(db, key, path, fields)


def _save_asset(db: Session, key: str, path: Path, fields: dict) -> tuple[models.SoundAsset, bool]:
    """A paid sound (its file at `path`) saved in the shared cache under
    `key` and committed; another run's row for the same key, made
    meanwhile, wins (this file is dropped). Returns (asset, False)."""
    from sqlalchemy.exc import IntegrityError

    row = db.query(models.SoundAsset).filter(models.SoundAsset.key_hash == key).first()
    old = None
    if row is not None and row.path and Path(row.path).exists():
        # Another run made it while this one was paying: its row and file stay.
        path.unlink(missing_ok=True)
        log.info("sound %s was made by another run at the same time; using its file", key[:12])
        return row, False
    if row is not None:
        # A cache row whose file is gone: made again over it.
        old = row.path
        for k, v in fields.items():
            setattr(row, k, v)
        db.commit()
    else:
        try:
            row = models.SoundAsset(key_hash=key, **fields)
            db.add(row)
            db.commit()
        except IntegrityError:
            db.rollback()
            path.unlink(missing_ok=True)
            row = db.query(models.SoundAsset).filter(models.SoundAsset.key_hash == key).first()
            if row is None:
                raise
            log.info("sound %s was made by another run at the same time; using its file", key[:12])
            return row, False
    if old and old != str(path):
        Path(old).unlink(missing_ok=True)
    return row, False


def _http_error(e: BaseException) -> tuple[Optional[int], str]:
    """(HTTP status, response body) of a provider's HTTP error, (None, "")
    for anything else (a network error, a timeout, a refusal)."""
    import httpx

    from ..providers.base import ProviderHTTPError

    if isinstance(e, httpx.HTTPStatusError) and e.response is not None:
        try:
            body = e.response.text
        except Exception:  # noqa: BLE001 — a streamed body not read
            body = ""
        return int(e.response.status_code), body
    if isinstance(e, ProviderHTTPError):
        return int(e.status_code), e.body
    return None, ""


def _body_message(body: str) -> str:
    """The message of a provider's error body ({"detail": {"message"}},
    {"detail": "..."}, {"error": {"message"}}, {"message"}), else its text."""
    try:
        data = json.loads(body or "")
    except ValueError:
        data = None
    msg = ""
    if isinstance(data, dict):
        for key in ("detail", "error", "message"):
            v = data.get(key)
            if isinstance(v, dict):
                v = v.get("message") or v.get("msg") or v.get("status") or ""
            elif isinstance(v, list):
                v = "; ".join(str(x.get("msg") or x.get("message") or "") if isinstance(x, dict) else str(x)
                              for x in v)
            if isinstance(v, str) and v.strip():
                msg = v
                break
    elif body and not body.lstrip().startswith(("{", "[", "<")):
        msg = body
    return " ".join(str(msg).split())[:300]


def rejection(e: BaseException, clip: "Clip") -> Optional[str]:
    """What a clip is flagged with when its provider refused it (an HTTP 4xx
    other than STOPPING_STATUSES: "ElevenLabs rejected this line (HTTP 400):
    <its message>"), None for an error that stops the run (401, 402, 429,
    a 5xx, a network error, anything else)."""
    status, body = _http_error(e)
    if status is None or not 400 <= status < 500 or status in STOPPING_STATUSES:
        return None
    name = str(getattr(e, "provider", "") or "") or PROVIDER_NAMES.get(clip.provider, "") or \
        ("ElevenLabs" if clip.kind in ("sfx", "bed") and not clip.music and not get_settings().music_is_mocked()
         else "The provider")
    what = "line" if clip.kind == "voice" else ("music" if clip.music else "sound")
    msg = _body_message(body)
    return f"{name} rejected this {what} (HTTP {status})" + (f": {msg}" if msg else ".")


@dataclass
class Made:
    row: models.SoundClip
    paid: int = 0  # paid provider calls
    # A Cancel or the budget that stopped the retry of a paid take: the
    # take is kept (flagged); the caller raises this once the row is saved.
    stop: Optional[BaseException] = None


def _sound_qa(clip: Clip, asset: models.SoundAsset, out: Path, style: str) -> tuple[dict, Optional[str]]:
    try:
        stats = process_sound(Path(asset.path), out)
    except RuntimeError as e:
        log.warning("clip %s: unreadable sound (%s)", clip.key, str(e)[:200])
        return _placeholder(out), UNREADABLE
    return stats, qa(clip, stats, style)


def _join_music(files: list[Path], out: Path) -> dict:
    """The parts of a piece of music crossfaded (equal power) into one
    48 kHz pcm_f32le stereo WAV; one part is only converted."""
    from .renderer import AUDIO_XFADE_CURVES, MUSIC_JOIN_CROSSFADE

    if len(files) == 1:
        return process_sound(files[0], out)
    out.parent.mkdir(parents=True, exist_ok=True)
    lengths = [_duration(f) for f in files]
    cf = max(0.05, min(MUSIC_JOIN_CROSSFADE, min(lengths) / 3.0))
    graph, prev = [], "0:a"
    for i in range(1, len(files)):
        graph.append(f"[{prev}][{i}:a]acrossfade=d={cf:.3f}:{AUDIO_XFADE_CURVES}[j{i}]")
        prev = f"j{i}"
    args: list[str] = []
    for f in files:
        args += ["-i", str(f)]
    _ffmpeg([*args, "-filter_complex", ";".join(graph), "-map", f"[{prev}]", "-ac", "2", "-ar", str(SAMPLE_RATE),
             "-c:a", "pcm_f32le", str(out)])
    stats = measure(out)
    return {"duration": round(float(stats.get("duration") or 0.0), 3), "lufs": round(float(stats["lufs"]), 2),
            "silent": _silent(stats), "clipped": _clipped(stats)}


def _make_music(db: Session, story: models.SoundStory, clip: Clip, check: str, out: Path, *,
                budget: Callable[[float], None], fresh: bool = False) -> dict:
    """The story's music or a music bed: every part (Clip.parts) from the
    shared cache when it was made before, else through the guarded music
    provider with the story's check (paid; the budget is asked before each
    part, and each part is committed at once, so a stop part-way keeps the
    parts already paid and Resume pays only for the rest), then crossfaded
    into one 48 kHz stereo WAV. A provider's refusal (a 4xx) flags the clip,
    as a sound's does. Returns {stats, reason, cost, paid, params}; `cost`
    is every part this story paid for (a part another story made is free)."""
    from ..providers.registry import get_music, unwrap

    unit = float(get_settings().cost_music_per_generation)
    n = len(clip.parts)
    keys = music_part_keys(clip, regen_variation(story.id) if fresh else 0)
    params: dict = {"parts": n, "part_seconds": list(clip.parts)}
    assets: list[models.SoundAsset] = []
    paid = 0
    try:
        for i, (key, secs) in enumerate(zip(keys, clip.parts, strict=True)):
            hit = _cached_assets(db, [key]).get(key)
            if hit is None:
                budget(unit)
                music = get_music()
                text = music_part_text(clip.text, i, n)
                # The guard checks the prompt (without the app's part note)
                # against the story's pass, with the story's context.
                audio = music.generate(prompt=text, duration_seconds=float(secs), context=check)
                ext = str(getattr(music, "output_extension", lambda: "mp3")() or "mp3").lstrip(".")
                path = assets_dir() / f"{key[:32]}-{uuid.uuid4().hex[:8]}.{ext}"
                path.write_bytes(audio)
                inner = unwrap(music)
                hit, _ = _save_asset(db, key, path, {
                    "kind": "music", "name": " ".join(text.split())[:200], "prompt": text, "seconds": float(secs),
                    "loop": False, "provider": str(getattr(inner, "name", "") or type(inner).__name__)[:40],
                    "model": music_model()[:200], "path": str(path), "source": "generated", "story_id": story.id,
                    "cost_usd": round(unit, 6)})
                paid += 1
            assets.append(hit)
    except (Stopped, BudgetReached):
        raise
    except Exception as e:  # noqa: BLE001
        refused = rejection(e, clip)
        if refused is None:
            raise
        log.warning("sound story %s: music %s refused by the provider (%s)", story.id, clip.key, refused)
        claimed = {int(x) for r in _rows(db, story.id) for x in ((r.params_json or {}).get("paid_asset_ids") or [])}
        mine = [a for a in assets if a.story_id == story.id and a.id not in claimed]
        return {"stats": _placeholder(out), "reason": refused, "cost": sum(float(a.cost_usd or 0.0) for a in mine),
                "paid": paid, "params": {**params, "rejected": True, "paid_asset_ids": [a.id for a in mine]}}
    # The parts this story paid for (now, or before a stop part-way) count
    # on exactly one of its takes: not on another that uses them too (a
    # music bed and the story's music with the same prompt).
    claimed = {int(x) for r in _rows(db, story.id) for x in ((r.params_json or {}).get("paid_asset_ids") or [])}
    mine = [a for a in assets if a.story_id == story.id and a.id not in claimed]
    cost = sum(float(a.cost_usd or 0.0) for a in mine)
    params.update({"asset_ids": [a.id for a in assets], "paid_asset_ids": [a.id for a in mine],
                   "cached": paid == 0})
    try:
        stats = _join_music([Path(a.path) for a in assets], out)
    except RuntimeError as e:
        log.warning("sound story %s: music %s unreadable (%s)", story.id, clip.key, str(e)[:200])
        return {"stats": _placeholder(out), "reason": UNREADABLE, "cost": cost, "paid": paid, "params": params}
    # Loud masters are fine here (the mix sits the music far below the
    # voices): only silence is a failure.
    reason = "The music came back silent." if stats.get("silent") else None
    return {"stats": stats, "reason": reason, "cost": cost, "paid": paid, "params": params}


def make_clip(db: Session, story: models.SoundStory, clip: Clip, check: str, *,
              alive: Callable[[], bool], fresh: bool = False) -> Made:
    """Make one clip (a new take, selected), with the QA gate: one retry
    (a voice with a new seed; a sound made anew), then flagged. Audio the
    provider returned that can't be decoded fails the check like silence
    does (UNREADABLE; a short silence stands in if the retry fails too).
    Before each paid call: `alive()` (else Stopped) and the budget (else
    BudgetReached); when one of them stops the retry of a paid take, that
    take is kept, flagged with its reason, and the exception is handed back
    in Made.stop. The row is added and flushed, not committed (a paid
    sound's asset is committed by generate_sound). `fresh`: a regenerate (a
    new seed; a sound made anew under its own key, regen_variation)."""
    from ..providers.openrouter_tts import SpokenMismatch
    from ..providers.registry import get_tts_for
    from . import spend

    style = sound_studio.style_of(story)
    existing = [r for r in _rows(db, story.id) if r.cue_key == clip.key]
    take = max([r.take_no or 0 for r in existing] or [0]) + 1
    d = story_dir(story.id) / "clips"
    paid = 0

    def budget(cost: float) -> None:
        if not alive():
            raise Stopped()
        msg = spend.over_budget_with(db, cost)
        if msg:
            raise BudgetReached(msg)

    params: dict = {"items": clip.item_keys, "lines": clip.lines, "part": clip.part}
    reason: Optional[str] = None
    attempts = 0
    stats: dict = {}
    cost = 0.0
    stop: Optional[BaseException] = None
    out = d / f"{clip.key}-t{take}-{uuid.uuid4().hex[:8]}.wav"
    if clip.kind == "voice":
        seed = _new_seed() if fresh else clip.seed
        for attempt in (1, 2):
            try:
                budget(clip.cost)
            except (Stopped, BudgetReached) as e:
                if attempt == 1:
                    raise
                stop = e  # the paid first take is kept, flagged
                break
            tts = get_tts_for(clip.provider, clip.model, clip.voice_id)
            settings: dict = {}
            if clip.provider == "elevenlabs":
                settings["output_format"] = OUTPUT_FORMAT
            if seed is not None:
                settings["seed"] = int(seed)
            if clip.voice_settings:
                settings["voice_settings"] = dict(clip.voice_settings)
            if clip.speed is not None:
                settings["speed"] = float(clip.speed)
            if clip.item.instructions:
                settings["instructions"] = clip.item.instructions
            try:
                raw = tts.synthesize(text=clip.item.voice_text, voice_id=clip.voice_id, settings=settings,
                                     context=check, speaker=clip.item.speaker)
            except SpokenMismatch:
                # Paid, but not the line: never kept (a short silence
                # stands in, flagged, unless an earlier take is there).
                paid += 1
                attempts += 1
                cost += clip.cost
                log.warning("sound story %s: clip %s was read as something else", story.id, clip.key)
                if attempt == 1:
                    stats = _placeholder(out)
                    reason = MISREAD
                    params.update({"seed": seed, "whisper": clip.whisper, "target_lufs": clip.target})
                    seed = _retry_seed(clip, seed)
                    continue
                reason = reason if reason == MISREAD else f"{reason} The retry was read as something else."
                break
            except Exception as e:  # noqa: BLE001
                refused = rejection(e, clip)
                if attempt == 1 and refused is None:
                    raise
                if attempt == 1:
                    # The provider refused this line (a 4xx): nothing paid,
                    # the clip is flagged and the run goes on.
                    log.warning("sound story %s: clip %s refused by the provider (%s)", story.id, clip.key,
                                refused)
                    attempts += 1
                    stats = _placeholder(out)
                    reason = refused
                    params.update({"seed": seed, "whisper": clip.whisper, "target_lufs": clip.target,
                                   "rejected": True})
                    break
                # The retry failed (a provider error or timeout): the paid
                # first take is kept, flagged with its own reason.
                log.warning("sound story %s: clip %s retry failed (%s); first take kept", story.id, clip.key,
                            str(e)[:200])
                reason = f"{reason} The retry failed: {refused or ' '.join(str(e).split())[:200]}"
                break
            paid += 1
            attempts += 1
            cost += clip.cost
            try:
                stats = process_voice(raw, out, whisper=clip.whisper, target=clip.target, deess=clip.deess)
                reason = qa(clip, stats, style)
            except RuntimeError as e:
                log.warning("sound story %s: clip %s audio unreadable (%s)", story.id, clip.key, str(e)[:200])
                stats = _placeholder(out)
                reason = UNREADABLE
            params.update({"seed": seed, "whisper": clip.whisper, "target_lufs": clip.target})
            if not reason:
                break
            log.info("sound story %s: clip %s failed QA (%s); %s", story.id, clip.key, reason,
                     "retrying with a new seed" if attempt == 1 else "flagged")
            seed = _retry_seed(clip, seed)
    elif clip.music:
        made = _make_music(db, story, clip, check, out, budget=budget, fresh=fresh)
        stats, reason, cost, paid, attempts = made["stats"], made["reason"], made["cost"], made["paid"], 1
        params.update(made["params"])
    elif clip.item.asset_id:
        attempts = 1
        asset = db.get(models.SoundAsset, int(clip.item.asset_id))
        if asset is None or not asset.path or not Path(asset.path).exists():
            raise ValueError(f"Library sound #{clip.item.asset_id} isn't there any more.")
        params.update({"asset_id": asset.id, "cached": True})
        stats, reason = _sound_qa(clip, asset, out, style)
    else:
        # A sound effect, or an ambience bed (a seamless loop). Sent with the
        # story's check, except an exact vetted preset bed: no context (the
        # guard passes only that exact text without one).
        bed = clip.kind == "bed"
        secs = clip.length if bed else float(clip.item.seconds or story_script.DEFAULT_SFX_SECONDS)
        context = "" if bed and clip.preset else check
        for attempt in (1, 2):
            variation = regen_variation(story.id) if fresh else 0
            try:
                asset, cached = generate_sound(db, clip.text, secs, loop=bed, variation=variation,
                                               context=context, story_id=story.id, check_budget=budget)
            except (Stopped, BudgetReached) as e:
                if attempt == 1:
                    raise
                stop = e  # the first take is kept, flagged
                break
            except Exception as e:  # noqa: BLE001
                refused = rejection(e, clip)
                if attempt == 1 and refused is None:
                    raise
                if attempt == 1:
                    # Refused (a 4xx): nothing paid, flagged, the run goes on.
                    log.warning("sound story %s: sound %s refused by the provider (%s)", story.id, clip.key,
                                refused)
                    attempts += 1
                    stats = _placeholder(out)
                    reason = refused
                    params.update({"rejected": True})
                    break
                # The retry failed: the first take is kept, flagged.
                log.warning("sound story %s: sound %s retry failed (%s); first take kept", story.id, clip.key,
                            str(e)[:200])
                reason = f"{reason} The retry failed: {refused or ' '.join(str(e).split())[:200]}"
                break
            attempts += 1
            if not cached:
                paid += 1
                cost += float(asset.cost_usd or 0.0)
            params.update({"asset_id": asset.id, "cached": cached})
            stats, reason = _sound_qa(clip, asset, out, style)
            if not reason:
                break
            # A sound that fails its check leaves the shared cache (no other
            # story or Resume gets it for free); the retry makes it anew.
            log.info("sound story %s: sound %s failed QA (%s); %s", story.id, clip.key, reason,
                     "retrying" if attempt == 1 else "flagged")
            asset.key_hash = None
            asset.tags = "qa-failed"
            # Committed now: a rollback later (a failed retry, a stop) must
            # not put the failed sound back in the shared cache.
            db.commit()
    db.query(models.SoundClip).filter(models.SoundClip.story_id == story.id,
                                      models.SoundClip.cue_key == clip.key).update(
        {"selected": False}, synchronize_session=False)
    params["qa"] = stats
    row = models.SoundClip(
        story_id=story.id, cue_key=clip.key, chapter=clip.chapter, seq=clip.seq, kind=clip.kind, take_no=take,
        selected=True, fingerprint=clip.fingerprint, text_or_prompt=clip.text, params_json=_jsonable(params),
        path=str(out), duration_seconds=float(stats.get("duration") or 0.0), provider=clip.provider or
        ("cache" if params.get("cached") else ""), model=clip.model, cost_usd=round(cost, 6), attempts=attempts,
        status="flagged" if reason else "done", error=reason or "")
    db.add(row)
    db.flush()
    return Made(row, paid, stop)


def _jsonable(x):  # noqa: ANN001, ANN202
    return json.loads(json.dumps(x, default=str).replace("-Infinity", "null").replace("Infinity", "null"))


def _select(db: Session, story: models.SoundStory, cue_key: str, rows: list[models.SoundClip],
            row: models.SoundClip) -> None:
    db.query(models.SoundClip).filter(models.SoundClip.story_id == story.id,
                                      models.SoundClip.cue_key == cue_key).update(
        {"selected": False}, synchronize_session=False)
    for r in rows:
        if r.cue_key == cue_key and r is not row:
            r.selected = False
    row.selected = True
    db.flush()


def reuse(db: Session, story: models.SoundStory, clip: Clip, rows: list[models.SoundClip]) -> Optional[models.SoundClip]:
    """A free clip for `clip`, from any finished take with the same
    fingerprint, selected or not: its own selected take (nothing to do),
    else its own earlier take (selected again: undoing an edit, or going
    back to a voice tried before, costs nothing), else another cue's
    (copied as a take of this one). None when it has to be made."""
    match = [r for r in rows if _has_audio(r) and r.fingerprint == clip.fingerprint]
    own = [r for r in match if r.cue_key == clip.key]
    sel = next((r for r in own if r.selected), None)
    if sel is not None:
        return sel
    if own:
        best = sorted(own, key=lambda r: (r.status != "done", -(r.take_no or 0)))[0]
        _select(db, story, clip.key, rows, best)
        return best
    if not match:
        return None
    other = sorted(match, key=lambda r: (not r.selected, r.status != "done"))[0]
    take = max([r.take_no or 0 for r in rows if r.cue_key == clip.key] or [0]) + 1
    row = models.SoundClip(
        story_id=story.id, cue_key=clip.key, chapter=clip.chapter, seq=clip.seq, kind=clip.kind, take_no=take,
        selected=False, fingerprint=clip.fingerprint, text_or_prompt=clip.text,
        params_json={**(other.params_json or {}), "items": clip.item_keys, "lines": clip.lines,
                     "reused_from": other.id, "paid_asset_ids": []},
        path=other.path, duration_seconds=other.duration_seconds, provider=other.provider, model=other.model,
        cost_usd=0.0, attempts=0, status=other.status, error=other.error or "")
    db.add(row)
    db.flush()
    rows.append(row)
    _select(db, story, clip.key, rows, row)
    return row


def _sfx_cached(db: Session, story: models.SoundStory, clip: Clip) -> bool:
    """A sound, bed or music that costs nothing to make (a Library sound,
    or everything already in the shared cache)."""
    if clip.music:
        keys = music_part_keys(clip)
        return len(_cached_assets(db, keys)) == len(set(keys))
    return clip.kind in ("sfx", "bed") and bool(clip.item.asset_id or _cached_assets(db, [clip.asset_key]))


def run_clips(db: Session, story: models.SoundStory, clips: list[Clip], check: str, *,
              alive: Callable[[], bool], save: Callable[[dict], None]) -> dict:
    """Make every missing clip of `clips`, in order: reused for free when a
    clip with the same fingerprint exists (or the sound is in the cache),
    else made (make_clip). Each clip is committed on its own as soon as it
    is there, then `save(counts)` records the progress (which needs the
    run's claim: a take paid for is kept even when a Cancel and a Resume
    replaced the claim meanwhile). Raises Stopped, BudgetReached, or what a
    provider raised."""
    rows = _rows(db, story.id)
    counts = {"total": len(clips), "done": 0, "made": 0, "reused": 0, "flagged": 0, "paid": 0}
    for clip in clips:
        made: Optional[Made] = None
        row = reuse(db, story, clip, rows)
        if row is not None:
            counts["reused"] += 1
        else:
            cached = _sfx_cached(db, story, clip)
            made = make_clip(db, story, clip, check, alive=alive)
            row = made.row
            rows.append(row)
            counts["paid"] += made.paid
            counts["made" if not cached else "reused"] += 1
        db.commit()
        counts["done"] += 1
        counts["flagged"] += 1 if row.status == "flagged" else 0
        save(dict(counts))
        if made is not None and made.stop is not None:
            raise made.stop
    return counts


# ---------- the clips job ----------


def _progress(story: models.SoundStory, **fields) -> dict:  # noqa: ANN003
    progress = dict(story.progress_json or {})
    progress[CLIPS_KEY] = {**(progress.get(CLIPS_KEY) or {}), **fields}
    return progress


def generate_story(db: Session, story_id: int, gen: str) -> None:
    """The clips job's body (claim consumed by the caller; `gen` is the
    claim it holds): every missing clip, committed one by one, a progress
    event after each. Ends 'ready', 'cancelled' (Cancel, checked before
    each paid call) or 'failed' (Resume continues)."""
    from .safety import UnsafeScriptError

    story = db.get(models.SoundStory, story_id)
    if story is None:
        return
    sound_studio.story_event(db, story, "started", detail="Voices")
    db.commit()

    def alive() -> bool:
        return sound_studio._alive(story_id, gen)

    def save(counts: dict) -> None:
        db.refresh(story)
        done = sound_studio._held(db.query(models.SoundStory), story_id, gen).update(
            {"progress_json": _progress(story, **counts), "heartbeat_at": datetime.utcnow()},
            synchronize_session=False)
        if done != 1:
            db.rollback()
            raise sound_studio._Superseded()
        db.commit()
        db.refresh(story)
        sound_studio.story_event(db, story, "progress",
                                 detail=f"Voices: {counts['done']} of {counts['total']} clips")
        db.commit()

    def finish(status: str, error: str = "", *, held: bool = False) -> None:
        scope = sound_studio._held if held else sound_studio._mine
        db.refresh(story)
        progress = _progress(story, finished=status == "ready", error=error)
        done = scope(db.query(models.SoundStory), story_id, gen).update(
            {"status": status, "error": error, "claim_token": "", "progress_json": progress,
             "actual_cost": _actual(db, story_id)}, synchronize_session=False)
        db.commit()
        if done == 1:
            db.refresh(story)
            sound_studio.story_event(db, story, "completed" if status == "ready" else status, detail="Voices",
                                     error=error)
            db.commit()
            return
        if held or status != "failed":
            return
        # Cancelled while a clip was being made, and that clip failed or was
        # refused: the story stays cancelled but says why (else the failure
        # leaves no trace). Resume re-makes only the missing clips.
        reason = " ".join(str(error or "").split()).rstrip(".") or "it failed"
        why = f"Cancelled; the clip in progress wasn't kept: {reason}."
        done = (sound_studio._held(db.query(models.SoundStory), story_id, gen)
                .filter(models.SoundStory.status == "cancelled")
                .update({"error": why}, synchronize_session=False))
        db.commit()
        if done == 1:
            log.warning("sound story %s: clips cancelled, and the clip in flight failed: %s", story_id, error[:300])
            db.refresh(story)
            sound_studio.story_event(db, story, "cancelled", detail=why, error=why)
            db.commit()

    try:
        _, clips, check = prepare(story)
        db.refresh(story)
        sound_studio._held(db.query(models.SoundStory), story_id, gen).update(
            {"progress_json": _progress(story, total=len(clips), finished=False, error=""),
             "heartbeat_at": datetime.utcnow()}, synchronize_session=False)
        db.commit()
        run_clips(db, story, clips, check, alive=alive, save=save)
        # Ready even when Cancel came while the last clip was made.
        finish("ready", held=True)
    except (Stopped, sound_studio._Superseded):
        db.rollback()
        log.info("sound story %s: clips stopped (cancelled or claimed again)", story_id)
        # Cancelled: what it paid up to here (a music part made before the
        # stop included) shows in its cost; a newer claim owns the story.
        sound_studio._held(db.query(models.SoundStory), story_id, gen).update(
            {"actual_cost": _actual(db, story_id)}, synchronize_session=False)
        db.commit()
    except BudgetReached:
        db.rollback()
        finish("failed", BUDGET_REACHED)
    except (UnsafeScriptError, NothingToVoice, VoiceNotAllowed) as e:
        db.rollback()
        finish("failed", str(e))
    except Exception as e:  # noqa: BLE001
        db.rollback()
        log.exception("sound story %s: clips failed", story_id)
        finish("failed", f"Generating stopped: {str(e)[:300]}. Resume continues where it left off.")


def _actual(db: Session, story_id: int) -> float:
    """What the story has paid: its takes' costs, and the music parts it
    paid for that no take counts yet (a Cancel or the budget stopped the
    music part-way: the parts made are cached and paid, but there is no
    take until Resume, or ever when the prompt is edited instead). Once a
    take counts a part (its paid_asset_ids), it is counted there only."""
    from sqlalchemy import func

    total = float(db.query(func.coalesce(func.sum(models.SoundClip.cost_usd), 0.0)).filter(
        models.SoundClip.story_id == story_id).scalar() or 0.0)
    parts = (db.query(models.SoundAsset.id, models.SoundAsset.cost_usd)
             .filter(models.SoundAsset.story_id == story_id, models.SoundAsset.kind == "music",
                     models.SoundAsset.cost_usd > 0).all())
    if parts:
        claimed = {int(x) for (pj,) in db.query(models.SoundClip.params_json)
                   .filter(models.SoundClip.story_id == story_id).all()
                   for x in ((pj or {}).get("paid_asset_ids") or [])}
        total += sum(float(c or 0.0) for i, c in parts if i not in claimed)
    return round(total, 4)


def can_resume(story: models.SoundStory) -> bool:
    """A clips run that stopped part-way (cancelled, failed or swept):
    Resume makes only the clips still missing."""
    progress = story.progress_json or {}
    return story.status in ("cancelled", "failed") and progress.get(TASK_KEY) == CLIPS_KEY


def in_flight(story: models.SoundStory, *, now: Optional[datetime] = None) -> bool:
    """A cancelled run or request still making its clip: the story's claim
    is still a job's or a request's generation (RUNNING) and that job's
    queue entry is alive, or, with no queue entry (a regenerate or preview
    lock, made in a request), its heartbeat is fresh. Generate, Resume,
    Preview, Regenerate and Delete wait for it (else that clip is paid for
    twice, or lands on a deleted story)."""
    from ..workers.queue import queue_entry_state
    from .sweepers import SOUND_HEARTBEAT

    if not (story.claim_token or "").startswith(sound_studio.RUNNING):
        return False
    job = (story.queue_job_id or "").strip()
    if job:
        return queue_entry_state(job) == "alive"
    beat = story.heartbeat_at or story.updated_at
    return beat is not None and beat > (now or datetime.utcnow()) - SOUND_HEARTBEAT


def progress_out(story: models.SoundStory) -> dict:
    c = (story.progress_json or {}).get(CLIPS_KEY) or {}
    return {"total": int(c.get("total") or 0), "done": int(c.get("done") or 0),
            "flagged": int(c.get("flagged") or 0), "made": int(c.get("made") or 0),
            "reused": int(c.get("reused") or 0), "finished": bool(c.get("finished")),
            "can_resume": can_resume(story), "preview": _preview_out(story)}


# ---------- regenerate, takes and preview (synchronous, under the story's lock) ----------


class _Lock:
    """The story's claim held by a request (status 'generating', task
    regenerate or preview): no job, edit or second request meanwhile. The
    task and status it had come back when it is released."""

    def __init__(self, db: Session, story: models.SoundStory, task: str, *, extra: Optional[dict] = None) -> None:
        self.db = db
        self.story = story
        progress = dict(story.progress_json or {})
        self.before = (progress.get(TASK_KEY), progress.get("previous"))
        # What the story says went wrong (a claim clears it): put back with
        # the status when the lock is released or cancelled.
        self.error = story.error or ""
        # The task it had is kept with the claim too, for sweep_sound (and
        # Cancel) to put back if this request dies (a resumable clips run
        # stays resumable).
        # `extra`: more progress written by the claim's own UPDATE (a
        # regenerate's clean_checked).
        token, self.previous = sound_studio.claim(
            db, story, task, status="generating",
            progress_extra={**(extra or {}),
                            sound_studio.HELD_FROM_KEY: {TASK_KEY: self.before[0], "previous": self.before[1],
                                                         "error": self.error}})
        if not sound_studio.consume_claim(db, story.id, token, status="generating"):
            db.rollback()
            raise LookupError("this story is busy; wait or cancel first")
        db.commit()
        self.gen = sound_studio.running_token(token)

    def alive(self) -> bool:
        return sound_studio._alive(self.story.id, self.gen)

    def beat(self) -> None:
        """The lock is still held (sweep_sound leaves a story with a fresh
        heartbeat alone): after every clip of a preview."""
        sound_studio._held(self.db.query(models.SoundStory), self.story.id, self.gen).update(
            {"heartbeat_at": datetime.utcnow()}, synchronize_session=False)
        self.db.commit()

    def release(self) -> None:
        db = self.db
        db.rollback()
        db.refresh(self.story)
        progress = dict(self.story.progress_json or {})
        progress.pop(sound_studio.HELD_FROM_KEY, None)
        task, prev = self.before
        for k, v in ((TASK_KEY, task), ("previous", prev)):
            if v is None:
                progress.pop(k, None)
            else:
                progress[k] = v
        back = self.previous if self.previous not in sound_studio.BUSY else "ready"
        done = sound_studio._mine(db.query(models.SoundStory), self.story.id, self.gen).update(
            {"status": back, "claim_token": "", "progress_json": progress, "error": self.error,
             "actual_cost": _actual(db, self.story.id)}, synchronize_session=False)
        if done != 1:
            # Cancelled meanwhile (Cancel gave the status, task and error
            # back): only this request's generation is let go, so the story
            # no longer counts as in flight (in_flight).
            sound_studio._held(db.query(models.SoundStory), self.story.id, self.gen).update(
                {"claim_token": "", "actual_cost": _actual(db, self.story.id)}, synchronize_session=False)
        db.commit()
        db.refresh(self.story)


def find(clips: list[Clip], key: str) -> Clip:
    for c in clips:
        if c.key == key:
            return c
    raise LookupError("no such clip in the current script")


def regenerate(db: Session, story: models.SoundStory, key: str, prepared: Optional[tuple] = None) -> models.SoundClip:
    """A new take of one clip or cue (a new seed; a sound made anew), made
    in the request under the story's lock, and selected. `prepared`: what
    prepare() returned for this story just now (else it runs here)."""
    from . import audio_mix, explicit_check

    _, clips, check = prepared or prepare(story)
    clip = find(clips, key)
    require_providers([clip])
    extra: dict = {}
    if explicit_check.active():
        # Its checks passed here (prepare): on a clean deployment the take
        # counts as checked on this server (audio_mix.clean_ok), written by
        # the lock's own claim UPDATE.
        extra["clean_checked"] = audio_mix.clean_checked(story, [clip], plan=clips)
    lock = _Lock(db, story, REGEN_KEY, extra=extra)
    try:
        with _scope(story.id):
            made = make_clip(db, story, clip, check, alive=lock.alive, fresh=True)
        db.commit()
        row_id = made.row.id
        if made.stop is not None:
            raise made.stop  # its first take is kept, flagged
    finally:
        lock.release()
    return db.get(models.SoundClip, row_id)


def select_take(db: Session, story: models.SoundStory, clip_id: int) -> models.SoundClip:
    row = db.get(models.SoundClip, clip_id)
    if row is None or row.story_id != story.id:
        raise LookupError("take not found")
    if row.status not in ("done", "flagged") or not row.path or not Path(row.path).exists():
        raise ValueError("that take has no audio")
    db.query(models.SoundClip).filter(models.SoundClip.story_id == story.id,
                                      models.SoundClip.cue_key == row.cue_key).update(
        {"selected": False}, synchronize_session=False)
    row.selected = True
    db.commit()
    db.refresh(row)
    return row


def _scope(story_id: int):  # noqa: ANN202
    from . import spend

    return spend.scope(ref=sound_studio.ref(story_id))


def scope_clips(doc: StoryDoc, clips: list[Clip], *, chapter: Optional[int] = None,
                start_line: Optional[int] = None, end_line: Optional[int] = None,
                first_minutes: Optional[float] = None) -> list[Clip]:
    """The clips of a preview: one chapter, a range of script lines, or
    the first minutes, each at most PREVIEW_MAX_MINUTES by the estimate (a
    longer chapter or range is previewed from its start: a preview is made
    in the request, under the story's lock). Beds and music aren't
    previewed (they're made by Generate)."""
    clips = [c for c in clips if c.kind in ("voice", "sfx")]
    if chapter is not None:
        return _capped([c for c in clips if c.chapter == chapter])
    if start_line is not None or end_line is not None:
        a = int(start_line or 1)
        b = int(end_line or 10 ** 9)
        return _capped([c for c in clips if any(a <= ln <= b for ln in c.lines)])
    minutes = min(float(first_minutes or PREVIEW_MAX_MINUTES), PREVIEW_MAX_MINUTES)
    limit = minutes * 60.0
    by_first: dict[str, list[Clip]] = {}
    for c in clips:
        by_first.setdefault(c.item_keys[0], []).append(c)
    t = 0.0
    out: list[Clip] = []
    for it in doc.items:
        if t >= limit:
            break
        if it.kind == "pause":
            t += float(it.seconds or 0.0)
            continue
        silence = story_script.silence_seconds(it)
        if silence is not None:
            t += silence
            continue
        # A line merged into an earlier clip is counted with that clip.
        for c in by_first.get(it.key, []):
            if out and t >= limit:
                break
            out.append(c)
            t += c.seconds
    return out


def _capped(chosen: list[Clip]) -> list[Clip]:
    limit = PREVIEW_MAX_MINUTES * 60.0
    out: list[Clip] = []
    t = 0.0
    for c in chosen:
        if out and t + c.seconds > limit:
            break
        out.append(c)
        t += c.seconds
    return out


def preview(db: Session, story: models.SoundStory, *, chapter: Optional[int] = None,
            start_line: Optional[int] = None, end_line: Optional[int] = None,
            first_minutes: Optional[float] = None, prepared: Optional[tuple] = None) -> dict:
    """Make only the clips of the scope (reused when already made) and mix
    them quickly (voices in order, sound effects after, under or at their
    offset, pauses as silence) into an MP3. Under the story's lock, in the
    request. `prepared`: what prepare() returned just now."""
    doc, clips, check = prepared or prepare(story)
    chosen = scope_clips(doc, clips, chapter=chapter, start_line=start_line, end_line=end_line,
                         first_minutes=first_minutes)
    if not chosen:
        raise NothingToVoice("Nothing to preview there.")
    require_providers(chosen)
    lock = _Lock(db, story, PREVIEW_KEY)
    try:
        with _scope(story.id):
            counts = run_clips(db, story, chosen, check, alive=lock.alive, save=lambda c: lock.beat())
        rows = {r.cue_key: r for r in _rows(db, story.id) if _usable(r)}
        out = story_dir(story.id) / f"preview-{uuid.uuid4().hex[:8]}.mp3"
        duration = mix(doc, chosen, rows, out, style=sound_studio.style_of(story))
        db.refresh(story)
        progress = dict(story.progress_json or {})
        old = (progress.get("preview_audio") or {}).get("path")
        progress["preview_audio"] = {"path": str(out), "duration": round(duration, 2), "clips": len(chosen),
                                     "scope": {"chapter": chapter, "start_line": start_line, "end_line": end_line,
                                               "first_minutes": first_minutes},
                                     "created_at": datetime.utcnow().isoformat()}
        sound_studio._held(db.query(models.SoundStory), story.id, lock.gen).update(
            {"progress_json": progress}, synchronize_session=False)
        db.commit()
        if old and old != str(out):
            Path(old).unlink(missing_ok=True)
    finally:
        lock.release()
    return {"duration": round(duration, 2), "clips": len(chosen), "made": counts["made"],
            "reused": counts["reused"], "flagged": counts["flagged"]}


def _preview_out(story: models.SoundStory) -> Optional[dict]:
    p = (story.progress_json or {}).get("preview_audio") or None
    if not p or not p.get("path") or not Path(p["path"]).exists():
        return None
    return {k: p.get(k) for k in ("duration", "clips", "scope", "created_at")}


def preview_path(story: models.SoundStory) -> Optional[Path]:
    p = (story.progress_json or {}).get("preview_audio") or {}
    path = Path(p["path"]) if p.get("path") else None
    return path if path is not None and path.exists() else None


def _blank_between(doc: StoryDoc, a: int, b: int) -> bool:
    """Whether the script has a blank line between lines `a` and `b`: a line
    number with no item on it (a sound or bed cue, a pause or a comment
    between two lines is not a paragraph break)."""
    if b <= a + 1:
        return False
    used = {it.line for it in doc.items}
    return any(n not in used for n in range(a + 1, b))


def _asmr_gap(doc: StoryDoc, idx: int, clip: Clip, nxt: Optional[Clip]) -> float:
    """The silence after a voice clip in an ASMR story (ASMR_GAPS): short
    between the parts of one line, longer between lines, longer still at a
    paragraph (a blank line in the script) and between chapters, stretched
    by up to ASMR_SLOWDOWN toward the end."""
    items = doc.items
    cur = items[idx]
    if nxt is not None and nxt.item_keys[:1] == clip.item_keys[:1]:
        kind = "part"
    else:
        own = set(clip.item_keys)
        following = next((it for it in items[idx + 1:] if it.kind == "speech" and it.key not in own
                          and story_script.silence_seconds(it) is None), None)
        if following is None:
            kind = "line"
        elif following.chapter != cur.chapter:
            kind = "chapter"
        elif _blank_between(doc, max(clip.lines or [cur.line]), following.line):
            kind = "paragraph"
        else:
            kind = "line"
    return ASMR_GAPS[kind] * (1.0 + ASMR_SLOWDOWN * idx / max(1, len(items) - 1))


def mix(doc: StoryDoc, clips: list[Clip], rows: dict[str, models.SoundClip], out: Path,
        style: Optional[str] = None) -> float:
    """A quick voice + sound mix of `clips` (ffmpeg adelay + amix) into an
    MP3. Returns its length in seconds. Where everything plays is the
    render's own timeline (audio_mix.timeline, shared so the preview and
    the render can't drift): a line with nothing to say is its silence; the
    pieces of a line cut at its pauses have those pauses' exact silences
    between them; [left] / [right] voices sit where the render puts them; a
    soft style's (`style`, default the doc's) sound effects sit lower under
    the voice with a peak limit (SFX_MIX), and an ASMR story has longer gaps
    (_asmr_gap)."""
    from . import audio_mix

    style = (doc.style if style is None else style or "").lower()
    soft = SFX_MIX.get(style)
    tl = audio_mix.timeline(doc, clips, rows, style, chapter_gap=0.0)
    events = tl.events
    out.parent.mkdir(parents=True, exist_ok=True)
    if not events:
        _ffmpeg(["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "1", "-c:a", "libmp3lame", str(out)])
        return 1.0
    with tempfile.TemporaryDirectory() as td:
        graph = [audio_mix.input_chain(i, e.start, e, soft, style) for i, e in enumerate(events)]
        # apad to the end: a silence at the end of the selection is kept.
        graph.append("".join(f"[a{i}]" for i in range(len(events)))
                     + f"amix=inputs={len(events)}:normalize=0:dropout_transition=0,alimiter=limit=0.95,"
                     f"apad=whole_dur={max(tl.length, 0.0):.3f}[out]")
        script = Path(td) / "graph.txt"
        script.write_text(";\n".join(graph))
        args: list[str] = []
        for e in events:
            args += ["-i", e.path]
        _ffmpeg([*args, *_graph_from_file(script), "-map", "[out]", "-c:a", "libmp3lame",
                 "-b:a", "160k", str(out)], timeout=1800)
    return _duration(out)


# ---------- the effects tool ----------


def make_effects(db: Session, prompt: str, seconds: float, *, loop: bool, variations: int) -> list[dict]:
    """1-4 variations of a sound effect, saved to the Library (SoundAsset):
    variation 1 is the shared cache's sound (the same as a story's), the
    others their own. Checked before anything is paid (registry.audio_guard:
    the word filter, the minors check and, on a clean deployment, the
    explicit-content check)."""
    from ..providers.registry import audio_guard
    from . import spend

    audio_guard(prompt)

    def budget(cost: float) -> None:
        msg = spend.over_budget_with(db, cost)
        if msg:
            raise BudgetReached(msg)

    out = []
    with spend.scope(ref="sound_effects"):
        for v in range(max(1, min(4, int(variations)))):
            asset, cached = generate_sound(db, prompt, seconds, loop=loop, variation=v, check_budget=budget)
            db.commit()
            out.append({**asset_out(asset), "cached": cached})
    return out


def effects_estimate(db: Session, prompt: str, seconds: float, *, loop: bool, variations: int) -> dict:
    s = get_settings()
    model = sound_model()
    keys = [sfx_key(prompt, seconds, loop, model, v) for v in range(max(1, min(4, int(variations))))]
    cached = _cached_assets(db, keys)
    unit = float(s.cost_sound_per_generation) if loop else float(seconds) * float(s.cost_sound_per_second)
    n = sum(1 for k in keys if k not in cached)
    lines = [sound_estimate._line(f"Sound effect{'s' if n != 1 else ''} ({n} × {seconds:g} s"
                                  f"{', loop' if loop else ''})", n, "sound", unit)]
    if len(keys) - n:
        lines.append(sound_estimate._line(f"Already in the library ({len(keys) - n})", len(keys) - n, "sound", 0.0))
    return {"currency": "USD", "total": round(n * unit, 4), "lines": lines, "is_estimate": True}


def asset_out(a: models.SoundAsset) -> dict:
    return {"id": a.id, "kind": a.kind, "name": a.name or "", "prompt": a.prompt or "", "seconds": a.seconds,
            "loop": bool(a.loop), "provider": a.provider or "", "model": a.model or "", "source": a.source,
            "story_id": a.story_id, "cost_usd": a.cost_usd or 0.0,
            "created_at": a.created_at.isoformat() if a.created_at else None}


# ---------- output ----------


def take_out(r: models.SoundClip, story_id: int) -> dict:
    qa_ = (r.params_json or {}).get("qa") or {}
    return {"id": r.id, "take_no": r.take_no, "selected": bool(r.selected), "status": r.status,
            "error": r.error or "", "duration": r.duration_seconds, "provider": r.provider or "",
            "model": r.model or "", "cost_usd": r.cost_usd or 0.0, "attempts": r.attempts or 0,
            "fingerprint": r.fingerprint, "lufs": qa_.get("lufs"),
            "url": f"/api/sound/stories/{story_id}/clips/{r.id}/audio",
            "created_at": r.created_at.isoformat() if r.created_at else None}


def clips_out(db: Session, story: models.SoundStory) -> dict:
    """The cue blocks of the editor: every clip of the current script with
    its state (missing | done | flagged | outdated), its takes and the
    price of a new take."""
    doc, clips = plan(story)
    rows = _rows(db, story.id)
    by_key: dict[str, list[models.SoundClip]] = {}
    for r in rows:
        by_key.setdefault(r.cue_key, []).append(r)
    blocks = []
    for c in clips:
        takes = by_key.get(c.key, [])
        sel = next((r for r in takes if _usable(r)), None)
        if sel is None:
            state = "missing"
        elif sel.fingerprint != c.fingerprint:
            state = "outdated"
        else:
            state = sel.status
        blocks.append({**c.to_out(), "state": state, "selected": sel.id if sel else None,
                       "takes": [take_out(r, story.id) for r in sorted(takes, key=lambda r: r.take_no or 0)]})
    return {"clips": blocks, "progress": progress_out(story),
            "chapters": [{"index": ch.index, "title": ch.title} for ch in doc.chapters]}
