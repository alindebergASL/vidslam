"""What an audio story costs before anything runs (Sound Studio).

estimate() returns the same shape as ambient.estimate_ambient_cost: line
items {item, qty, unit, unit_cost, cost} and a total. Voice is priced by
the characters each voice model is sent, sound effects by the second,
ambience beds per 30 s loop, music per track and the writer per call.
Mixing and rendering are local (ffmpeg) and cost nothing. Anything already
generated is counted as $0, so the price of "Resume" or of one edited line
is what is left to pay. "Already generated" means a done clip with the same
fingerprint (cue_fingerprint: the words and tags, the voice and its route,
the seconds of a sound), not merely the same cue: a line whose tags, voice
or model changed, or a sound whose length changed, is paid for again.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import math
from typing import Iterable, Optional, Union

from ..config import get_settings
from . import story_script
from .story_script import Item, StoryDoc

# Minutes of story one writer call produces (an outline is one more call).
MINUTES_PER_CHAPTER_CALL = 5


def voice_route(name: str, cast: Optional[dict], settings: Optional[dict]) -> tuple[str, str]:
    """(provider, model) that reads `name`'s lines: the character's own
    choice, else the story's, else the story default
    (registry.story_voice: ElevenLabs with the story model)."""
    from ..providers.registry import story_voice

    member = _member(name, cast)
    story = settings or {}
    if member.get("provider"):
        provider, model = str(member["provider"]), str(member.get("model") or "")
    else:
        provider = str(story.get("voice_provider") or "")
        model = str(member.get("model") or story.get("voice_model") or "")
    # The default is decided in one place, which the generator asks too
    # (registry.get_tts_for).
    return story_voice(provider, model)


def _member(name: str, cast: Optional[dict]) -> dict:
    return ((cast or {}).get(name) or {}) if isinstance(cast, dict) else {}


def voice_params(name: str, cast: Optional[dict], settings: Optional[dict]) -> dict:
    """Everything about the voice that shapes `name`'s audio: the route
    (voice_route), the voice id, seed, voice settings and style."""
    member, story = _member(name, cast), settings or {}
    provider, model = voice_route(name, cast, settings)
    return {"provider": provider, "model": model,
            "voice": str(member.get("voice_id") or story.get("voice_id") or ""),
            "seed": member.get("seed"),
            "voice_settings": member.get("voice_settings") or story.get("voice_settings") or None,
            "style": str(member.get("style") or "")}


# The pace a character is read at when it sets none (ElevenLabs
# VoiceSettings speed), by style: whispered styles read slower.
STYLE_SPEED = {"asmr": 0.85, "sleep": 0.9}
# A character's own speed (cast_json[NAME]["speed"]): the VoicesPanel range.
SPEED_MIN, SPEED_MAX, SPEED_STEP = 0.7, 1.2, 0.05
# ElevenLabs voice settings an ASMR story's voices get when neither the
# character nor the story sets its own: steadier, little style, no speaker
# boost (which brightens and pushes a whisper forward).
ASMR_VOICE_SETTINGS = {"stability": 0.7, "similarity_boost": 0.7, "style": 0.1, "use_speaker_boost": False}


def voice_speed(name: str, cast: Optional[dict], settings: Optional[dict]) -> Optional[float]:
    """The speed `name`'s lines are read at, to send (None: send none):
    the character's own (cast_json[NAME]["speed"], sent even at 1.0), else,
    when no voice settings already carry a speed, the style's default
    (STYLE_SPEED: asmr 0.85, sleep 0.9; other styles none, i.e. 1.0)."""
    member, story = _member(name, cast), settings or {}
    own = member.get("speed")
    if isinstance(own, (int, float)) and not isinstance(own, bool):
        return round(max(SPEED_MIN, min(SPEED_MAX, float(own))), 2)
    vs = member.get("voice_settings") or story.get("voice_settings") or {}
    if isinstance(vs, dict) and vs.get("speed") is not None:
        return None
    speed = STYLE_SPEED.get(str(story.get("style") or "").lower())
    return speed if speed is not None and speed != 1.0 else None


def default_voice_settings(name: str, cast: Optional[dict], settings: Optional[dict]) -> Optional[dict]:
    """The voice settings `name` is read with: its own or the story's
    (voice_params), else for an ASMR story ASMR_VOICE_SETTINGS; None for
    the provider's defaults."""
    p = voice_params(name, cast, settings)
    if p.get("voice_settings"):
        return p["voice_settings"]
    if str((settings or {}).get("style") or "").lower() == "asmr":
        return dict(ASMR_VOICE_SETTINGS)
    return None


def _digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str)
                          .encode("utf-8")).hexdigest()


def cue_fingerprint(item: Item, cast: Optional[dict] = None, settings: Optional[dict] = None) -> str:
    """What a cue's clip is made from, hashed (64 hex characters, as
    SoundClip.fingerprint stores it): a line's text with its tags and its
    voice (voice_params) and any delivery instructions; a sound's prompt, seconds or library id; a bed's
    layer and prompt. A finished clip with the same fingerprint is reused
    for free; anything else is generated (and priced) again."""
    if item.kind == "speech":
        params = voice_params(item.speaker, cast, settings)
        if item.instructions:
            # A retake with new delivery instructions is new audio.
            return _digest("voice", item.voice_text, params, item.instructions)
        return _digest("voice", item.voice_text, params)
    if item.kind == "sfx":
        return _digest("sfx", item.asset_id or "", item.prompt.lower(),
                       float(item.seconds or story_script.DEFAULT_SFX_SECONDS))
    if item.kind == "bed":
        return _digest("bed", item.action, item.layer, item.prompt.lower())
    return _digest(item.kind, item.key)


def music_fingerprint(prompt: str) -> str:
    """The fingerprint of the story's music track (settings music_prompt)."""
    return _digest("music", " ".join((prompt or "").split()).lower())


def voice_rate(provider: str, model: str) -> float:
    """USD per 1,000 characters."""
    if provider == "mock":
        return 0.0
    return get_settings().tts_rate(model)


def billed_chars(item: Item, provider: str, model: str = "") -> int:
    """Characters a provider is sent for a line: a tag-reading ElevenLabs
    model gets the tags too; the others get the words alone (as the
    adapters send them)."""
    from ..providers.elevenlabs_tts import TAG_MODELS

    if provider == "elevenlabs" and model in TAG_MODELS:
        return len(item.voice_text)
    return len(story_script.split_tags(item.voice_text)[1])


def _line(item: str, qty: float, unit: str, unit_cost: float) -> dict:
    return {"item": item, "qty": round(qty, 4) if isinstance(qty, float) else qty, "unit": unit,
            "unit_cost": round(unit_cost, 6), "cost": round(qty * unit_cost, 4)}


def done_fingerprints_for(db, story_id: int) -> set[str]:  # noqa: ANN001 — a Session
    """Fingerprints of the story's finished (selected) clips."""
    from .. import models

    rows = db.query(models.SoundClip.fingerprint).filter(
        models.SoundClip.story_id == story_id, models.SoundClip.status == "done",
        models.SoundClip.selected.is_(True)).all()
    return {r[0] for r in rows if r[0]}


def estimate(story: Union[StoryDoc, object], settings: Optional[dict] = None, *,
             cast: Optional[dict] = None, done_fingerprints: Optional[Iterable[str]] = None,
             db=None, write: Optional[bool] = None, target_minutes: Optional[int] = None) -> dict:  # noqa: ANN001
    """The price of `story` (a models.SoundStory, or a parsed StoryDoc).

    settings: the story's settings_json (style, voice_provider, voice_model,
    music_prompt...); cast: its cast_json (name → {provider, model, ...});
    done_fingerprints: fingerprints of the clips already generated
    (cue_fingerprint; read from `db` for a stored story when not given); write: add the writer's calls (default: when
    the story has a premise and no script yet)."""
    s = get_settings()
    doc: StoryDoc
    premise = ""
    if isinstance(story, StoryDoc):
        doc = story
    else:
        settings = settings if settings is not None else (getattr(story, "settings_json", None) or {})
        cast = cast if cast is not None else (getattr(story, "cast_json", None) or {})
        premise = getattr(story, "premise", "") or ""
        target_minutes = target_minutes or getattr(story, "target_minutes", None)
        doc = story_script.parse(getattr(story, "script_text", "") or "",
                                 style=str((settings or {}).get("style") or ""))
        if done_fingerprints is None and db is not None and getattr(story, "id", None):
            done_fingerprints = done_fingerprints_for(db, story.id)
    settings = settings or {}
    done_fps = set(done_fingerprints or ())

    def is_done(it: Item) -> bool:
        return bool(done_fps) and cue_fingerprint(it, cast, settings) in done_fps
    lines: list[dict] = []

    # Writing (an outline, then one call per chapter).
    if write is None:
        write = bool(premise.strip()) and not doc.speech()
    if write:
        minutes = int(target_minutes or settings.get("target_minutes") or 10)
        minutes = max(1, min(int(s.sound_story_max_minutes), minutes))
        calls = 1 + math.ceil(minutes / MINUTES_PER_CHAPTER_CALL)
        lines.append(_line(f"Writing ({calls} writer calls)", calls, "call", s.cost_chat_per_story_call))

    # Voice, by provider and model.
    groups: dict[tuple[str, str], dict] = {}
    skipped = 0
    for line in doc.speech():
        # A line with nothing to say is a silence (never sent); one with
        # pauses inside is sent in pieces (story_script.pause_pieces).
        if story_script.silence_seconds(line) is not None:
            continue
        for it in [p for p, _ in story_script.pause_pieces(line)] or [line]:
            if is_done(it):
                skipped += 1
                continue
            provider, model = voice_route(it.speaker, cast, settings)
            g = groups.setdefault((provider, model), {"chars": 0, "speakers": []})
            g["chars"] += billed_chars(it, provider, model)
            if it.speaker not in g["speakers"]:
                g["speakers"].append(it.speaker)
    for (provider, model), g in sorted(groups.items()):
        rate = voice_rate(provider, model) / 1000.0
        who = ", ".join(n.title() for n in g["speakers"][:4]) + (" …" if len(g["speakers"]) > 4 else "")
        label = f"Voice: {who} ({provider}{' ' + model if model else ''}, {g['chars']:,} characters)"
        lines.append(_line(label, g["chars"], "char", rate))

    # Sound effects: by the second; the same sound twice is paid once (the
    # shared cache), a library sound (#id) not at all.
    def sig(it: Item) -> tuple[str, float]:
        return it.prompt.lower(), float(it.seconds or story_script.DEFAULT_SFX_SECONDS)

    seen = {sig(it) for it in doc.sfx() if not it.asset_id and is_done(it)}
    sfx_secs = 0.0
    sfx_count = 0
    for it in doc.sfx():
        if it.asset_id or is_done(it):
            continue
        secs = sig(it)[1]
        if sig(it) in seen:
            continue
        seen.add(sig(it))
        sfx_secs += secs
        sfx_count += 1
    if sfx_count:
        lines.append(_line(f"Sound effects ({sfx_count}, {sfx_secs:g} s)", sfx_secs, "sec",
                           s.cost_sound_per_second))

    # Beds (settings beds): one 30 s seamless loop per ambience, a music
    # piece per music bed and for the story's music, every part of it a
    # call (sound_clips.music_parts). Judged as sent (a soft style's
    # wording), as Generate makes them.
    from . import sound_clips

    style = str(settings.get("style") or doc.style or "")
    ambience: set[str] = set()
    music: set[str] = set()
    beds_on = settings.get("beds") is not False
    heard = sound_clips.last_heard(doc)
    for n, it in enumerate(doc.items):
        if not (beds_on and it.kind == "bed" and it.action == "start" and it.prompt and n < heard):
            continue
        sent = dataclasses.replace(it, prompt=sound_clips.soft_prompt(it.prompt, style))
        if sound_clips.bed_fingerprint(sent) not in done_fps:
            # By the prompt as sent: the same prompt is the same parts
            # (made, and priced, once).
            (ambience if it.layer == "ambience" else music).add(" ".join(sent.prompt.lower().split()))
    preset = sound_clips.bed_preset(settings, style)
    if preset and not any(it.kind == "bed" and it.action == "start" for it in doc.items):
        it = Item(kind="bed", action="start", layer="ambience", prompt=sound_clips.preset_prompt(preset))
        if sound_clips.bed_fingerprint(it) not in done_fps:
            ambience.add(it.prompt.lower())
    extra = str(settings.get("music_prompt") or "").strip()
    if extra and sound_clips.music_clip_fingerprint(extra) not in done_fps:
        music.add(" ".join(extra.lower().split()))
    if ambience:
        lines.append(_line(f"Ambience beds ({len(ambience)} × 30 s loop)", len(ambience), "sound",
                           s.cost_sound_per_generation))
    if music:
        parts = len(music) * len(sound_clips.music_parts(sound_clips.music_seconds()))
        lines.append(_line(f"Music ({len(music)} piece{'s' if len(music) > 1 else ''}, {parts} part"
                           f"{'s' if parts > 1 else ''})", parts, "track", s.cost_music_per_generation))

    if skipped:
        lines.append(_line(f"Already generated ({skipped} lines)", skipped, "line", 0.0))
    lines.append(_line("Mix, loudness and export (FFmpeg)", 1, "render", 0.0))
    total = round(sum(line["cost"] for line in lines), 4)
    return {
        "currency": "USD",
        "total": total,
        "lines": lines,
        "is_estimate": True,
        "minutes": round(doc.est_seconds / 60.0, 1),
        "voiced_chars": doc.voiced_chars,
        "note": "Voices, sound effects, beds and music are paid once; anything already generated costs "
                "nothing again, and mixing or re-rendering is free.",
    }
