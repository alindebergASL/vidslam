"""Ambient mode: hour-long calm / landscape / spa videos.

An ambient scene is a VideoProject with mode="ambient_loop", exactly one
VideoShot (the loop clip) and the usual Render rows — so share links, render
history, download/export and S3 delivery all work unchanged. What differs is
the pipeline: no storyboard, no voiceover, no captions; one clip, one music
bed, and a seamless-loop compositor (renderer.compose_ambient).
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
import secrets
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Optional, Union

from sqlalchemy.orm import Session

from .. import models
from ..config import get_settings
from ..providers import get_image, provider_label, routes_per_model, video_capabilities
from ..providers import runware as _runware
from ..providers import sogni as _sogni
from ..providers.base import ImageRef, VideoCapabilities
from ..schemas.ambient import (
    LOOP_OPTIONS,
    TOTAL_OPTIONS,
    AmbientConfig,
    AmbientCreate,
    AmbientOut,
    AmbientPresetsOut,
    AmbientUpdate,
    LoopAtStakeOut,
    LoopPlanOut,
    LoopResumeOut,
    ModelChoiceOut,
    MusicMoodOut,
    OptionOut,
    PhotoRewrite,
    ScenePresetOut,
    SoundPresetOut,
)
from ..schemas.api import RenderOut, ShotOut
from . import alerts, disk, events, loop_health, loop_point, render_files, storage
from .image_settings import best_image_settings
from .model_registry import active_model as _active_model
from .model_registry import switched_off as _switched_off
from .provider_keys import ProviderUnavailable as _ProviderUnavailable
from .renderer import (
    FPS,
    MUSIC_JOIN_CROSSFADE,
    AmbientRenderInputs,
    RenderStopped,
    RenderTooLong,  # noqa: F401 - raised by timer_source; the API catches it from here
    _dims_for_aspect,
    best_frame,
    clip_length,
    compose_ambient,
    extract_frame,
    join_audio,
    join_segments,
    render_image_drift_clip,
    timer_source,
)

log = logging.getLogger("avs.ambient")

AMBIENT_MODE = "ambient_loop"
LOOP_SHOT_TYPE = "ambient_loop"
SEGMENT_SHOT_TYPE = "ambient_segment"
# Variations 2..N of a less-repetition scene (variation 1 is the loop shot).
VARIANT_SHOT_TYPE = "ambient_variant"
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32,64}")

# Prompt suffix that pushes video models toward loopable, low-motion footage.
_LOOP_DIRECTIVES = (
    " Locked-off static camera, no camera movement, no cuts, no people, no text. "
    "Very slow, gentle, continuous motion only. Consistent lighting and style from "
    "first frame to last so the clip loops seamlessly."
)

SCENE_PRESETS: list[ScenePresetOut] = [
    ScenePresetOut(
        id="waterfall", label="Waterfall", emoji="🏞️",
        tagline="Mist, moss and a steady cascade.",
        prompt="A tall waterfall in an old-growth temperate rainforest in the Pacific Northwest. A creek "
               "spills over the top of a dark basalt cliff about 30 metres high and falls into a shallow, "
               "clear pool of grey and brown stones of irregular sizes, then flows out between mossy "
               "boulders. Damp, muted green moss, sword ferns, a crooked fallen log, leaf litter, Douglas "
               "firs and western red cedars.",
        music_mood="spa", palette=("#1b5e5a", "#9fd9c8"),
    ),
    ScenePresetOut(
        id="fireplace", label="Fireplace", emoji="🔥",
        tagline="Logs burning down in a stone firebox.",
        prompt="A close view into the firebox of an old stone fireplace. Three split logs of different sizes "
               "burn on a bed of ash; one has burned through and broken into glowing chunks. Small, "
               "irregular flames, blackened bark, white ash on the ends of the logs, soot-stained bricks "
               "behind.",
        music_mood="piano", palette=("#4a1a0a", "#ff9a3c"),
    ),
    ScenePresetOut(
        id="ocean", label="Ocean", emoji="🌊",
        tagline="Slow waves rolling onto an empty shore.",
        prompt="A quiet stretch of ocean beach. Low waves break and wash up the wet sand in thin sheets of "
               "foam, with a few strands of kelp and small shells on the sand, a rocky headland in the "
               "distance and a flat, level horizon.",
        music_mood="zen", palette=("#0b3a66", "#7fc8ff"),
    ),
    ScenePresetOut(
        id="rainforest", label="Rain on leaves", emoji="🌧️",
        tagline="Rain landing on a banana leaf.",
        prompt="A close view of rain on a single large banana leaf and the ferns around it in a rainforest. "
               "Raindrops land and burst on the leaf, small beads of water collect along its ribs and drip "
               "from its torn edge; behind it, dark wet foliage out of focus.",
        music_mood="rain", palette=("#143d2b", "#8fd19e"),
    ),
    ScenePresetOut(
        id="snowfall", label="Snowfall", emoji="❄️",
        tagline="Quiet snow over a pine valley.",
        prompt="A quiet pine forest beside a frozen lake in winter. Large, slow snowflakes falling; "
               "snow-laden spruce and pine of uneven heights, a snow-covered shoreline with a few dark rocks "
               "and reeds poking through, the far shore fading into the falling snow.",
        music_mood="piano", palette=("#1d2a4a", "#dfe8ff"),
    ),
    ScenePresetOut(
        id="zen_garden", label="Zen garden", emoji="🪨",
        tagline="Raked sand, still water, one maple.",
        prompt="A small Japanese zen garden at a temple in Kyoto. Raked white gravel in parallel lines "
               "around moss-edged rocks, a still pond with a few koi just below the surface, a Japanese "
               "maple with red leaves, some fallen on the moss and water, the weathered edge of a wooden "
               "veranda in the foreground.",
        music_mood="singing_bowls", palette=("#3b2f2f", "#d98b6a"),
    ),
    ScenePresetOut(
        id="night_sky", label="Night sky", emoji="🌌",
        tagline="Stars slowly turning over the ridge.",
        prompt="The night sky over a dark mountain ridge in a remote desert. The Milky Way rises above the "
               "ridge in faint, natural colour, with thousands of stars of different brightness, a few "
               "silhouetted pines on the ridge and faint airglow near the horizon.",
        music_mood="zen", palette=("#0a0a2e", "#7c5cff"),
    ),
    ScenePresetOut(
        id="lavender", label="Lavender field", emoji="💜",
        tagline="Rows of lavender in late sun.",
        prompt="A lavender field in Provence: long, slightly uneven rows of lavender running toward low "
               "hills, bare dry soil between them, a stone farmhouse and a line of trees in the distance, a "
               "few bees on the nearest stems.",
        music_mood="acoustic", palette=("#4b2a6b", "#e9c6ff"),
    ),
    ScenePresetOut(
        id="candles", label="Candlelight", emoji="🕯️",
        tagline="Two candles on a quiet spa shelf.",
        prompt="Two white pillar candles burning on a slate shelf, one shorter and burned unevenly with a "
               "cracked rim, a little black soot on the inside of its well. Beside them a single smooth grey "
               "stone and a folded linen towel.",
        music_mood="spa", palette=("#2a1608", "#f2c27b"),
    ),
    ScenePresetOut(
        id="custom", label="Custom scene", emoji="✎",
        tagline="Describe your own place.",
        prompt="",
        music_mood="spa", palette=("#1b1e2d", "#7c5cff"),
    ),
]

MUSIC_MOODS: list[MusicMoodOut] = [
    MusicMoodOut(id="spa", label="Spa",
                 prompt="soft spa ambient music, warm pads, slow evolving textures, no drums, no vocals, "
                        "very calm, loopable"),
    MusicMoodOut(id="zen", label="Zen",
                 prompt="zen meditation music, gentle shakuhachi flute and soft drone, sparse, "
                        "spacious, no drums, no vocals, loopable"),
    MusicMoodOut(id="piano", label="Soft piano",
                 prompt="slow minimalist solo piano with long reverb tails, tender and quiet, "
                        "no drums, no vocals, loopable"),
    MusicMoodOut(id="singing_bowls", label="Singing bowls",
                 prompt="tibetan singing bowls and soft chimes, long sustained resonant tones, "
                        "meditative, no drums, no vocals, loopable"),
    MusicMoodOut(id="rain", label="Rain & nature",
                 prompt="gentle rain and distant soft thunder with faint ambient pad underneath, "
                        "natural, calm, no melody, no vocals, loopable"),
    MusicMoodOut(id="acoustic", label="Acoustic calm",
                 prompt="slow fingerstyle acoustic guitar with soft strings, warm and relaxed, "
                        "no drums, no vocals, loopable"),
    MusicMoodOut(id="none", label="No music", prompt=""),
]

# ---------- look, light, weather, sound ----------

# Look → the style phrase sent to the image/video model. Photoreal is the
# default and ignores strength; its prompt is built as a photograph (see
# still_prompt), because "photorealistic, highly detailed" and stacked
# adjectives pulled every model toward the glossy AI look in a blind test.
LOOKS: dict[str, tuple[str, str]] = {
    "photoreal": ("Photoreal", "a real, unedited photograph with natural, true-to-life colour"),
    "cinematic": ("Cinematic film", "cinematic film still, rich color grade, shallow depth of field, "
                                    "subtle 35mm film grain"),
    "painterly": ("Painterly", "oil painting, visible brush strokes, impressionist palette"),
    "watercolor": ("Watercolor", "watercolor illustration, soft washes, paper texture"),
    "anime": ("Hand-drawn anime", "hand-drawn anime background art, painted clouds, soft cel shading"),
    "claymation": ("Claymation", "stop-motion claymation miniature diorama, handcrafted clay textures"),
    "dreamy": ("Dreamy", "dreamy and ethereal, soft focus, gentle glow, pastel haze"),
}
# Light and weather as plain descriptions of the light, not mood words:
# "golden hour" and "glow" brought sunstars and god rays with every model.
TIMES_OF_DAY: dict[str, tuple[str, str]] = {
    "any": ("As written", ""),
    "dawn": ("Dawn", "Early morning before sunrise: cool, dim light from a pale sky, a little low mist, "
                     "no direct sun."),
    "golden_hour": ("Golden hour", "Late-afternoon sun low in the sky from one side, warm light on the "
                                   "upper parts of the scene while the lower parts are in shade; the sun "
                                   "itself is out of frame, and there are no visible rays."),
    "midday": ("Midday", "Bright, even midday light."),
    "dusk": ("Dusk", "About twenty minutes after sunset: dim, even blue-grey light with no direct sun, "
                     "colours muted."),
    "night": ("Night", "At night, lit only by moonlight, with deep blue shadows and much of the scene "
                       "in darkness."),
}
WEATHERS: dict[str, tuple[str, str]] = {
    "any": ("As written", ""),
    "clear": ("Clear", "A clear sky."),
    "light_rain": ("Light rain", "Light, gentle rain is falling."),
    "heavy_rain": ("Heavy rain", "Heavy, steady rain is falling."),
    "snow": ("Snow", "Soft snow is falling."),
    "fog": ("Fog", "Fog drifts slowly through the scene."),
}

# Scenes lit by their own fire or candles: a time of day describes outside.
INDOOR_PRESETS = frozenset({"fireplace", "candles"})
# Each preset's own light (used when no time of day is chosen, so a chosen
# time replaces it instead of contradicting it) and camera (photoreal only).
PRESET_LIGHT: dict[str, str] = {
    "waterfall": "Soft, even light on a bright overcast day, with deep natural shadows under the trees.",
    "fireplace": "Lit only by the fire, warm and uneven, with deep shadows at the edges of the frame.",
    "ocean": "Soft late-afternoon light under thin high cloud, with a little sea haze over the water.",
    "rainforest": "Dim, flat light under heavy cloud.",
    "snowfall": "Flat, cool light on an overcast winter afternoon.",
    "zen_garden": "Soft overcast daylight.",
    "night_sky": "No moon; the landscape is lit only by starlight.",
    "lavender": "Warm late-afternoon sun from the side, with light haze over the hills.",
    "candles": "Warm, dim candlelight only, with soft falloff into a dark background.",
}
PRESET_CAMERA: dict[str, str] = {
    "waterfall": "Shot on a full-frame camera with a 24 mm lens at f/8 and 1/250 s from a tripod at eye "
                 "level, so the falling water keeps its texture rather than a silky blur.",
    "fireplace": "Shot on a full-frame camera with a 50 mm lens at f/2.8 and 1/125 s from a tripod, slightly "
                 "underexposed with natural sensor noise in the shadows.",
    "ocean": "Shot on a full-frame camera with a 24 mm lens at f/8 and 1/250 s from a tripod at standing "
             "height, horizon level.",
    "rainforest": "Shot on a full-frame camera with a 100 mm macro lens at f/4 and 1/1000 s from a tripod, "
                  "so the nearest drops are frozen and the background rain is invisible.",
    "snowfall": "Shot on a full-frame camera with a 35 mm lens at f/5.6 and 1/250 s from a tripod.",
    "zen_garden": "Shot on a full-frame camera with a 35 mm lens at f/8 from a tripod at seated height.",
    "night_sky": "Shot on a full-frame camera with a 20 mm f/1.8 lens, a 15-second exposure at ISO 3200 "
                 "on a tripod, with natural sensor noise.",
    "lavender": "Shot on a full-frame camera with a 35 mm lens at f/8 and 1/500 s from a tripod at waist "
                "height.",
    "candles": "Shot on a full-frame camera with a 85 mm lens at f/2 and 1/60 s from a tripod, natural "
               "sensor noise in the dark areas.",
}
# Closing lines for the photoreal look: what a real photo / real footage is,
# and what to avoid (OpenAI's own realism guidance uses the same wording).
PHOTO_STILL = ("Off-centre, natural composition. Natural, true-to-life colours with no colour grading. "
               "It should look like a real photograph someone could have taken, not an enhanced, "
               "retouched or cinematic image.")
PHOTO_VIDEO = ("Natural, true-to-life colour with no colour grading, like real camera footage, not an "
               "enhanced or cinematic video.")

SOUND_PRESETS: list[SoundPresetOut] = [
    SoundPresetOut(id="rain", label="Rain", prompt="steady gentle rain on leaves and ground, close and calm, no thunder"),
    SoundPresetOut(id="thunderstorm", label="Thunderstorm",
                   prompt="heavy rain with distant rolling thunder, calm and enveloping"),
    SoundPresetOut(id="fireplace", label="Crackling fire", prompt="crackling fireplace, soft pops and embers, cozy"),
    SoundPresetOut(id="ocean", label="Ocean waves", prompt="slow ocean waves washing onto a sandy shore"),
    SoundPresetOut(id="stream", label="Flowing stream", prompt="gentle forest stream flowing over smooth stones"),
    SoundPresetOut(id="waterfall", label="Waterfall", prompt="distant waterfall, steady rushing water, soft and even"),
    SoundPresetOut(id="forest", label="Forest birds",
                   prompt="quiet forest ambience with soft birdsong and light breeze in the leaves"),
    SoundPresetOut(id="night", label="Night crickets", prompt="calm summer night, crickets and soft distant frogs"),
    SoundPresetOut(id="wind", label="Soft wind", prompt="soft winter wind, gentle and even, no gusts"),
]
_SOUND_BY_ID = {p.id: p for p in SOUND_PRESETS}
# "auto": weather wins (rain on screen should sound like rain), then the scene.
_AUTO_SOUND_BY_WEATHER = {"light_rain": "rain", "heavy_rain": "thunderstorm", "snow": "wind"}
_AUTO_SOUND_BY_SCENE = {
    "waterfall": "waterfall", "fireplace": "fireplace", "ocean": "ocean", "rainforest": "rain",
    "snowfall": "wind", "zen_garden": "stream", "night_sky": "night", "lavender": "forest",
    "candles": "fireplace",
}


def look_phrase(cfg: AmbientConfig) -> str:
    """The look alone, shaped by its strength (photoreal ignores strength)."""
    name, phrase = LOOKS.get(cfg.look, LOOKS["photoreal"])
    if cfg.look == "photoreal":
        return phrase
    if cfg.look_strength < 0.34:
        return f"mostly realistic with a subtle {name.lower()} touch ({phrase})"
    if cfg.look_strength <= 0.67:
        return f"in a {name.lower()} style: {phrase}"
    return f"fully stylized, {phrase}, strongly {name.lower()}"


def light_phrase(cfg: AmbientConfig, *, preset_light: bool = True) -> str:
    """Time of day and weather as sentences. With neither chosen, a preset
    scene keeps its own light (custom text describes its own). A preset's
    light describes its sky, so a chosen weather replaces it too. Indoor
    presets stay lit by their fire or candles; time and weather are outside."""
    time_of_day = TIMES_OF_DAY.get(cfg.time_of_day, ("", ""))[1]
    weather = WEATHERS.get(cfg.weather, ("", ""))[1]
    own = PRESET_LIGHT.get(cfg.scene_preset, "") if preset_light and not cfg.scene_prompt.strip() else ""
    if cfg.scene_preset in INDOOR_PRESETS:
        label = TIMES_OF_DAY.get(cfg.time_of_day, ("", ""))[0].lower() if time_of_day else ""
        outside = [f"It is {label} outside." if label else "",
                   f"Outside, {weather[0].lower()}{weather[1:]}" if weather else ""]
        return " ".join(x for x in (own, *outside) if x)
    light = time_of_day or (own if not weather else "")
    return " ".join(x for x in (light, weather) if x)


def style_phrase(cfg: AmbientConfig) -> str:
    """Light + weather + look, as one phrase (for summaries and stylized looks)."""
    return " ".join(x for x in (light_phrase(cfg, preset_light=False), look_phrase(cfg)) if x)


def _text_fingerprint(text: str) -> str:
    return hashlib.sha1(text.strip().encode()).hexdigest()[:16]


def active_rewrite(cfg: AmbientConfig) -> Optional[PhotoRewrite]:
    """The photo rewrite of the typed description, when it applies: a
    photoreal scene with its own text, rewriting on, and a rewrite made from
    exactly this text (an edited description waits for a new one)."""
    text = cfg.scene_prompt.strip()
    rw = cfg.photo
    if (cfg.look != "photoreal" or not cfg.rewrite_prompt or not text or rw is None
            or cfg.picture_origin in OWN_PICTURE or not rw.scene.strip()
            or rw.source != _text_fingerprint(text)):
        return None
    return rw


# Pictures the user brought: their text describes motion, not a place to invent.
OWN_PICTURE = frozenset({"upload", "studio", "asset"})


def _with_current_rewrite(db: Session, project: models.VideoProject, cfg: AmbientConfig) -> AmbientConfig:
    """Before generating: make a rewrite the scene doesn't have yet (one that
    failed at save time, or a scene from before rewrites) and store it, so
    the new clip or picture and the stored prompt agree. The caller commits.

    The rewrite can take up to a minute, so the row is re-read before the
    rewrite is written into it: a copy loaded earlier would overwrite
    whatever was saved meanwhile."""
    new = ensure_photo_rewrite(cfg)
    if new.photo == cfg.photo:
        return cfg
    db.refresh(project)
    fresh = _config_of(project)
    if _rewrite_inputs(fresh) != _rewrite_inputs(cfg):
        return fresh  # the text changed meanwhile: this rewrite is for the old one
    _set_state(project, "photo", new.photo.model_dump() if new.photo else None)
    return fresh.model_copy(update={"photo": new.photo})


def _rewrite_inputs(cfg: AmbientConfig) -> tuple:
    return (cfg.scene_prompt.strip(), cfg.look, cfg.rewrite_prompt, cfg.picture_origin)


def _rewrite_key(cfg: AmbientConfig) -> Optional[tuple[str, str, str]]:
    rw = active_rewrite(cfg)
    return (rw.scene, rw.light, rw.camera) if rw else None


def needs_photo_rewrite(cfg: AmbientConfig) -> bool:
    """Whether ensure_photo_rewrite would call the planner for this config."""
    text = cfg.scene_prompt.strip()
    if cfg.look != "photoreal" or not cfg.rewrite_prompt or not text or cfg.picture_origin in OWN_PICTURE:
        return False
    return not (cfg.photo is not None and cfg.photo.source == _text_fingerprint(text)
                and cfg.photo.scene.strip())


def _rewrite_affordable() -> bool:
    """The planner call is paid: none once the monthly budget cap is hit
    (the same check budget_guard makes)."""
    from ..db import SessionLocal
    from . import spend

    db = SessionLocal()
    try:
        return spend.over_budget(db) is None
    except Exception as e:  # noqa: BLE001 — an unreadable budget shouldn't block a ~$0.001 call
        log.warning("couldn't read the budget before a scene rewrite (%s)", str(e)[:200])
        return True
    finally:
        db.close()


def ensure_photo_rewrite(cfg: AmbientConfig, *, allow: Optional[Callable[[], bool]] = None) -> AmbientConfig:
    """Make (or keep) the photo rewrite of a typed description: one short
    call to the planner model, only when the text changed. On any failure
    the scene just uses the text as typed. Over budget, or when `allow`
    (asked only right before a call) says no, it is skipped the same way:
    generating later makes the missing rewrite."""
    if not needs_photo_rewrite(cfg):
        return cfg
    if not _rewrite_affordable() or (allow is not None and not allow()):
        log.info("scene description rewrite skipped (budget or rate limit); using it as typed")
        return cfg.model_copy(update={"photo": None})
    from .content_mode import chat_model
    from .model_registry import switched_off

    if switched_off("chat", chat_model()):
        log.info("scene description rewrite skipped (the planner's provider is switched off)")
        return cfg.model_copy(update={"photo": None})
    text = cfg.scene_prompt.strip()
    try:
        from ..providers import get_chat

        out = get_chat().rewrite_scene(text)
        rw = PhotoRewrite(source=_text_fingerprint(text), scene=out.get("scene", "")[:3000],
                          light=out.get("light", "")[:1000], camera=out.get("camera", "")[:1000])
    except Exception as e:  # noqa: BLE001 — the typed text still works
        log.warning("scene description rewrite failed (%s); using it as typed", str(e)[:300])
        return cfg.model_copy(update={"photo": None})
    return cfg.model_copy(update={"photo": rw if rw.scene.strip() else None})


def _light_with_rewrite(cfg: AmbientConfig, rw: Optional[PhotoRewrite]) -> str:
    """A chosen time of day or weather replaces the rewrite's light, except
    indoors, where the fire or candles stay the light and time and weather
    are what's outside."""
    chosen = light_phrase(cfg)
    if not rw:
        return chosen
    if cfg.scene_preset in INDOOR_PRESETS:
        return " ".join(x for x in (_sentence(rw.light), chosen) if x)
    return chosen or _sentence(rw.light)


def _scene_text(cfg: AmbientConfig) -> str:
    preset = _PRESET_BY_ID.get(cfg.scene_preset)
    return cfg.scene_prompt.strip() or (preset.prompt if preset else "")


def _sentence(text: str) -> str:
    text = text.strip()
    if not text:
        return text
    text = text[0].upper() + text[1:]
    return text if text[-1] in ".!?" else text + "."


def resolve_sound_prompt(cfg: AmbientConfig) -> str:
    """'' = no sound bed. A custom sound_prompt wins over the preset."""
    if cfg.sound == "none":
        return ""
    if cfg.sound_prompt.strip():
        return cfg.sound_prompt.strip()
    sid = cfg.sound
    if sid == "auto":
        sid = _AUTO_SOUND_BY_WEATHER.get(cfg.weather) or _AUTO_SOUND_BY_SCENE.get(cfg.scene_preset, "")
    preset = _SOUND_BY_ID.get(sid)
    return (preset.prompt + SOUND_PRESET_SUFFIX) if preset else ""


SOUND_PRESET_SUFFIX = ", seamless loop, no music, no voices"


def preset_audio_prompts() -> list[str]:
    """Every sound and music prompt the app itself writes (the presets, as
    resolve_sound_prompt and resolve_music_prompt send them): fixed text,
    vetted once (services/vetted_audio.py), never a user's."""
    return [*(p.prompt + SOUND_PRESET_SUFFIX for p in SOUND_PRESETS if p.prompt),
            *(m.prompt for m in MUSIC_MOODS if m.prompt)]


def sound_path(project: models.VideoProject) -> Path:
    return storage.render_subdir(project.id) / "sound.mp3"


def generate_sound_bed(db: Session, project: models.VideoProject, cfg: AmbientConfig) -> Optional[Path]:
    """One 30 s looping clip; the renderer loops it (with a crossfaded seam)
    under the music for the full length. Spend is attributed to the scene."""
    from . import spend

    with spend.scope(project_id=project.id):
        return _generate_sound_bed(db, project, cfg)


def _generate_sound_bed(db: Session, project: models.VideoProject, cfg: AmbientConfig) -> Optional[Path]:
    from ..providers.registry import get_sound
    from .pipeline import _log_provider_call

    prompt = resolve_sound_prompt(cfg)
    out = sound_path(project)
    if not prompt:
        out.unlink(missing_ok=True)
        return None
    from .pipeline import check_audio_prompt

    check_audio_prompt(prompt)
    sound = get_sound()
    data = sound.generate(prompt=prompt, duration_seconds=30)
    out.write_bytes(data)
    _log_provider_call(db, project_id=project.id, provider=sound.__class__.__name__, endpoint="sound.generate",
                       request_summary={"sound": cfg.sound, "prompt": prompt[:120]},
                       response_summary={"bytes": len(data)})
    return out

_PRESET_BY_ID = {p.id: p for p in SCENE_PRESETS}
_MOOD_BY_ID = {m.id: m for m in MUSIC_MOODS}


def preview_path(preset_id: str) -> Path:
    d = get_settings().data_path / "ambient_previews"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{re.sub(r'[^a-z0-9_]', '', preset_id)}.png"


def _preview_fingerprint(preset_id: str) -> str:
    """Changes whenever the preset's still prompt does, so a preview made
    from an older prompt isn't shown as what the preset looks like now."""
    return hashlib.sha1(still_prompt(AmbientConfig(scene_preset=preset_id)).encode()).hexdigest()[:16]


def preview_is_current(preset_id: str) -> bool:
    path = preview_path(preset_id)
    stamp = path.with_suffix(".prompt")
    return path.exists() and stamp.exists() and stamp.read_text().strip() == _preview_fingerprint(preset_id)


# ---------- models for stills and loop clips ----------

# Shown first in the scene builder, with what they're like in practice
# (blind realism tests, Nov 2026). Every other catalog model stays selectable.
STILL_MODEL_CHOICES: list[ModelChoiceOut] = [
    ModelChoiceOut(id="openai/gpt-image-2.6-sunburst", label="GPT Image 2.6 Sunburst",
                   note="Most realistic in a blind test. About $0.13 and 2 minutes per picture.",
                   est_cost=0.13, recommended=True),
    ModelChoiceOut(id="google/gemini-nano-banana-2.1", label="Nano Banana 2.1",
                   note="A close second, faster and cheaper: about $0.05 per picture.", est_cost=0.055),
    ModelChoiceOut(id="black-forest-labs/flux-3-image", label="FLUX.3",
                   note="A different look, about $0.10 per picture. Less realistic in the test.", est_cost=0.10),
]
VIDEO_MODEL_CHOICES: list[ModelChoiceOut] = [
    ModelChoiceOut(id="alibaba/wan-3.0", label="Wan 3.0",
                   note="The most lifelike motion, and keeps the look of the picture; its brightness and colour can "
                        "slowly change, which can show where the loop starts again. About $0.17 per second.",
                   recommended=True),
    ModelChoiceOut(id="google/gemini-omni-1.2-flash", label="Gemini Omni 1.2 Flash",
                   note="New and untested here: it was failing in November 2026. Clips up to 15 seconds.",
                   experimental=True),
    ModelChoiceOut(id="google/gemini-omni-1.1-flash", label="Gemini Omni 1.1 Flash",
                   note="Livelier water, but in a test it changed how rock looked.",
                   experimental=True),
]
# Offered as well when a Sogni key is set. Blind loop test, Nov 2026 (4
# presets, closed 10 s loops from the same picture): MiniMax H3 FastH3 made
# the most seamless, steadiest loops (7.8 overall against Wan 3.0's 7.4), with
# softer, calmer motion; its two-stage version keeps the seams and is much
# sharper, but takes about 8 minutes a clip. LTX-2.5 (4.5) isn't offered.
SOGNI_VIDEO_CHOICES: list[ModelChoiceOut] = [
    ModelChoiceOut(id="sogni/minimax-h3-fasth3-flf2v-turbo-2stage", label="MiniMax H3 sharp (Sogni)",
                   note="Repeats as smoothly as MiniMax H3 fast (the smoothest in a blind test), and about as sharp "
                        "as the picture. Free on Sogni's Free Spark. Slow: about 8 minutes for a 10-second clip, "
                        "longer for 15 seconds, one clip at a time. Clips of 6 to 15 seconds.",
                   est_cost=0.0),
    ModelChoiceOut(id="sogni/minimax-h3-fasth3-flf2v-turbo", label="MiniMax H3 fast (Sogni)",
                   note="Repeats just as smoothly and is ready in a minute or two, but softer than the picture. "
                        "Free on Sogni's Free Spark. Clips of 6 to 15 seconds.", est_cost=0.0),
]
_STILL_COST = {c.id: c.est_cost for c in STILL_MODEL_CHOICES if c.est_cost is not None}


def measured_still_cost(model: str) -> Optional[float]:
    """What a picture on `model` cost at the settings the app asks for, where that was measured."""
    return _STILL_COST.get(model)


def _offered(choices: list[ModelChoiceOut], kind: str) -> list[ModelChoiceOut]:
    """Choices whose provider isn't switched off in Settings → API keys."""
    from .model_registry import provider_for

    return [c for c in choices if provider_for(kind, c.id) != "unavailable"]


def video_model_choices() -> list[ModelChoiceOut]:
    """The video models offered up front: Sogni's too when it's on and keyed."""
    from . import provider_keys

    choices = list(VIDEO_MODEL_CHOICES)
    if provider_keys.usable("sogni"):
        # Only those Sogni still lists (its synced model list).
        choices += [c for c in SOGNI_VIDEO_CHOICES if _sogni.video_model(c.id) is not None]
    return _offered(choices, "video")


def still_model_choices() -> list[ModelChoiceOut]:
    return _offered(list(STILL_MODEL_CHOICES), "image")


def still_model_chain(cfg: AmbientConfig) -> list[str]:
    """Image models to try for this scene's stills, in order: the scene's
    own choice (or, for an older Still + drift scene, its image-model
    override), else AMBIENT_STILL_MODEL, else the active image model; then
    the fallback model if that call fails."""
    s = get_settings()
    active = _active_model("image")
    legacy = cfg.model_override if cfg.source == "image_drift" else ""
    if legacy and _is_video_model(legacy):
        legacy = ""  # a video model left over from before the switch to Still + drift
    primary = cfg.still_model or legacy or s.ambient_still_model or active
    if primary.startswith("custom:"):
        return [primary]  # the scene's own trained model: a different model isn't a substitute
    chain = [primary, s.ambient_still_fallback_model or active]
    return [m for i, m in enumerate(chain) if m and m not in chain[:i]]


def _live_chain(cfg: AmbientConfig) -> list[str]:
    """still_model_chain without models whose provider is switched off in
    Settings (unless every one is: then generate_still refuses, or a run
    already under way finishes on them)."""
    from .model_registry import provider_for, switched_off

    chain = still_model_chain(cfg)
    live = [m for m in chain if not switched_off("image", m)]
    if len(live) < len(chain) and not get_settings().mock_providers:
        # A switched-off model isn't replaced by a placeholder (no-key) one.
        live = [m for m in live if provider_for("image", m) != "mock"]
    return live or chain


def makes_stills(cfg: AmbientConfig) -> bool:
    """Whether the scene's stills come from the still model rather than its
    own picture: always without a picture of the scene's own; with one, only
    for Day to night's other times of day. (A video scene also has to make
    stills at all: see uses_still_model.)"""
    return not cfg.picture_origin or (cfg.variety == "day_night" and variant_count(cfg) > 1)


def uses_still_model(cfg: AmbientConfig) -> bool:
    """Whether generating this scene calls the still model. Still + drift
    always makes its stills (except where its own picture is the still); a
    video scene only when its plan starts clips from a still (an anchor or
    a first frame), as _start_video_chain does. Takes share the first
    still, so with the scene's own picture they make none."""
    if cfg.source == "image_drift":
        return makes_stills(cfg)
    plan = plan_loop(cfg)
    return (plan.first_frame_still or plan.anchored) and makes_stills(cfg)


def _is_video_model(model: str) -> bool:
    if model in {c.id for c in VIDEO_MODEL_CHOICES} or model == _active_model("video"):
        return True
    if _sogni.is_sogni(model) and _sogni.video_model(model) is not None:
        return True  # no catalog needed for Sogni's own list
    if _runware.is_runware(model):
        return _runware.is_video_model(model)
    try:
        from . import model_catalog

        return model_catalog.find("video", model) is not None
    except Exception:  # noqa: BLE001 — catalog unavailable: assume it's an image model
        return False


def _takes_reference(model: str) -> bool:
    """Whether a still model applies a reference picture. Sogni models do
    through Sogni's edit_image tool (sogni.edit_route), unless that's off;
    Runware's edit models (inputs.referenceImages) do."""
    if _runware.is_runware(model):
        return _runware.takes_reference(model)
    return not _sogni.is_sogni(model) or _sogni.can_use_references(model)


def reference_still_attempts(cfg: AmbientConfig) -> list[tuple[str, bool]]:
    """(model, with the reference picture), in the order generate_still
    tries them for a still made from a reference (Day to night's "same
    place, other light"). Models that apply the reference come first, if a
    real provider serves them: the fallback picture model (most realistic
    relight in a blind test) before a Sogni edit (most faithful, free),
    unless SOGNI_SAME_PLACE_FIRST. Then, as the last resort, the text alone
    on the scene's models, so a scene still finishes."""
    from .model_registry import provider_for

    chain = _live_chain(cfg)
    mock = get_settings().mock_providers
    usable = [m for m in chain if _takes_reference(m) and (mock or provider_for("image", m) != "mock")]
    # Sogni first only for a scene whose own Picture model is a Sogni one.
    sogni_first = bool(get_settings().sogni_same_place_first) and bool(chain) and _sogni.is_sogni(chain[0])
    usable.sort(key=lambda m: _sogni.is_sogni(m) != sogni_first)
    # Two Sogni models can share an editor: one edit attempt each editor.
    editors: set[str] = set()
    with_refs: list[str] = []
    for m in usable:
        route = _sogni.edit_route(m, [_PROBE_REF], "same_place") if _sogni.is_sogni(m) else None
        if route is not None:
            if route.model.selector in editors:
                continue
            editors.add(route.model.selector)
        with_refs.append(m)
    return [(m, True) for m in with_refs] + [(m, False) for m in chain if m not in usable or _sogni.is_sogni(m)]


_PROBE_REF = ImageRef(url="https://example.invalid/still.png", role="scene")


def reference_still_chain(cfg: AmbientConfig) -> list[str]:
    """The models reference_still_attempts tries, in order."""
    return list(dict.fromkeys(m for m, _ in reference_still_attempts(cfg)))


def still_cost(cfg: AmbientConfig) -> float:
    """Rate-card cost of one still on this scene's primary still model."""
    chain = _live_chain(cfg)
    return _still_model_cost(chain[0] if chain else "")


def reference_still_cost(cfg: AmbientConfig) -> float:
    """Rate-card cost of a "same place" still: its first attempt (see
    reference_still_attempts). A Sogni edit is priced as the edit."""
    attempts = reference_still_attempts(cfg)
    if not attempts:
        return _still_model_cost("")
    model, with_refs = attempts[0]
    if with_refs and _sogni.is_sogni(model):
        route = _sogni.edit_route(model, [_PROBE_REF], "same_place")
        if route is not None:
            return _sogni.edit_spend_usd(route.model.selector, 1)
    return _still_model_cost(model)


def _still_model_cost(model: str) -> float:
    s = get_settings()
    if model and model == s.ambient_still_model:
        return s.cost_ambient_still
    if _sogni.is_sogni(model):
        return _sogni.image_spend_usd(model)
    if _runware.is_runware(model):
        return _runware.image_cost_usd(model)
    measured = _STILL_COST.get(model)
    if measured is None:
        from . import model_catalog

        measured = model_catalog.picture_usd(model)
    return s.cost_image_per_item if measured is None else measured


def _video_rate(model: str) -> float:
    """Rate-card USD per second of loop video on `model`."""
    if _sogni.is_sogni(model):
        return _sogni.video_spend_rate_usd(model)
    if _runware.is_runware(model):
        return _runware.video_rate_usd(model)
    return get_settings().cost_video_per_second


def generate_still(db: Session, cfg: AmbientConfig, *, prompt: str, aspect_ratio: str,
                   references: Optional[list[ImageRef]] = None, negative_prompt: str = "",
                   edit_prompt: str = "", project_id: Optional[int] = None,
                   endpoint: str = "image.generate(still)",
                   summary: Optional[dict] = None) -> tuple[bytes, str]:
    """One still for this scene, at the model's best settings. If the
    primary model fails (an outage, a timeout, another error), retry once
    with the fallback model. Returns (image bytes, model used).

    A refusal for content is final for this still, never retried on
    another model: the app's minors refusal, a Sogni safety pause, a
    Runware content refusal, or a vendor's moderation saying no
    (providers/refusals.is_content_refusal). The next model may have no
    filter at all (the default fallback is an OpenRouter model).

    With `references` (Day to night's "same place"), `prompt` is the full
    still prompt and `edit_prompt` an instruction to change only the light
    (same_place_prompt). A Sogni edit gets the instruction; another model
    that applies the reference gets the full prompt plus _SAME_PLACE; the
    text-only last resort gets the full prompt."""
    from .pipeline import _log_provider_call, _pname, _resolve_model

    last: Optional[Exception] = None
    attempts = reference_still_attempts(cfg) if references else [(m, False) for m in _live_chain(cfg)]
    for model, with_refs in attempts:
        model = _resolve_model(db, model)
        image = None
        settings = best_image_settings(model, aspect_ratio)
        if with_refs and _sogni.is_sogni(model):
            settings = {**(settings or {}), "reference_intent": "same_place"}
        if not with_refs:
            call_prompt = prompt
        elif edit_prompt and _sogni.is_sogni(model):
            call_prompt = edit_prompt
        else:
            call_prompt = prompt + _SAME_PLACE
        try:
            # Per model: a sogni/ primary can fall back to an OpenRouter model.
            image = get_image(model) if routes_per_model("image", model) else get_image()
            png = image.generate(model=model, prompt=call_prompt, references=(references or []) if with_refs else [],
                                 negative_prompt=negative_prompt, settings=settings)
        except Exception as e:  # noqa: BLE001 — try the fallback model
            from ..providers.refusals import is_content_refusal
            from .safety import UnsafeScriptError

            if isinstance(e, UnsafeScriptError):
                raise  # refused for minors: no other model gets it either
            refused = is_content_refusal(e)
            if not refused:
                last = e
                log.warning("still with %s failed (%s); trying the next model", model, str(e)[:300])
                if isinstance(e, _ProviderUnavailable):
                    continue  # switched off in Settings: a refusal, not a provider error
            else:
                log.warning("still with %s refused for its content (%s); not trying another model",
                            model, str(e)[:300])
            # Recorded (status=error) so the provider-error alerts see it.
            route = getattr(image, "last_route", None)
            _log_provider_call(db, project_id=project_id,
                               provider=_pname(image) if image is not None else "image",
                               endpoint=endpoint,
                               request_summary={"model": model, "reference": with_refs, **(summary or {}),
                                                **({"edit_model": route.model.selector} if route else {})},
                               response_summary={"error": str(e)[:500], **({"refused": True} if refused else {})},
                               status="error")
            if refused:
                # Refused for its content (a safety pause, a vendor's
                # moderation): no other model gets it either.
                raise
            continue
        route = getattr(image, "last_route", None)
        _log_provider_call(db, project_id=project_id, provider=_pname(image), endpoint=endpoint,
                           request_summary={"model": model, "reference": with_refs, **(summary or {}),
                                            **({"edit_model": route.model.selector} if route else {})},
                           response_summary={"bytes": len(png)})
        return png, model
    raise last or RuntimeError("no image model configured for scene stills")


def generate_preview(db: Session, preset_id: str) -> Path:
    """Generate (or regenerate) a preset's preview still with the scene-still
    model (see still_model_chain) and cache it."""
    preset = _PRESET_BY_ID.get(preset_id)
    if preset is None or not preset.prompt:
        raise ValueError(f"preset {preset_id!r} has no prompt")
    cfg = AmbientConfig(scene_preset=preset_id)
    png, _ = generate_still(db, cfg, prompt=still_prompt(cfg), aspect_ratio="16:9",
                            endpoint="image.generate(preview)", summary={"preset": preset_id})
    out = preview_path(preset_id)
    out.write_bytes(png)
    out.with_suffix(".prompt").write_text(_preview_fingerprint(preset_id))
    return out


def presets() -> AmbientPresetsOut:
    scenes = []
    for p in SCENE_PRESETS:
        path = preview_path(p.id)
        url = (f"/api/ambient/presets/{p.id}/preview?v={int(path.stat().st_mtime)}"
               if preview_is_current(p.id) else None)
        scenes.append(p.model_copy(update={"preview_url": url}))
    return AmbientPresetsOut(
        scenes=scenes,
        music_moods=MUSIC_MOODS,
        sounds=SOUND_PRESETS,
        auto_sound_by_scene=dict(_AUTO_SOUND_BY_SCENE),
        auto_sound_by_weather=dict(_AUTO_SOUND_BY_WEATHER),
        looks=[OptionOut(id=k, label=v[0]) for k, v in LOOKS.items()],
        times_of_day=[OptionOut(id=k, label=v[0]) for k, v in TIMES_OF_DAY.items()],
        weathers=[OptionOut(id=k, label=v[0]) for k, v in WEATHERS.items()],
        loop_options=list(LOOP_OPTIONS),
        total_options=list(TOTAL_OPTIONS),
        aspect_options=["16:9", "9:16", "1:1"],
        still_models=still_model_choices(),
        video_models=video_model_choices(),
        default_still_model=still_model_chain(AmbientConfig())[0] if still_model_chain(AmbientConfig()) else "",
        default_video_model=_active_model("video"),
        default_still_off=bool(still_model_chain(AmbientConfig())) and all(
            _switched_off("image", m) for m in still_model_chain(AmbientConfig())),
        default_video_off=_switched_off("video", _active_model("video")),
    )


# ---------- scene picture ----------

PICTURE_MAX_SIDE = 3840  # keeps 4K output sharp; larger uploads are scaled down
PICTURE_MIN_SIDE = 480


class PictureError(ValueError):
    """Not a usable picture (bad type, too small, unreadable)."""


class PictureTooLarge(PictureError):
    """The picture is over the size/pixel limit (an upload answers 413)."""


def picture_path(project: models.VideoProject) -> Path:
    return storage.render_subdir(project.id) / "picture.png"


def has_picture(project: models.VideoProject, cfg: Optional[AmbientConfig] = None) -> bool:
    cfg = cfg or _config_of(project)
    return bool(cfg.picture_origin) and picture_path(project).exists()


def _crop_to_aspect(raw: bytes, aspect: str) -> bytes:
    """Center-crop to the scene's aspect and cap the size; PNG out."""
    import io

    from PIL import Image, ImageOps, UnidentifiedImageError

    # storage registers the HEIC/HEIF opener (iPhone photos) and guards
    # against decompression bombs from the header, before any decode.
    try:
        img = storage.open_image(raw)
    except storage.UploadTooLarge as e:
        raise PictureTooLarge(str(e)) from e
    except storage.UploadError as e:
        raise PictureError("This file can't be read as a picture. Try another one.") from e
    try:
        if img.format in ("JPEG", "MPO"):
            img.draft("RGB", (storage.MAX_IMAGE_SIDE, storage.MAX_IMAGE_SIDE))
        img = ImageOps.exif_transpose(img).convert("RGB")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as e:
        raise PictureError("This file can't be read as a picture. Try another one.") from e
    # Crop first, then cap the size (below): a panorama's centered crop keeps
    # its full height instead of being shrunk with the whole frame.
    if min(img.size) < PICTURE_MIN_SIDE:
        raise PictureError(f"This picture is too small ({img.size[0]}×{img.size[1]}). "
                           f"Use one that is at least {PICTURE_MIN_SIDE} pixels on its shorter side.")
    tw, th = _dims_for_aspect(aspect)
    target = tw / th
    w, h = img.size
    if w / h > target:  # too wide: trim the sides
        nw = round(h * target)
        img = img.crop(((w - nw) // 2, 0, (w - nw) // 2 + nw, h))
    elif w / h < target:  # too tall: trim top and bottom
        nh = round(w / target)
        img = img.crop((0, (h - nh) // 2, w, (h - nh) // 2 + nh))
    if max(img.size) > PICTURE_MAX_SIDE:
        img.thumbnail((PICTURE_MAX_SIDE, PICTURE_MAX_SIDE), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def _reset_clips(project: models.VideoProject) -> None:
    """Mark the loop clip and every variation's clip as needing a regenerate."""
    for shot in project.shots:
        if shot.shot_type in (LOOP_SHOT_TYPE, VARIANT_SHOT_TYPE):
            shot.status, shot.clip_path, shot.error = "pending", "", ""


class LoopDiscard(Exception):
    """The change would discard loop clips that are already made, and the
    request didn't say to (the API answers 409; discard_loop=true goes ahead)."""


def _has_loop_work(project: models.VideoProject) -> bool:
    """Loop clips, or the kept clips of a loop that failed part-way."""
    return (any(s.clip_path for s in project.shots if s.shot_type in (LOOP_SHOT_TYPE, VARIANT_SHOT_TYPE))
            or bool((project.ambient_config_json or {}).get(_CHAIN_KEY)))


def _kept_segments(project: models.VideoProject) -> list[models.VideoShot]:
    """Finished clips of a chain that failed part-way."""
    chain = (project.ambient_config_json or {}).get(_CHAIN_KEY) or {}
    if not chain.get("failed"):
        return []
    ids = set(chain.get("segment_ids") or [])
    return [s for s in project.shots if s.id in ids and _segment_done(s)]


def _segment_done(seg: Optional[models.VideoShot]) -> bool:
    return bool(seg is not None and seg.status == "completed" and seg.clip_path and Path(seg.clip_path).exists())


def loop_at_stake(db: Session, project: models.VideoProject) -> Optional[LoopAtStakeOut]:
    """The loop clips a new picture or a clip setting would discard, with
    about what they cost: the scene's video and image spend since its loop
    was started when the ledger has any, else the rate-card estimate of the
    part that's made (nothing on a mock provider)."""
    made = [s for s in project.shots if s.shot_type in (LOOP_SHOT_TYPE, VARIANT_SHOT_TYPE) and s.clip_path]
    kept = _kept_segments(project)
    if not made and not kept:
        return None
    cfg = _config_of(project)
    partial = _loop_shot(project) is None or _loop_shot(project).status != "completed"
    started = (project.ambient_config_json or {}).get(_STARTED_KEY)
    try:
        q = db.query(models.SpendEntry).filter(models.SpendEntry.project_id == project.id,
                                               models.SpendEntry.kind.in_(("video", "image")))
        if started:
            q = q.filter(models.SpendEntry.created_at >= datetime.fromisoformat(started))
        spent = sum(e.cost_usd or 0.0 for e in q.all())
    except Exception as e:  # noqa: BLE001 — the estimate still answers
        log.warning("couldn't read what scene %s's loop cost (%s)", project.id, str(e)[:200])
        spent = 0.0
    if spent > 0:
        return LoopAtStakeOut(cost=round(spent, 2), from_ledger=True, partial=partial)
    plan = plan_loop(cfg)
    if provider_label("image" if plan.strategy == "drift" else "video", plan.model) == "mock":
        return LoopAtStakeOut(cost=0.0, from_ledger=False, partial=partial)
    whole = sum(ln["cost"] for ln in estimate_ambient_cost(cfg, plan)["lines"] if ln["unit"] in ("sec", "image"))
    n, k = max(1, len(plan.segments)), max(1, plan.variants)
    share = min(1.0, (len(made) * n + len(kept)) / (n * k))
    return LoopAtStakeOut(cost=round(whole * share, 2), from_ledger=False, partial=partial)


def discard_message(stake: LoopAtStakeOut) -> str:
    what = "the clips already made for this loop" if stake.partial else "the loop already made for this scene"
    cost = f"about ${stake.cost:.2f} to make" if stake.cost >= 0.005 else "it cost nothing to make"
    return f"This would discard {what} ({cost}). Confirm to go ahead."


def _check_discard(db: Session, project: models.VideoProject, allowed: bool) -> None:
    """Refuse, with nothing changed, a change that would discard made loop
    clips unless the request allowed it."""
    if allowed:
        return
    stake = loop_at_stake(db, project)
    if stake is not None:
        db.rollback()
        raise LoopDiscard(discard_message(stake))


def _drop_loop_work(project: models.VideoProject) -> None:
    """The loop needs regenerating: blank its clips and what was kept of a
    failed chain."""
    _reset_clips(project)
    _set_state(project, _GENERATED_KEY, None)
    _set_state(project, _CHAIN_KEY, None)
    _set_state(project, _LOOP_POINT_KEY, None)


def _invalidate_loop(project: models.VideoProject) -> None:
    """The loop clip was made from a different image: it needs regenerating."""
    if _has_loop_work(project):
        _drop_loop_work(project)
    _set_state(project, _GENERATED_KEY, None)


# Whose Cast picture the scene's own picture is, recorded when it is set:
# {"avatar_id": id, "asset_id": the card picture it is a copy of}, or
# {"avatar_id": None} for any other picture.
_PICTURE_CAST_KEY = "_picture_cast"


def set_picture(db: Session, project: models.VideoProject, raw: bytes, origin: str, *,
                discard_loop: bool = False, cast_avatar: Optional[int] = None,
                cast_asset: Optional[int] = None, source_job: Optional[int] = None,
                words: str = "") -> models.VideoProject:
    """`cast_avatar`: the picture is this Cast character's (picture_from),
    a copy of their card picture `cast_asset` (None when that isn't known).
    `source_job`: the Studio result it is a copy of (None: it has none).
    `words`: the prompt a picture the scene made itself was made from."""
    png = _crop_to_aspect(raw, project.aspect_ratio)
    _check_discard(db, project, discard_loop)
    picture_path(project).write_bytes(png)
    _invalidate_loop(project)
    _set_state(project, "picture_origin", origin)
    _set_state(project, _PICTURE_CAST_KEY, {"avatar_id": cast_avatar, "asset_id": cast_asset,
                                                "job_id": source_job, "words": words})
    db.commit()
    db.refresh(project)
    return project


# What /new stores as the description of a picture scene with none.
PICTURE_PLACEHOLDER_PROMPT = "the scene in the given image"


def clear_picture(db: Session, project: models.VideoProject, *, discard_loop: bool = False) -> models.VideoProject:
    had = bool(_config_of(project).picture_origin)
    if had:
        _check_discard(db, project, discard_loop)
    picture_path(project).unlink(missing_ok=True)
    if had:
        _invalidate_loop(project)
    _set_state(project, "picture_origin", "")
    _set_state(project, _PICTURE_CAST_KEY, None)
    if _config_of(project).scene_prompt.strip().lower() == PICTURE_PLACEHOLDER_PROMPT:
        # /new's stand-in for "no description": it describes nothing once
        # the picture is gone.
        _set_state(project, "scene_prompt", "")
    db.commit()
    db.refresh(project)
    return project


def _picture_source(db: Session, project: models.VideoProject) -> tuple[Union[int, str, None], bool]:
    """(what is behind the scene's own picture: the Studio result it is a
    copy of, also once that is deleted; or the words the scene made it
    from, when its description says something else now; or None; whether
    that is known). It counts with every prompt sent with the picture
    (picture_change.check_request)."""
    cfg = _config_of(project)
    origin = cfg.picture_origin
    rec = (project.ambient_config_json or {}).get(_PICTURE_CAST_KEY)
    rec = rec if isinstance(rec, dict) else {}
    if origin == "generated":
        words = rec.get("words")
        if not words:
            return None, False  # made before they were kept
        return (None if words == picture_prompt(cfg) else words), True
    if origin not in ("asset", "studio"):
        return None, True  # no picture, or an upload
    if "job_id" in rec:
        return rec["job_id"], True
    # Chosen before this was recorded: a Cast picture that is still there says.
    asset = db.get(models.Asset, rec["asset_id"]) if origin == "asset" and isinstance(rec.get("asset_id"), int) else None
    return (asset.generation_job_id, True) if asset is not None else (None, False)


def _with_picture(db: Session, project: models.VideoProject, prompt: str) -> Optional[SimpleNamespace]:
    """`prompt` as a request that starts from the scene's picture, as
    picture_change reads one; None when there are no words behind it."""
    behind, _ = _picture_source(db, project)
    if not behind:
        return None
    if isinstance(behind, str):
        return SimpleNamespace(prompt=prompt, picture_words=behind)
    return SimpleNamespace(prompt=prompt, first_frame_job_id=behind)


def check_with_picture(db: Session, project: models.VideoProject, prompt: str, negative: str, kind: str) -> None:
    """The safety check of a prompt sent with the scene's own picture (or a
    frame or still made from it), read with the words that picture was made
    from, as for a Studio clip. Raises UnsafeScriptError."""
    from .picture_change import check_request

    row = _with_picture(db, project, prompt)
    if row is not None:
        check_request(db, row, negative, kind=kind)


def _picture_mark(db: Session, project: models.VideoProject, prompt: str = "", negative: str = "") -> dict:
    """How the content filter sees the scene's own picture and every frame
    and still made from it, sent with `prompt`: with the filter on when the
    words behind the picture, with these, name a minor or aren't all known
    (picture_change.filter_on); else as that Cast character's picture when
    it is one (`cast_picture`; `adult_ok` when the character is ticked
    "adult content allowed", read now so a tick or untick since applies),
    else as a scene picture. Sent as a scene or a frame either way."""
    from .picture_change import filter_on

    row = _with_picture(db, project, prompt)
    if not _picture_source(db, project)[1] or (row is not None and filter_on(db, row, negative)):
        return {"cast_picture": True, "adult_ok": False}
    rec = (project.ambient_config_json or {}).get(_PICTURE_CAST_KEY)
    if not isinstance(rec, dict) or rec.get("avatar_id") is None:
        return {"cast_picture": False, "adult_ok": False}
    from .content_mode import adult_ok_avatars
    from .pipeline import avatar_adult_ok

    # Only a copy of a card picture the tick covers (recorded since the
    # tick began to cover pictures one by one; an older record keeps the
    # filter: choose the picture again).
    asset_id = rec.get("asset_id")
    return {"cast_picture": True, "adult_ok": avatar_adult_ok(
        int(rec["avatar_id"]), int(asset_id) if isinstance(asset_id, int) else None, adult_ok_avatars())}


def still_prompt(cfg: AmbientConfig) -> str:
    """Prompt for the scene's still. Photoreal is written as a photograph
    (scene, then its light, then the camera, then what real photos look
    like); other looks are the scene, its light and the style."""
    rw = active_rewrite(cfg)
    base = _sentence(rw.scene if rw else _scene_text(cfg))
    light = _light_with_rewrite(cfg, rw)
    if cfg.look == "photoreal":
        if rw:
            camera = _sentence(rw.camera)
        else:
            camera = "" if cfg.scene_prompt.strip() else PRESET_CAMERA.get(cfg.scene_preset, "")
        parts = ["A real, unedited photograph.", base, light, camera, PHOTO_STILL,
                 "No people, no text, no watermark."]
    else:
        parts = [base, light, f"Wide establishing shot, {look_phrase(cfg)}.", "No people, no text."]
    return " ".join(x for x in parts if x)


def picture_prompt(cfg: AmbientConfig) -> str:
    """Prompt for the scene's picture. The picture becomes the first frame
    of the first variation, so it is made in that variation's light (day to
    night starts at golden hour, midday or dawn, not the preset's light)."""
    return still_prompt(variant_config(cfg, 0))


def generate_picture(db: Session, project: models.VideoProject, *,
                     discard_loop: bool = False) -> models.VideoProject:
    """Generate the scene's picture now (one image call), so it can be
    previewed and regenerated before any video is made. Spend (the image
    and any description rewrite) is attributed to the scene."""
    from . import spend

    _check_discard(db, project, discard_loop)  # before the paid call
    with spend.scope(project_id=project.id):
        return _generate_picture(db, project, discard_loop=discard_loop)


def _generate_picture(db: Session, project: models.VideoProject, *, discard_loop: bool) -> models.VideoProject:
    cfg = _with_current_rewrite(db, project, _config_of(project))
    # Same model choice as the loop path (still_model_chain), so the picture
    # previewed here is what the scene would have made anyway.
    png, _ = generate_still(db, cfg, prompt=picture_prompt(cfg), aspect_ratio=project.aspect_ratio,
                            project_id=project.id, endpoint="image.generate(picture)")
    return set_picture(db, project, png, "generated", discard_loop=discard_loop, words=picture_prompt(cfg))


def picture_from(db: Session, project: models.VideoProject, *, asset_id: Optional[int] = None,
                 studio_job_id: Optional[int] = None, discard_loop: bool = False) -> models.VideoProject:
    """A Cast character's picture (or a cutout or upscale of one, or a
    saved frame of a clip made from one: pipeline.studio_cast_source) is
    recorded as theirs, so the loop made from it keeps their content
    filter unless they're ticked "adult content allowed"."""
    from .pipeline import cast_avatar_of, studio_cast_source

    if asset_id is not None:
        asset = db.get(models.Asset, asset_id)
        if asset is None or not asset.file_path or not Path(asset.file_path).exists():
            raise LookupError("asset not found")
        cast = cast_avatar_of(asset)
        return set_picture(db, project, Path(asset.file_path).read_bytes(), "asset", discard_loop=discard_loop,
                           cast_avatar=cast, cast_asset=asset.id if cast is not None else None,
                           source_job=asset.generation_job_id)
    if studio_job_id is not None:
        job = db.get(models.AssetGenerationJob, studio_job_id)
        if (job is None or job.output_kind != "image" or job.status not in ("completed", "saved")
                or not job.result_path or not Path(job.result_path).exists()):
            raise LookupError("studio image not found")
        cast, source = studio_cast_source(db, job)
        return set_picture(db, project, Path(job.result_path).read_bytes(), "studio",
                           discard_loop=discard_loop, cast_avatar=cast, cast_asset=source, source_job=job.id)
    raise PictureError("give asset_id or studio_job_id")


# ---------- prompt resolution ----------


def resolve_scene_prompt(cfg: AmbientConfig) -> str:
    """User text wins; otherwise the preset's prompt. Always append the loop
    directives — they're what keep a generative video model from panning,
    cutting, or putting a person in the frame."""
    if cfg.picture_origin and cfg.source == "video":
        # The clip starts from the scene's own picture: animate that image as
        # it is rather than describing the preset or restyling it. Light and
        # weather still guide the motion (falling snow, drifting fog).
        what = cfg.scene_prompt.strip() or "the scene in the given image"
        extras = light_phrase(cfg, preset_light=False)
        return (f"Bring the given image to life exactly as it is: {_sentence(what)}"
                + (f" {extras}" if extras else "")
                + " Keep its composition, colors and art style unchanged." + _LOOP_DIRECTIVES)
    base = _scene_text(cfg)
    if not base:
        raise ValueError("scene_prompt is empty and the preset has no default prompt")
    if cfg.source == "image_drift":
        return still_prompt(cfg)
    rw = active_rewrite(cfg)
    light = _light_with_rewrite(cfg, rw)
    if cfg.look == "photoreal":
        parts = ["Real, unedited camera footage.", _sentence(rw.scene if rw else base), light, PHOTO_VIDEO]
    else:
        parts = [_sentence(base), light, f"Rendered {look_phrase(cfg)}."]
    return " ".join(x for x in parts if x) + _LOOP_DIRECTIVES


# ---------- less repetition: variations ----------

# Day → night, by how many variations: always ends at night.
DAY_NIGHT_SEQUENCES: dict[int, list[str]] = {
    2: ["golden_hour", "night"],
    3: ["golden_hour", "dusk", "night"],
    4: ["midday", "golden_hour", "dusk", "night"],
    5: ["dawn", "midday", "golden_hour", "dusk", "night"],
}
# Small, different motion for each take, so the takes don't look identical.
_TAKE_HINTS = (
    "",
    " A soft breeze moves through the scene now and then.",
    " Soft clouds drift slowly and the light shifts gently.",
    " A little mist drifts slowly across the scene.",
    " Small details stir gently: leaves, ripples, a slow flicker of light.",
)
# An edit model's instruction for a "same place, other light" still: only
# the light changes. (Blind panels, Nov 2026, 3 presets: a "real long-exposure
# night" wording made Nano Banana's night read as night 9/9 votes against 3/9,
# but changed still water and lost on fidelity; on FLUX.3 Klein it cost
# fidelity with no gain. So edits get this plain wording, and the fallback
# picture model keeps the full still prompt plus _SAME_PLACE.)
_KEEP_PLACE = "Keep exactly the same place, framing and composition, and every object in it."


def same_place_prompt(cfg: AmbientConfig) -> str:
    """The edit instruction for a still made from the scene's first still in
    `cfg`'s light (a Day to night variant): keep the place, change the light."""
    kind = ("It is still a real, unedited photograph." if cfg.look == "photoreal"
            else f"Keep its look unchanged: {look_phrase(cfg)}.")
    return (f"{_KEEP_PLACE} Change only the time of day and its light: {light_phrase(cfg)} "
            f"{kind} No people, no text.")


_SAME_PLACE = (" Exactly the same place, framing and composition as the reference image; "
               "only the time of day and the light change.")


def variant_count(cfg: AmbientConfig) -> int:
    """Loop clips the scene is made of (1 = no variety)."""
    if cfg.variety == "day_night":
        return cfg.variations
    if cfg.variety == "takes" and cfg.source == "video":
        return cfg.variations
    return 1


def variant_config(cfg: AmbientConfig, i: int) -> AmbientConfig:
    """The config variation i is made from (day → night sets its light)."""
    if cfg.variety == "day_night" and variant_count(cfg) > 1:
        return cfg.model_copy(update={"time_of_day": DAY_NIGHT_SEQUENCES[cfg.variations][i]})
    return cfg


def variant_labels(cfg: AmbientConfig) -> list[str]:
    k = variant_count(cfg)
    if k == 1:
        return []
    if cfg.variety == "day_night":
        return [TIMES_OF_DAY[t][0] for t in DAY_NIGHT_SEQUENCES[k]]
    return [f"Take {i + 1}" for i in range(k)]


def variant_prompt(cfg: AmbientConfig, i: int) -> str:
    """Scene prompt for variation i."""
    prompt = resolve_scene_prompt(variant_config(cfg, i))
    if cfg.variety == "takes" and variant_count(cfg) > 1:
        prompt += _TAKE_HINTS[i % len(_TAKE_HINTS)]
    return prompt


def overlay_summary(cfg: AmbientConfig) -> str:
    """e.g. "title+watermark+countdown" ("" when there are none)."""
    parts = [n for n, on in (("title", cfg.overlay_title), ("watermark", cfg.watermark)) if on]
    if cfg.timer != "none":
        parts.append(cfg.timer)
    return "+".join(parts)


def overlay_note(cfg: AmbientConfig) -> Optional[str]:
    if cfg.timer == "none":
        return None
    return ("The timer is drawn on the whole video, so making the full video takes several minutes "
            "longer for each hour. Still free.")


def transition_seconds(cfg: AmbientConfig) -> float:
    """Dissolve between variations: short between takes of the same scene,
    long and gentle when the light changes."""
    return 6.0 if cfg.variety == "day_night" else max(1.0, min(cfg.crossfade_seconds or 2.0, 3.0))


def resolve_music_prompt(cfg: AmbientConfig) -> str:
    if cfg.music_mood == "none":
        return ""
    if cfg.music_prompt.strip():
        return cfg.music_prompt.strip()
    mood = _MOOD_BY_ID.get(cfg.music_mood)
    return mood.prompt if mood else _MOOD_BY_ID["spa"].prompt


def music_bed_seconds(cfg: AmbientConfig) -> float:
    """Length of the music bed. Auto: 45–90 s, longer than the clip so the
    audio and video seams don't line up. An explicit music_bed_seconds
    (e.g. 10 min) repeats far less over an hour."""
    if cfg.music_bed_seconds:
        return float(cfg.music_bed_seconds)
    return float(min(90, max(45, cfg.loop_seconds * 2)))


def music_cap_seconds(model: Optional[str] = None) -> float:
    """Longest track one music call returns, per active model."""
    m = model if model is not None else _active_model("music")
    if "lyria-3-clip" in m:
        return 30.0
    if m.startswith("google/lyria"):
        return 180.0  # "a couple of minutes", prompt-steered
    return 600.0  # ElevenLabs Music: 3 s – 10 min per call (and the mock)


def music_parts(cfg: AmbientConfig, model: Optional[str] = None) -> list[float]:
    """Per-call lengths that crossfade into a bed of music_bed_seconds."""
    total = music_bed_seconds(cfg)
    cap = music_cap_seconds(model)
    if total <= cap:
        return [total]
    n = math.ceil((total - MUSIC_JOIN_CROSSFADE) / (cap - MUSIC_JOIN_CROSSFADE))
    each = (total + MUSIC_JOIN_CROSSFADE * (n - 1)) / n
    return [round(min(cap, each), 1)] * n


def generate_music_bed(db: Session, project: models.VideoProject, cfg: AmbientConfig, prompt: str) -> Path:
    """One call when the bed fits the provider's cap; otherwise several
    tracks in the same mood, crossfaded into one long bed. Spend is
    attributed to the scene."""
    from . import spend

    with spend.scope(project_id=project.id):
        return _generate_music_bed(db, project, cfg, prompt)


def _generate_music_bed(db: Session, project: models.VideoProject, cfg: AmbientConfig, prompt: str) -> Path:
    from ..providers import get_music
    from ..providers.registry import music_part_prompt
    from .pipeline import _log_provider_call, check_audio_prompt, generate_music_for_project

    # Once for every part: the parts add only the app's joining words, which
    # the guarded provider leaves out of its checks (the verdict is cached).
    check_audio_prompt(prompt)
    parts = music_parts(cfg)
    if len(parts) == 1:
        return generate_music_for_project(db, project.id, prompt=prompt, duration_seconds=parts[0])["path"]
    music = get_music()
    out_dir = storage.render_subdir(project.id)
    files: list[Path] = []
    for i, secs in enumerate(parts):
        data = music.generate(prompt=music_part_prompt(prompt, i + 1, len(parts)), duration_seconds=secs)
        ext = (music.output_extension() or "mp3").lstrip(".")
        f = out_dir / f"music_part_{i + 1}.{ext}"
        f.write_bytes(data)
        files.append(f)
        _log_provider_call(
            db, project_id=project.id, provider=music.__class__.__name__, endpoint="music.generate(part)",
            request_summary={"part": i + 1, "of": len(parts), "duration": secs},
            response_summary={"bytes": len(data)},
        )
    for stale in out_dir.glob("music.*"):
        stale.unlink(missing_ok=True)
    bed, _ = join_audio(files, out_dir / "music.m4a", crossfade=MUSIC_JOIN_CROSSFADE)
    for f in files:
        f.unlink(missing_ok=True)
    project.music_upload_path = str(bed)
    db.commit()
    return bed


# ---------- loop planning ----------

JOIN_CROSSFADE = 0.5
# The seam blend is sized from the measured join (seam_treatment), never
# from the model's capabilities: a model given the same first and last
# frame often still ends somewhere else (measured: Wan at 1080p).
SEAM_SEAMLESS_BLEND = 0.5  # a hedge against a join that is near-exact
SEAM_SLIGHT_BLEND = 1.5
SEAM_VISIBLE_BLEND = 2.0
_SEAM_RANK = {"seamless": 0, "slight_jump": 1, "visible_jump": 2, "snap": 3}


def _video_model_for(cfg: AmbientConfig) -> str:
    return cfg.model_override or _active_model("video")


def _segments_for(target: int, caps: VideoCapabilities) -> list[int]:
    """Fewest calls that reach `target` seconds: full-length clips at the
    model's max, then one remainder clip snapped up to a supported length.
    e.g. 25s on [5,10] → [10,10,5]; 30s on Veo [4,6,8] → [8,8,8,6]."""
    cap = caps.max_seconds
    if target <= cap:
        return [caps.snap(target)]
    n_full, rem = divmod(target, cap)
    segs = [cap] * n_full
    if rem > 0:
        segs.append(caps.snap(rem))
    return segs


def caps_first_frame(cfg: AmbientConfig) -> bool:
    """Can the scene's video model start a clip from a given image?"""
    return video_capabilities(_video_model_for(cfg)).first_frame


# A plan note that starts with this says how the loop is put together: the
# pages keep it in a closed "Technical details" (components/ambient/shared.tsx,
# HOW_NOTE). Every other note is a warning or a limit and stays in view.
HOW_NOTE = "How it's made: "


def plan_loop(cfg: AmbientConfig, caps: Optional[VideoCapabilities] = None) -> LoopPlanOut:
    """Decide how this scene's loop gets made on the configured model."""
    notes: list[str] = []
    k = variant_count(cfg)
    labels = variant_labels(cfg)
    timer_note = overlay_note(cfg)
    if cfg.variety == "takes" and cfg.source == "image_drift":
        notes.append("Mix of takes needs a video scene; a slow-moving picture has only the one picture. "
                     "Try Day to night instead.")
    if cfg.source == "image_drift":
        loop = float(cfg.loop_seconds)
        repeats = max(1, math.ceil(cfg.total_seconds / loop))
        notes.insert(0, HOW_NOTE + ("One picture that slowly zooms in and back out. No video model is needed."
                                    if k == 1 else f"{k} pictures ({', '.join(labels)}) that slowly zoom in and "
                                    "back out, each fading into the next."))
        return LoopPlanOut(
            model=(still_model_chain(cfg) or [""])[0],
            max_clip_seconds=cfg.loop_seconds, caps_known=True, supports_last_frame=False,
            strategy="drift", segments=[cfg.loop_seconds], anchored=False, closed=True,
            join_crossfade=0.0, seam_crossfade=0.0, loop_seconds=loop, unit_seconds=loop,
            repeats=repeats, provider_calls=k, notes=notes + ([timer_note] if timer_note else []),
            variants=k, variant_labels=labels, repeat_every_seconds=loop,
        )

    model = _video_model_for(cfg)
    caps = caps or video_capabilities(model)
    if not caps.known:
        notes.append(
            "Couldn't check how long this video model's clips can be, so this assumes up to "
            f"{caps.max_seconds} seconds."
        )
    if cfg.picture_origin and cfg.source == "video" and not caps.first_frame and not caps.needs_reference:
        notes.append("This video model can't start from a picture, so your picture isn't used "
                     "for the video. Choose another video model, or use a slow-moving picture.")
    # First + last frame only models can't make the open middle clips of a chain.
    chain_ok = cfg.chain_segments and caps.first_frame and not caps.both_frames_only
    if cfg.loop_seconds > caps.max_seconds and cfg.chain_segments and not caps.first_frame:
        notes.append("This video model can't carry on from another clip, so the loop is one clip of "
                     f"up to {caps.max_seconds} seconds.")
    elif cfg.loop_seconds > caps.max_seconds and cfg.chain_segments and caps.both_frames_only:
        notes.append("This video model can't carry on from another clip, so the loop is one clip of "
                     f"up to {caps.max_seconds} seconds.")
    if chain_ok:
        segments = _segments_for(cfg.loop_seconds, caps)
    else:
        segments = [caps.snap(min(cfg.loop_seconds, caps.max_seconds))]
        if cfg.loop_seconds > caps.max_seconds and cfg.chain_segments is False:
            notes.append(f"One clip only: the picture repeats about every {segments[0]} seconds.")

    anchored = caps.first_frame and caps.last_frame
    closed = anchored
    n = len(segments)
    join_cf = JOIN_CROSSFADE if n > 1 else 0.0
    # Until the clip is measured, the render would use the scene's setting.
    seam_cf = cfg.crossfade_seconds
    raw = sum(segments) - join_cf * (n - 1)
    loop = raw * cfg.slow_factor
    unit = max(1.0, loop - seam_cf)
    if n > 1:
        notes.append(f"{HOW_NOTE}{n} clips of up to {caps.max_seconds} seconds; each starts where the one before ends.")
    if closed:
        notes.append(f"{HOW_NOTE}The loop starts and ends on the same picture. How well it repeats is measured once "
                     "it is made, and the smoothing is set to match.")
    elif n >= 1:
        notes.append(f"{HOW_NOTE}The end is blended into the start over {seam_cf:g} seconds, to hide where it repeats.")
    # With variations, a first-frame-only model still gets a shared start
    # still, so the takes / times of day show the same view. A model that
    # can't work from text alone always gets one: as its first frame, or
    # (reference models) as its reference picture.
    first_still = (anchored or (caps.first_frame and (bool(cfg.picture_origin) or k > 1 or caps.needs_first_frame))
                   or caps.needs_reference)
    anchor_calls = 1 if (anchored or (first_still and (k > 1 or not cfg.picture_origin))) else 0
    if caps.needs_reference:
        notes.append(("Your picture" if cfg.picture_origin else "A picture of the scene") + " only guides this video "
                     "model: the video will be like it, but won't start exactly on it.")
    elif caps.needs_first_frame and not anchored and not cfg.picture_origin:
        notes.append("This video model needs a starting picture, so one is made first.")
    repeat_every = unit
    if k > 1 and cfg.variety == "takes":
        repeat_every = unit * k
        notes.append(f"{HOW_NOTE}{k} takes of the scene, played in turn: the picture repeats about every "
                     f"{_fmt_duration(int(repeat_every))} instead of every {unit:.0f}s.")
    elif k > 1:
        anchor_calls = k if first_still else 0
        notes.append(f"{HOW_NOTE}Day to night: {' → '.join(labels)}, about "
                     f"{_fmt_duration(int(cfg.total_seconds / k))} each, slowly fading from one to the next.")
    return LoopPlanOut(
        model=model,
        max_clip_seconds=caps.max_seconds,
        caps_known=caps.known,
        supports_last_frame=caps.last_frame,
        strategy="chain" if n > 1 else "single",
        segments=segments,
        anchored=anchored,
        closed=closed,
        join_crossfade=join_cf,
        seam_crossfade=seam_cf,
        loop_seconds=round(loop, 2),
        unit_seconds=round(unit, 2),
        repeats=max(1, math.ceil(cfg.total_seconds / unit)),
        provider_calls=n * k + anchor_calls,
        notes=notes + ([timer_note] if timer_note else []),
        variants=k,
        variant_labels=labels,
        repeat_every_seconds=round(repeat_every, 2),
        first_frame_still=first_still,
        picture_usable=caps.first_frame or caps.needs_reference,
    )


# ---------- cost ----------


def estimate_ambient_cost(cfg: AmbientConfig, plan: Optional[LoopPlanOut] = None) -> dict:
    s = get_settings()
    plan = plan or plan_loop(cfg)
    lines: list[dict] = []
    own = bool(cfg.picture_origin)  # the scene's own picture: no image call at loop time
    k = plan.variants
    # Day to night needs its own still for each time of day after the first.
    more_stills = k - 1 if cfg.variety == "day_night" else 0
    if plan.strategy == "drift":
        lines.append({
            "item": "Your picture" if own else "Scene picture",
            "qty": 1, "unit": "image",
            "unit_cost": 0.0 if own else still_cost(cfg),
            "cost": 0.0 if own else round(still_cost(cfg), 4),
        })
        if more_stills:
            lines.append({
                "item": f"Pictures for {', '.join(plan.variant_labels[1:])}",
                "qty": more_stills, "unit": "image", "unit_cost": reference_still_cost(cfg),
                "cost": round(reference_still_cost(cfg) * more_stills, 4),
            })
    else:
        if own:
            lines.append({
                "item": "Your picture" + (" (the loop starts and ends on it)" if plan.anchored else ""),
                "qty": 1, "unit": "image", "unit_cost": 0.0, "cost": 0.0,
            })
        elif plan.anchored or plan.first_frame_still:
            lines.append({
                "item": "Scene picture (the loop starts and ends on it)" if plan.anchored
                        else "Scene picture (shared by every clip)" if cfg.variety == "takes" and k > 1 else "Scene picture (to start from)",
                "qty": 1, "unit": "image",
                "unit_cost": still_cost(cfg),
                "cost": round(still_cost(cfg), 4),
            })
        if more_stills and plan.first_frame_still:
            lines.append({
                "item": f"Pictures for {', '.join(plan.variant_labels[1:])}",
                "qty": more_stills, "unit": "image", "unit_cost": reference_still_cost(cfg),
                "cost": round(reference_still_cost(cfg) * more_stills, 4),
            })
        secs = float(sum(plan.segments))
        n = len(plan.segments)
        label = (
            f"Loop ({plan.segments[0]} seconds of video)" if n == 1
            else f"Loop ({n} clips, {secs:.0f} seconds of video)"
        )
        if k > 1:
            label += f" × {k} variations"
            secs *= k
        lines.append({
            "item": label,
            "qty": secs, "unit": "sec",
            "unit_cost": _video_rate(plan.model),
            "cost": round(secs * _video_rate(plan.model), 4),
        })
    if cfg.music_mood != "none":
        parts = music_parts(cfg)
        lines.append({
            "item": f"Music ({_fmt_duration(int(music_bed_seconds(cfg)))}"
                    + (f", made in {len(parts)} parts)" if len(parts) > 1 else ")"),
            "qty": len(parts), "unit": "track",
            "unit_cost": s.cost_music_per_generation,
            "cost": round(s.cost_music_per_generation * len(parts), 4),
        })
    if resolve_sound_prompt(cfg):
        lines.append({
            "item": "Nature sound (30 seconds, repeated)",
            "qty": 1, "unit": "sound",
            "unit_cost": s.cost_sound_per_generation,
            "cost": round(s.cost_sound_per_generation, 4),
        })
    lines.append({
        "item": f"Making the full {_fmt_duration(cfg.total_seconds)} video",
        "qty": plan.repeats, "unit": "repeat",
        "unit_cost": 0.0,
        "cost": 0.0,
    })
    total = round(sum(line["cost"] for line in lines), 4)
    # Picture first: what the picture alone costs, and what generating then
    # costs with that picture as the scene's own.
    after_picture = total if own else estimate_ambient_cost(
        cfg.model_copy(update={"picture_origin": "generated"}))["total"]
    return {
        "currency": "USD",
        "total": total,
        "picture_cost": 0.0 if own else round(still_cost(cfg), 4),
        "after_picture_total": after_picture,
        "lines": lines,
        "is_estimate": True,
        "note": "Only the picture, the loop, the music and the nature sound cost money. Making the "
                "full-length video is free, however long it is.",
        "plan": plan.model_dump(),
    }


def _fmt_duration(seconds: int) -> str:
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    if h and m:
        return f"{h}h {m:02d}m"
    if h:
        return f"{h}h"
    if m and s:
        return f"{m}m {s:02d}s"
    if m:
        return f"{m}m"
    return f"{s}s"


# ---------- CRUD ----------


def _config_of(project: models.VideoProject) -> AmbientConfig:
    return AmbientConfig.model_validate(project.ambient_config_json or {})


def _loop_shot(project: models.VideoProject) -> Optional[models.VideoShot]:
    for s in project.shots:
        if s.shot_type == LOOP_SHOT_TYPE:
            return s
    return None


def _ensure_loop_shot(db: Session, project: models.VideoProject, cfg: AmbientConfig) -> models.VideoShot:
    shot = _loop_shot(project)
    if shot is None:
        shot = models.VideoShot(
            project_id=project.id,
            shot_order=0,
            shot_type=LOOP_SHOT_TYPE,
            reference_strategy="input_references",
            status="pending",
        )
        db.add(shot)
    _shape_clip_shot(shot, cfg, 0)
    db.flush()
    _ensure_variant_shots(db, project, cfg)
    return shot


_NEGATIVE = "people, faces, text, watermark, camera shake, fast motion, cuts, flicker"


def _shape_clip_shot(shot: models.VideoShot, cfg: AmbientConfig, i: int) -> None:
    shot.prompt = variant_prompt(cfg, i)
    shot.negative_prompt = _NEGATIVE
    shot.duration_seconds = float(cfg.loop_seconds)
    shot.model_override = cfg.model_override or ""
    shot.camera_direction = "locked-off, static"


def _variant_shots(project: models.VideoProject) -> list[models.VideoShot]:
    return sorted((s for s in project.shots if s.shot_type == VARIANT_SHOT_TYPE),
                  key=lambda s: s.shot_order)


def _ensure_variant_shots(db: Session, project: models.VideoProject,
                          cfg: AmbientConfig) -> list[models.VideoShot]:
    """Exactly variant_count - 1 variation shots (orders 101..), shaped for cfg."""
    want = variant_count(cfg) - 1
    have = _variant_shots(project)
    if len(have) > want:
        for extra in have[want:]:
            db.delete(extra)
        db.flush()
        db.expire(project, ["shots"])
        have = have[:want]
    for i in range(len(have), want):
        sh = models.VideoShot(project_id=project.id, shot_order=101 + i, shot_type=VARIANT_SHOT_TYPE,
                              status="pending", reference_strategy="input_references")
        db.add(sh)
        have.append(sh)
    for i, sh in enumerate(have, start=1):
        _shape_clip_shot(sh, cfg, i)
    db.flush()
    return have


def clip_version(shot: Optional[models.VideoShot]) -> str:
    """Changes whenever the loop clip file is replaced: its mtime in ns."""
    if shot is None or not shot.clip_path:
        return ""
    try:
        return str(Path(shot.clip_path).stat().st_mtime_ns)
    except OSError:
        return ""


# How long a "generating" scene must have shown no activity (no write to the
# scene, no clip job moving) before it can count as stuck: covers the moment
# between the claim and storing its queue entry, and a clip job handing over
# to the next step.
STUCK_GRACE = timedelta(minutes=3)
_DONE_RENDER = ("completed", "failed", "cancelled", "expired")


def is_stuck(db: Session, project: models.VideoProject, *, now: Optional[datetime] = None) -> bool:
    """A scene left "generating" with nothing making it: no live render, no
    clip still being made, and its queue entry gone. Only where the project
    cancel can then free it (the page's Reset), so it follows that cancel:
    - a claim no job has taken yet (token still set): its entry is gone;
    - a claim a job took (token consumed): its RQ entry is gone and no loop
      chain is under way. A chain between clips, or making the finished
      loop's music and sound, has nothing queued or in flight but is still
      working; an inline or background run always reads as gone. Both are
      left to the sweeper's time limit.
    Never while Redis doesn't answer ("unknown")."""
    if project.status != "generating":
        return False
    from ..workers.queue import queue_entry_state
    from . import video_jobs
    from .pipeline import HOOK_CLAIM

    token = project.claim_token or ""
    if token.startswith(HOOK_CLAIM):
        return False  # the hook lab's "Make videos": stopped there, not here
    qid = (project.queue_job_id or "").strip()
    if not token:
        if not qid or ":" in qid:
            return False
        chain = (project.ambient_config_json or {}).get(_CHAIN_KEY)
        if chain and not chain.get("failed"):
            return False
    R = models.Render
    if db.query(R.id).filter(R.project_id == project.id, R.status.notin_(_DONE_RENDER)).first() is not None:
        return False
    if video_jobs.pending_for(db, project_id=project.id, purposes=("shot", "avatar", "ambient_segment")) > 0:
        return False
    now = now or datetime.utcnow()
    last_job = (db.query(models.VideoJob.updated_at).filter(models.VideoJob.project_id == project.id)
                .order_by(models.VideoJob.updated_at.desc()).limit(1).scalar())
    last = max((t for t in (project.updated_at, last_job) if t is not None), default=None)
    if last is not None and last > now - STUCK_GRACE:
        return False
    return queue_entry_state(qid) == "gone"


def music_cost(cfg: AmbientConfig) -> float:
    """Rate-card price of Generate music: every part of the bed."""
    if cfg.music_mood == "none":
        return 0.0
    return round(get_settings().cost_music_per_generation * len(music_parts(cfg)), 4)


def sound_cost(cfg: AmbientConfig) -> float:
    """Rate-card price of Generate sound (0 when the scene has no sound bed)."""
    return round(get_settings().cost_sound_per_generation, 4) if resolve_sound_prompt(cfg) else 0.0


def to_out(db: Session, project: models.VideoProject) -> AmbientOut:
    cfg = _config_of(project)
    shot = _loop_shot(project)
    renders = sorted(project.renders, key=lambda r: r.created_at, reverse=True)
    latest = renders[0] if renders else None
    music = Path(project.music_upload_path) if project.music_upload_path else None
    treatment = seam_treatment(project)
    plan = _plan_with_seam(plan_loop(cfg), cfg, treatment)
    if cfg.source == "video" and not loop_point_applies(project):
        plan = plan.model_copy(update={"notes": [
            *plan.notes, HOW_NOTE + "Finding a smoother repeat works for single-clip scenes for now: variations play "
            "their whole clips."]})
    return AmbientOut(
        id=project.id,
        title=project.title,
        status=project.status,
        aspect_ratio=project.aspect_ratio,
        total_seconds=int(project.target_duration_seconds),
        config=cfg,
        loop_status=(shot.status if shot else "pending"),
        loop_error=(shot.error if shot else ""),
        loop_shot=ShotOut.model_validate(shot) if shot else None,
        variant_shots=[ShotOut.model_validate(v) for v in _variant_shots(project)[:variant_count(cfg) - 1]],
        loop_health=loop_health.current(project, shot),
        variant_loop_health=[loop_health.current(project, v)
                             for v in _variant_shots(project)[:variant_count(cfg) - 1]],
        loop_health_outdated=[loop_health.outdated(project, s)
                              for s in [shot, *_variant_shots(project)[:variant_count(cfg) - 1]]],
        seam_treatment=treatment,
        loop_point=loop_point_out(project),
        loop_point_state=loop_point_state(project),
        loop_point_applies=loop_point_applies(project),
        music_ready=bool(music and music.exists()),
        sound_ready=cfg.sound != "none" and sound_path(project).exists(),
        picture_ready=has_picture(project, cfg),
        picture_version=(str(picture_path(project).stat().st_mtime_ns) if has_picture(project, cfg) else ""),
        clip_version=clip_version(shot),
        stuck=is_stuck(db, project),
        repeats=plan.repeats,
        plan=plan,
        generate_cost=generate_cost(project, cfg, plan),
        music_cost=music_cost(cfg),
        sound_cost=sound_cost(cfg),
        sound_resolved=bool(resolve_sound_prompt(cfg)),
        picture_cost=round(still_cost(cfg), 4),
        loop_at_stake=None if project.status == "generating" else loop_at_stake(db, project),
        resume=resume_info(project, cfg),
        latest_render=RenderOut.model_validate(latest) if latest else None,
        render_count=len(renders),
        created_at=project.created_at,
        updated_at=project.updated_at,
    )


def list_scenes(db: Session) -> list[models.VideoProject]:
    return (
        db.query(models.VideoProject)
        .filter(models.VideoProject.mode == AMBIENT_MODE)
        .order_by(models.VideoProject.created_at.desc())
        .all()
    )


def create_scene(db: Session, body: AmbientCreate) -> models.VideoProject:
    from . import spend

    cfg = body.config
    # Validate the prompt resolves before we persist anything (the rewrite
    # below changes its wording, never whether it resolves).
    resolve_scene_prompt(cfg)
    preset = _PRESET_BY_ID.get(cfg.scene_preset)
    title = body.title.strip() or (
        f"{preset.label} — {_fmt_duration(cfg.total_seconds)}" if preset
        else f"Ambient scene — {_fmt_duration(cfg.total_seconds)}"
    )
    project = models.VideoProject(
        title=title,
        original_script="",
        mode=AMBIENT_MODE,
        aspect_ratio=body.aspect_ratio,
        target_duration_seconds=int(cfg.total_seconds),
        cta_text="",
        caption_style="clean_white",
        include_disclosure=False,
        voiceover_source="silent",
        music_volume=float(cfg.music_volume),
        ambient_config_json=cfg.model_dump(),
        status="draft",
    )
    db.add(project)
    db.flush()
    if needs_photo_rewrite(cfg):
        # The rewrite is a paid planner call: made once the scene has an id,
        # so its spend is attributed to the scene. Committed first, so no
        # write transaction is held open over the network call.
        db.commit()
        try:
            with spend.scope(project_id=project.id):
                cfg = ensure_photo_rewrite(cfg)
            project.ambient_config_json = cfg.model_dump()
            _ensure_loop_shot(db, project, cfg)
            db.commit()
        except Exception:
            # The scene is saved already: don't leave a half-made one behind
            # (without the early commit, a failure here saved nothing).
            db.rollback()
            orphan = db.get(models.VideoProject, project.id)
            if orphan is not None:
                db.delete(orphan)
                db.commit()
            raise
    else:
        _ensure_loop_shot(db, project, cfg)
        db.commit()
    db.refresh(project)
    return project


class SceneBusy(Exception):
    """The scene started generating while a save was in progress (the API answers 409)."""


# A different scene/source/length/model needs a new clip. Pure compositing
# knobs (crossfade, fade, volume, total) keep the one that's made.
_CLIP_KEYS = ("scene_preset", "scene_prompt", "source", "loop_seconds",
              "model_override", "chain_segments", "look", "look_strength",
              "time_of_day", "weather", "variety", "variations")


# What only shapes a picture the scene makes itself: a video scene that
# starts from its own picture (and makes no other stills) never uses them.
_PICTURE_ONLY_KEYS = frozenset({"scene_preset", "look", "look_strength"})


def own_picture_video(cfg: AmbientConfig) -> bool:
    """A video scene built from a picture the user brought, with no stills
    of its own to make (Day to night makes its other times of day)."""
    return cfg.source == "video" and cfg.picture_origin in OWN_PICTURE and cfg.variety != "day_night"


def _clip_changed(old: AmbientConfig, cfg: AmbientConfig) -> bool:
    """Whether saving `cfg` over `old` needs a new loop clip."""
    cfg = cfg.model_copy(update={"picture_origin": old.picture_origin})
    # The still model only matters when generating this scene calls it.
    still_changed = old.still_model != cfg.still_model and uses_still_model(cfg)
    # The rewrite changes the prompt only when one applies before or after.
    rewrite_changed = _rewrite_key(old) != _rewrite_key(cfg)
    keys = _CLIP_KEYS
    prompt_changed = False
    if own_picture_video(old) and own_picture_video(cfg):
        # Preset and look don't reach the clip; time of day and weather do
        # (light_phrase), and so does the preset where it says indoors.
        keys = tuple(k for k in _CLIP_KEYS if k not in _PICTURE_ONLY_KEYS)
        prompt_changed = any(variant_prompt(old, i) != variant_prompt(cfg, i) for i in range(variant_count(cfg)))
    return any(getattr(old, k) != getattr(cfg, k) for k in keys) or still_changed or rewrite_changed or prompt_changed


def update_scene(db: Session, project: models.VideoProject, body: AmbientUpdate, *,
                 allow_rewrite: Optional[Callable[[], bool]] = None,
                 discard_loop: bool = False) -> models.VideoProject:
    """Save settings. A change that needs a new clip (see _clip_changed, or
    a new aspect) discards the clips that are made: without `discard_loop`
    it raises LoopDiscard instead and nothing is saved."""
    from . import spend

    cfg: Optional[AmbientConfig] = None
    aspect_changed = body.aspect_ratio is not None and body.aspect_ratio != project.aspect_ratio
    if aspect_changed and _has_loop_work(project):
        _check_discard(db, project, discard_loop)
    if body.config is not None:
        cfg = body.config
        resolve_scene_prompt(cfg)
        old = _config_of(project)
        # Keep a rewrite the page didn't send back (an older page, a partial edit).
        if cfg.photo is None and old.photo is not None:
            cfg = cfg.model_copy(update={"photo": old.photo})
        # Refused before the (paid) rewrite below when that's already clear.
        if _clip_changed(old, cfg) and _has_loop_work(project):
            _check_discard(db, project, discard_loop)
        # Rewrite only when what it depends on changed, so an unrelated save
        # never swaps the prompt the existing clip was made from. This is a
        # network call of up to a minute, so it comes before anything is
        # changed here, and the row is re-read after it.
        if (cfg.scene_prompt.strip() != old.scene_prompt.strip() or cfg.rewrite_prompt != old.rewrite_prompt
                or cfg.look != old.look):
            probe = cfg.model_copy(update={"picture_origin": old.picture_origin})
            if needs_photo_rewrite(probe):
                with spend.scope(project_id=project.id):
                    rewritten = ensure_photo_rewrite(probe, allow=allow_rewrite)
                cfg = cfg.model_copy(update={"photo": rewritten.photo})
                db.expire_all()
    # A generation that started meanwhile (the API checked before the call)
    # owns the scene's state now.
    if project.status == "generating":
        raise SceneBusy("This scene is being made right now. Wait until it's done, or cancel it first.")

    if body.title is not None:
        project.title = body.title.strip()
    if body.aspect_ratio is not None:
        project.aspect_ratio = body.aspect_ratio
    if aspect_changed and _has_loop_work(project):
        # The clip was generated (and drift stills rendered) for the old
        # aspect; reusing it would letterbox it into the new frame.
        _drop_loop_work(project)
    if cfg is not None:
        old = _config_of(project)
        # The picture is set through its own endpoints; a settings save
        # (maybe from a page loaded before the upload) must not clear it.
        cfg = cfg.model_copy(update={"picture_origin": old.picture_origin})
        # Flip the clips back to pending so the UI asks for a regenerate.
        # (Checked again: the rewrite above may be what changed the prompt.)
        if _clip_changed(old, cfg) and _has_loop_work(project):
            _check_discard(db, project, discard_loop)
            _drop_loop_work(project)
        # Internal state (_generated, _chain, ...) isn't part of the config
        # the page sends; keep it.
        data = {k: v for k, v in (project.ambient_config_json or {}).items() if k.startswith("_")}
        data.update(cfg.model_dump())
        project.ambient_config_json = data
        project.target_duration_seconds = int(cfg.total_seconds)
        project.music_volume = float(cfg.music_volume)
        _ensure_loop_shot(db, project, cfg)
    db.commit()
    db.refresh(project)
    return project


# ---------- generation ----------

_GENERATED_KEY = "_generated"  # stored next to the config; not user-editable


def _generated_of(project: models.VideoProject) -> dict:
    return dict((project.ambient_config_json or {}).get(_GENERATED_KEY) or {})


def _save_frame_public(src_png: Path) -> tuple[str, str]:
    """Copy a frame into the public frame store; return (token, url).

    Video providers fetch first/last-frame images by URL, so — exactly like
    cast assets — they're served from a random-token route
    (PUBLIC_BASE_URL must be reachable by the provider)."""
    token = secrets.token_urlsafe(32)
    dst_dir = get_settings().data_path / "ambient_frames"
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / f"{token}.png"
    shutil.copyfile(src_png, dst)
    url = f"{get_settings().public_base_url.rstrip('/')}/api/public-ambient-frames/{token}"
    return token, url


def frame_path_for_token(token: str) -> Optional[Path]:
    if not _TOKEN_RE.fullmatch(token or ""):
        return None
    p = get_settings().data_path / "ambient_frames" / f"{token}.png"
    return p if p.exists() else None


def _segment_shots(db: Session, project: models.VideoProject, n: int) -> list[models.VideoShot]:
    """Exactly n fresh segment shots (orders 1..n); stale ones are removed."""
    for s in list(project.shots):
        if s.shot_type == SEGMENT_SHOT_TYPE:
            db.delete(s)
    db.flush()
    out = []
    for i in range(n):
        sh = models.VideoShot(
            project_id=project.id, shot_order=i + 1, shot_type=SEGMENT_SHOT_TYPE,
            status="pending", reference_strategy="input_references",
        )
        db.add(sh)
        out.append(sh)
    db.flush()
    return out


# What every segment after the first adds to the clip prompt.
_CONTINUE = " Continue the exact same shot from the given first frame, same lighting."


def fail_unmade_clips(db: Session, project: models.VideoProject) -> None:
    """After a scene left "generating" is released (Reset, or the sweeper):
    its loop and variation shots still marked submitted or polling have
    nothing making them (a worker killed mid-step), so they read failed
    and the page offers Generate again. Not while a clip job is pending.
    The caller commits."""
    if project.mode != AMBIENT_MODE:
        return
    from . import video_jobs

    if video_jobs.pending_for(db, project_id=project.id, purposes=("shot", "avatar", "ambient_segment")) != 0:
        return
    (db.query(models.VideoShot)
     .filter(models.VideoShot.project_id == project.id, models.VideoShot.status.in_(("submitted", "polling")))
     .update({"status": "failed", "error": "Stopped before the clip was made. Make the loop again."},
             synchronize_session=False))


def clip_shots(project: models.VideoProject) -> list[models.VideoShot]:
    """The loop shot and the variation shots, in variation order: the clip
    prompts each variation is made from."""
    loop = _loop_shot(project)
    return [s for s in [loop, *_variant_shots(project)] if s is not None]


def checked_prompts(project: models.VideoProject, cfg: AmbientConfig, plan: LoopPlanOut,
                    clip_prompts: Optional[list[str]] = None) -> list[tuple[str, str, str]]:
    """(text, avoid list, kind) of every picture and clip prompt making this
    loop can send: each variation's clip prompt (and the continuation of a
    loop made of several segments), its anchor or drift still, and the
    "same place" forms of a later variation's still. `clip_prompts`: the
    variations' clip prompts as stored on their shots (a resume), else
    made from `cfg`."""
    k = variant_count(cfg)
    clips = list(clip_prompts) if clip_prompts else [variant_prompt(cfg, i) for i in range(k)]
    picture = has_picture(project, cfg)
    out: list[tuple[str, str, str]] = []

    def still(i: int, prompt: str, negative: str) -> None:
        out.append((prompt, negative, "image"))
        if i > 0:  # made from the first one: "same place, other light"
            out.append((prompt + _SAME_PLACE, negative, "image"))
            out.append((same_place_prompt(variant_config(cfg, i)), negative, "image"))

    if cfg.source == "image_drift":
        for i, prompt in enumerate(clips[:k]):
            if not (i == 0 and picture):
                still(i, prompt, _NEGATIVE)
        return out
    stills = plan.first_frame_still or plan.anchored or (picture and caps_first_frame(cfg))
    for i, prompt in enumerate(clips[:k]):
        out.append((prompt, _NEGATIVE, "video"))
        if len(plan.segments) > 1:
            out.append((prompt + _CONTINUE, _NEGATIVE, "video"))
        if stills and not (i == 0 and picture) and not (i > 0 and cfg.variety == "takes"):
            still(i, still_prompt(variant_config(cfg, i)), "")
    return out


def picture_is_sent(project: models.VideoProject, cfg: AmbientConfig, plan: LoopPlanOut) -> bool:
    """Whether the loop's clips and stills are made from the scene's own
    picture (_start_video_chain, generate_loop); else a video model gets
    the prompt alone."""
    return has_picture(project, cfg) and (cfg.source == "image_drift" or plan.first_frame_still or plan.anchored
                                          or caps_first_frame(cfg))


def check_picture_prompts(db: Session, project: models.VideoProject, cfg: AmbientConfig, plan: LoopPlanOut,
                          clip_prompts: Optional[list[str]] = None, *, first: bool = False) -> None:
    """check_with_picture for every prompt the loop sends with the scene's
    picture. `first`: only the first one (the page's request, which must
    answer soon; the worker reads them all before anything is paid for)."""
    if not picture_is_sent(project, cfg, plan) or not _picture_source(db, project)[0]:
        return
    prompts = [p for p in dict.fromkeys(checked_prompts(project, cfg, plan, clip_prompts)) if p[0].strip()]
    for text, negative, kind in prompts[:1] if first else prompts:
        check_with_picture(db, project, text, negative, kind)


def precheck(db: Session, project: models.VideoProject, cfg: AmbientConfig, plan: LoopPlanOut,
             clip_prompts: Optional[list[str]] = None) -> None:
    """The checks every paid step of the loop will meet, before the first
    one is paid for, so a refusal (or a check that can't run) never comes
    after a still or clip was bought. Verdicts are cached, so the checks at
    the providers are then hits.

    - Every mode: the music and sound prompts get the checks get_music()
      and get_sound() run on them (registry.audio_guard: the word filter,
      the minors check, which asks the model about every such prompt and
      waits when it can't run, and on a clean deployment the
      explicit-content check). The app's own presets, word for word, were
      vetted at test time and need no live call (services/vetted_audio.py);
      a custom prompt is always asked. Sound and music prompts are guarded
      in every mode, so their refusal, or their wait, comes here.
    - Every mode: the prompts sent with a picture from Studio or Cast, or
      one the scene made from an earlier description, read with the words
      that picture was made from (check_picture_prompts).
    - A clean deployment: also the picture and clip prompts
      (checked_prompts).

    Raises UnsafeScriptError."""
    from ..providers.registry import audio_guard
    from . import explicit_check
    from .minor_check import check_generation

    for text in (resolve_music_prompt(cfg), resolve_sound_prompt(cfg)):
        if text:
            audio_guard(text)
    check_picture_prompts(db, project, cfg, plan, clip_prompts)
    if not explicit_check.active():
        return
    for text, negative, kind in dict.fromkeys(checked_prompts(project, cfg, plan, clip_prompts)):
        if text.strip():
            check_generation(text, negative, kind=kind)


# Chain state: in flight, or kept (with "failed": True) when a clip failed so
# the loop can be resumed from that clip. Cleared when the loop is done.
_CHAIN_KEY = "_chain"
_STARTED_KEY = "_loop_started"  # when the current loop's generation began (UTC, ISO)


def _set_state(project: models.VideoProject, key: str, value: Optional[object]) -> None:
    data = dict(project.ambient_config_json or {})
    if value is None:
        data.pop(key, None)
    else:
        data[key] = value
    project.ambient_config_json = data


def _start_video_chain(
    db: Session, project: models.VideoProject, shot: models.VideoShot,
    cfg: AmbientConfig, plan: LoopPlanOut, *, regenerate_music: bool, render_after: bool,
    variant: int = 0, anchor0_url: Optional[str] = None,
) -> None:
    """Make the anchor still (if any), create the segment shots and submit
    segment 1. Each completion submits the next (on_segment_ready); the last
    one joins them and finishes this variation (_finish_chain), which starts
    the next variation's chain or finishes the scene.

    Variations share the first one's anchor ("takes": every loop closes on
    the same frame) or get their own still made from it ("day_night": the
    same place in different light)."""
    out_dir = storage.render_subdir(project.id)
    frames_dir = out_dir / "frames"
    frames_dir.mkdir(exist_ok=True)
    anchor_url: Optional[str] = None
    picture = has_picture(project, cfg)
    if plan.first_frame_still or plan.anchored or (picture and caps_first_frame(cfg)):
        if variant > 0 and cfg.variety == "takes" and anchor0_url:
            anchor_url = anchor0_url
        else:
            # The scene's own picture when it has one; otherwise generate the still.
            anchor = frames_dir / ("anchor.png" if variant == 0 else f"anchor_{variant}.png")
            if picture and variant == 0:
                shutil.copyfile(picture_path(project), anchor)
            else:
                vcfg = variant_config(cfg, variant)
                refs = ([ImageRef(url=anchor0_url, role="scene", **_picture_mark(db, project, still_prompt(vcfg)))]
                        if variant > 0 and anchor0_url else [])
                png, _ = generate_still(db, cfg, prompt=still_prompt(vcfg), aspect_ratio=project.aspect_ratio,
                                        references=refs, edit_prompt=same_place_prompt(vcfg) if refs else "",
                                        project_id=project.id,
                                        endpoint="image.generate(anchor)", summary={"variant": variant})
                anchor.write_bytes(png)
            _, anchor_url = _save_frame_public(anchor)
    if variant == 0:
        anchor0_url = anchor_url
    segs = _segment_shots(db, project, len(plan.segments))
    for i, (seg, dur) in enumerate(zip(segs, plan.segments, strict=True)):
        seg.prompt = shot.prompt + ("" if i == 0 else _CONTINUE)
        seg.negative_prompt = shot.negative_prompt
        seg.duration_seconds = float(dur)
        # Pinned to the model the loop was planned for (clip lengths, frame
        # references, price): a resume after the default model changed in
        # Settings keeps making this loop's clips with the same model.
        seg.model_override = plan.model or shot.model_override
    shot.status = "polling"
    _set_state(project, _CHAIN_KEY, {
        "segment_ids": [s.id for s in segs], "anchor_url": anchor_url, "plan": plan.model_dump(),
        "regenerate_music": regenerate_music, "render_after": render_after,
        "variant": variant, "shot_id": shot.id, "anchor0_url": anchor0_url,
    })
    db.commit()
    _submit_segment(db, project, 0, prev_url=anchor_url)


def _submit_segment(db: Session, project: models.VideoProject, index: int, *, prev_url: Optional[str]) -> None:
    from .pipeline import submit_shot_clip

    chain = (project.ambient_config_json or {}).get(_CHAIN_KEY) or {}
    plan = LoopPlanOut.model_validate(chain["plan"])
    seg = db.get(models.VideoShot, chain["segment_ids"][index])
    n = len(chain["segment_ids"])
    refs: list[ImageRef] = []
    # The loop is made from the scene's picture when it has one.
    mark = _picture_mark(db, project, seg.prompt or "", seg.negative_prompt or "")
    if prev_url:
        refs.append(ImageRef(url=prev_url, role="scene", frame_type="first_frame", **mark))
    if plan.closed and index == n - 1 and chain.get("anchor_url"):
        refs.append(ImageRef(url=chain["anchor_url"], role="scene", frame_type="last_frame", **mark))
    seg.reference_strategy = "frame_images" if refs else "input_references"
    db.commit()
    if refs and picture_is_sent(project, _config_of(project), plan):
        try:  # as in precheck: a hit there, unless the scene or the rules changed since
            check_with_picture(db, project, seg.prompt or "", seg.negative_prompt or "", "video")
        except ValueError as e:  # refused (UnsafeScriptError)
            seg.status, seg.error = "failed", str(e)[:500]
            db.commit()
            raise
    submit_shot_clip(db, project, seg, purpose="ambient_segment", after="none",
                     references=refs, context={"index": index})


def on_segment_ready(db: Session, job: models.VideoJob) -> None:
    project = db.get(models.VideoProject, job.project_id)
    seg = db.get(models.VideoShot, job.ref_id)
    if project is None or seg is None:
        return
    chain = (project.ambient_config_json or {}).get(_CHAIN_KEY)
    if not chain or seg.id not in (chain.get("segment_ids") or []):
        return  # chain was superseded (scene regenerated / edited)
    seg.clip_path = job.result_path
    seg.status = "completed"
    db.commit()
    index = int((job.context_json or {}).get("index", 0))
    n = len(chain["segment_ids"])
    try:
        if index < n - 1:
            frames_dir = storage.render_subdir(project.id) / "frames"
            frames_dir.mkdir(exist_ok=True)
            last = extract_frame(Path(seg.clip_path), frames_dir / f"seg{index + 1}_last.png", last=True)
            _, prev_url = _save_frame_public(last)
            _submit_segment(db, project, index + 1, prev_url=prev_url)
        else:
            _finish_chain(db, project)
    except Exception as e:  # noqa: BLE001
        _fail_generation(db, project.id, e)


def on_segment_failed(db: Session, job: models.VideoJob) -> None:
    seg = db.get(models.VideoShot, job.ref_id)
    if seg is not None:
        seg.status = "failed"
        seg.error = job.error[:500]
        db.commit()
    if job.project_id:
        _fail_generation(db, job.project_id, RuntimeError(f"A clip failed: {job.error[:300]}"))


def _finish_chain(db: Session, project: models.VideoProject) -> None:
    chain = (project.ambient_config_json or {}).get(_CHAIN_KEY) or {}
    plan = LoopPlanOut.model_validate(chain["plan"])
    cfg = _config_of(project)
    loop = _loop_shot(project)
    shot = (db.get(models.VideoShot, chain["shot_id"]) if chain.get("shot_id") else None) or loop
    segs = [db.get(models.VideoShot, i) for i in chain["segment_ids"]]
    clip = storage.render_subdir(project.id) / f"shot_00_{shot.id}.mp4"
    _, length = join_segments([Path(s.clip_path) for s in segs], clip,
                              aspect_ratio=project.aspect_ratio, crossfade=plan.join_crossfade,
                              resolution=cfg.output_resolution)
    shot.clip_path = str(clip)
    shot.provider = segs[0].provider
    shot.provider_model = segs[0].provider_model
    shot.duration_seconds = round(length, 2)
    variant, k = int(chain.get("variant") or 0), variant_count(cfg)
    if variant < k - 1:
        # More variations to make: the loop shot stays "polling" until the last.
        if variant > 0:
            shot.status = "completed"
        nxt = _variant_shots(project)[variant]
        # Until the next variation's chain replaces it: if starting that one
        # fails (its still, its first submit), the loop resumes there and the
        # finished variations are kept.
        _set_state(project, _CHAIN_KEY, {
            "segment_ids": [], "anchor_url": None, "plan": chain["plan"],
            "regenerate_music": bool(chain.get("regenerate_music", True)),
            "render_after": bool(chain.get("render_after")),
            "variant": variant + 1, "shot_id": nxt.id, "anchor0_url": chain.get("anchor0_url"),
        })
        db.commit()
        _start_video_chain(db, project, nxt, cfg, plan,
                           regenerate_music=bool(chain.get("regenerate_music", True)),
                           render_after=bool(chain.get("render_after")),
                           variant=variant + 1, anchor0_url=chain.get("anchor0_url"))
        return
    shot.status = "completed"
    loop.status = "completed"
    generated = {"strategy": plan.strategy, "segments": plan.segments, "closed": plan.closed,
                 "anchored": plan.anchored, "model": plan.model, "clip_seconds": round(loop.duration_seconds, 2),
                 "variants": k, "variety": cfg.variety if k > 1 else "none"}
    db.commit()
    _finalize_generation(db, project, cfg, plan, generated,
                         regenerate_music=bool(chain.get("regenerate_music", True)),
                         render_after=bool(chain.get("render_after")))


def _finalize_generation(
    db: Session, project: models.VideoProject, cfg: AmbientConfig, plan: LoopPlanOut,
    generated: dict, *, regenerate_music: bool, render_after: bool,
) -> None:
    """Record the loop, make the music bed, mark the scene ready (and
    render it when a batch asked for that)."""
    generated["estimated_cost"] = estimate_ambient_cost(cfg, plan)["total"]
    mocked = provider_label("image" if plan.strategy == "drift" else "video", plan.model) == "mock"
    generated["billed"] = 0.0 if mocked else generated["estimated_cost"]
    _set_state(project, _GENERATED_KEY, generated)
    db.commit()
    # Loop health: local and free, a few seconds; never in the way. The
    # join's verdict is kept with the loop's record.
    loop_health.measure_quietly(db, project.id)
    # A free loop-point search when the join isn't seamless (or the plan is
    # open): the render then loops the stretch that joins best.
    _maybe_find_loop_point(db, project, cfg, plan, generated)
    _set_state(project, _GENERATED_KEY, generated)
    _set_state(project, _LOOP_POINT_KEY, None)  # an earlier search was of an earlier clip
    db.commit()
    treatment = seam_treatment(project)
    generated["seam_verdict"] = treatment["verdict"]
    generated["seam_ratio"] = treatment["ratio"]
    _set_state(project, _GENERATED_KEY, generated)
    db.commit()
    # Music: (re)generate when asked, and always when the scene wants a bed
    # but doesn't have one yet — a first generate must yield a renderable scene.
    has_music = bool(project.music_upload_path and Path(project.music_upload_path).exists())
    if regenerate_music or (cfg.music_mood != "none" and not has_music):
        prompt = resolve_music_prompt(cfg)
        if prompt:
            generate_music_bed(db, project, cfg, prompt)
        elif project.music_upload_path:
            Path(project.music_upload_path).unlink(missing_ok=True)
            project.music_upload_path = ""
    # Nature sound: same rule as music.
    if regenerate_music or (cfg.sound != "none" and not sound_path(project).exists()):
        generate_sound_bed(db, project, cfg)
    # Only now: had the music or sound failed, the kept chain lets the loop
    # be finished from its clips instead of bought again.
    _set_state(project, _CHAIN_KEY, None)
    project.status = "planned"
    events.ambient_loop_event(db, project, "completed")
    db.commit()
    if render_after and seam_needs_a_look(project, treatment):
        # A batch would render an hour of a jumping loop: stop and say so.
        events.ambient_seam_event(db, project, treatment)
        db.commit()
    elif render_after:
        _queue_batch_render(db, project)


def _queue_batch_render(db: Session, project: models.VideoProject) -> None:
    """Queue a batch scene's render with the scene claimed, as POST /render
    does: the render may wait on its own queue, and a Generate meanwhile
    would replace the clips it needs. The token's prefix tells the job a
    batch queued it (nobody was asked about the join)."""
    from ..workers.jobs import render_ambient_job
    from ..workers.queue import enqueue

    P = models.VideoProject
    token = BATCH_CLAIM + secrets.token_hex(12)
    claimed = (db.query(P).filter(P.id == project.id, P.status == "planned")
               .update({"status": "generating", "claim_token": token, "queue_job_id": ""},
                       synchronize_session=False))
    db.commit()
    if not claimed:
        log.info("batch scene %s was taken before its render was queued; not rendering it", project.id)
        return
    mine = (P.id == project.id, P.status == "generating", P.claim_token == token)
    try:
        job_id = enqueue(render_ambient_job, project.id, claim_token=token)
    except Exception:
        db.query(P).filter(*mine).update({"status": "planned", "claim_token": ""}, synchronize_session=False)
        db.commit()
        raise
    # For Cancel and the sweeper, as _record_queue_entry (api/ambient.py).
    db.query(P).filter(P.id == project.id, P.status == "generating").update(
        {"queue_job_id": str(job_id or "")[:80]}, synchronize_session=False)
    db.commit()


def _fail_generation(db: Session, project_id: int, e: Exception) -> None:
    log.error("ambient loop generation failed for %s: %s", project_id, e)
    db.rollback()
    project = db.get(models.VideoProject, project_id)
    shot = _loop_shot(project)
    if shot is not None and shot.status != "failed":
        shot.status = "failed"
        shot.error = str(e)[:500]
    # Keep the chain (and with it the finished clips): resume_loop continues
    # from the clip that failed. Generate loop still starts over.
    chain = (project.ambient_config_json or {}).get(_CHAIN_KEY)
    if chain:
        _set_state(project, _CHAIN_KEY, {**chain, "failed": True, "error": str(e)[:300]})
    project.status = "failed"
    events.ambient_loop_event(db, project, "failed", error=str(e))
    db.commit()
    alerts.render_failed("ambient loop", project_id, project.title, str(e))


def generate_loop(db: Session, project_id: int, *, regenerate_music: bool = True,
                  render_after: bool = False) -> models.VideoShot:
    """Start producing the loop clip. Still + drift finishes here; a video
    loop is submitted segment by segment and finishes asynchronously
    (webhook / sweeper) — the scene goes "planned" when it's ready, and is
    rendered then if `render_after`."""
    from .pipeline import _log_provider_call

    project = db.get(models.VideoProject, project_id)
    if project is None or project.mode != AMBIENT_MODE:
        raise ValueError(f"ambient scene {project_id} not found")
    # Mark the scene generating before anything slow (the rewrite below is a
    # planner call of up to a minute), so the API's 409 turns away a second
    # Generate and a settings save in the meantime.
    _reset_clips(project)
    project.status = "generating"
    _set_state(project, _CHAIN_KEY, None)  # supersede any in-flight (or kept) chain
    _set_state(project, _STARTED_KEY, datetime.utcnow().isoformat())
    events.ambient_loop_event(db, project, "started")
    db.commit()
    try:
        cfg = _with_current_rewrite(db, project, _config_of(project))
        shot = _ensure_loop_shot(db, project, cfg)
        db.commit()
        plan = plan_loop(cfg)
        precheck(db, project, cfg, plan)
        if cfg.source != "image_drift":
            _start_video_chain(db, project, shot, cfg, plan,
                               regenerate_music=regenerate_music, render_after=render_after)
            db.refresh(shot)
            return shot
        out_dir = storage.render_subdir(project.id)
        w, h = _dims_for_aspect(project.aspect_ratio)
        targets = [shot, *_variant_shots(project)[:variant_count(cfg) - 1]]
        first_url: Optional[str] = None  # reference for the other times of day
        model = ""
        for i, target in enumerate(targets):
            still = out_dir / ("ambient_still.png" if i == 0 else f"ambient_still_{i}.png")
            target.status = "submitted"
            if i == 0 and has_picture(project, cfg):
                # The scene's own picture is the still: no image call, nothing billed.
                target.provider, target.provider_model = "picture", "your picture"
                db.commit()
                png = picture_path(project).read_bytes()
            else:
                target.provider_model = still_model_chain(cfg)[0]
                target.provider = provider_label("image", target.provider_model)
                db.commit()
                refs = [ImageRef(url=first_url, role="scene", **_picture_mark(
                    db, project, target.prompt or "", target.negative_prompt or ""))] if first_url else []
                png, used = generate_still(db, cfg, prompt=target.prompt, aspect_ratio=project.aspect_ratio,
                                           references=refs,
                                           edit_prompt=same_place_prompt(variant_config(cfg, i)) if refs else "",
                                           negative_prompt=target.negative_prompt or "",
                                           project_id=project.id, endpoint="image.generate(drift)")
                target.provider_model = used
            still.write_bytes(png)
            if i == 0:
                model = target.provider_model
                if len(targets) > 1:
                    _, first_url = _save_frame_public(still)
            clip = out_dir / f"shot_00_{target.id}.mp4"
            render_image_drift_clip(still, clip, seconds=float(cfg.loop_seconds), width=w, height=h)
            target.clip_path = str(clip)
            target.status = "completed"
            db.commit()
            _log_provider_call(
                db, project_id=project.id, provider=target.provider, endpoint="image.generate+drift",
                request_summary={"model": target.provider_model, "seconds": cfg.loop_seconds, "variant": i},
                response_summary={"bytes": len(png)},
            )
        generated = {"strategy": "drift", "segments": [cfg.loop_seconds], "closed": True,
                     "anchored": False, "model": model, "clip_seconds": float(cfg.loop_seconds),
                     "variants": len(targets), "variety": cfg.variety if len(targets) > 1 else "none"}
        _finalize_generation(db, project, cfg, plan, generated,
                             regenerate_music=regenerate_music, render_after=render_after)
        return shot
    except Exception as e:  # noqa: BLE001
        log.exception("ambient loop generation failed")
        _fail_generation(db, project_id, e)
        raise


def _resume_point(project: models.VideoProject) -> Optional[tuple[dict, list[models.VideoShot], int]]:
    """(chain, its segment shots, index of the first clip still to make) for
    a loop that failed part-way; None when there is nothing to resume."""
    chain = (project.ambient_config_json or {}).get(_CHAIN_KEY) or {}
    if not chain.get("failed") or project.status == "generating":
        return None
    by_id = {s.id: s for s in project.shots}
    segs = [by_id.get(i) for i in chain.get("segment_ids") or []]
    if any(s is None for s in segs) or (chain.get("shot_id") and chain["shot_id"] not in by_id):
        return None
    index = next((i for i, s in enumerate(segs) if not _segment_done(s)), len(segs))
    return chain, segs, index


def _resume_clips(project: models.VideoProject, cfg: AmbientConfig):
    """(chain, plan, segs, index, variant, takes, clip seconds still to make)
    of a failed loop, or None."""
    point = _resume_point(project)
    if point is None:
        return None
    chain, segs, index = point
    plan = LoopPlanOut.model_validate(chain["plan"])
    variant, k = int(chain.get("variant") or 0), max(1, variant_count(cfg))
    if not segs:
        index = 0  # this take hasn't started: every clip of it is still to make
    seconds = float(sum(plan.segments[index:]) + sum(plan.segments) * (k - variant - 1))
    return chain, plan, segs, index, variant, k, seconds


def resume_clip_cost(project: models.VideoProject, cfg: AmbientConfig) -> tuple[str, float]:
    """(video model, rate-card cost of the loop clips a resume still makes)."""
    got = _resume_clips(project, cfg)
    if got is None:
        return "", 0.0
    _, plan, *_, seconds = got
    if plan.strategy == "drift":
        return plan.model, 0.0
    return plan.model, round(seconds * _video_rate(plan.model), 4)


def resume_info(project: models.VideoProject, cfg: AmbientConfig) -> Optional[LoopResumeOut]:
    """What resuming would do and about what it still buys (rate card)."""
    got = _resume_clips(project, cfg)
    if got is None:
        return None
    chain, plan, segs, index, variant, k, seconds = got
    cost = seconds * _video_rate(plan.model)
    if cfg.variety == "day_night" and plan.first_frame_still:
        cost += reference_still_cost(cfg) * ((k - variant - 1) + (0 if segs else 1))
    s = get_settings()
    has_music = bool(project.music_upload_path and Path(project.music_upload_path).exists())
    if resolve_music_prompt(cfg) and (chain.get("regenerate_music", True) or not has_music):
        cost += s.cost_music_per_generation * len(music_parts(cfg))
    if resolve_sound_prompt(cfg) and (chain.get("regenerate_music", True) or not sound_path(project).exists()):
        cost += s.cost_sound_per_generation
    if provider_label("video", plan.model) == "mock":
        cost = 0.0
    return LoopResumeOut(clip=index + 1, clips=len(plan.segments), take=variant + 1, takes=k,
                         kept_clips=index, cost=round(cost, 2), error=str(chain.get("error") or ""),
                         model=plan.model,
                         model_changed=bool(plan.model and _video_model_for(cfg) != plan.model))


def resume_loop(db: Session, project_id: int) -> None:
    """Continue a loop that failed part-way: submit only the clip that
    failed, from the previous clip's last frame, and carry on from there
    (later clips, later takes, music). Finished clips and takes are kept."""
    project = db.get(models.VideoProject, project_id)
    if project is None or project.mode != AMBIENT_MODE:
        raise ValueError(f"ambient scene {project_id} not found")
    chain = dict((project.ambient_config_json or {}).get(_CHAIN_KEY) or {})
    if not chain.get("failed"):
        raise ValueError("This scene has no failed loop to carry on with.")
    chain.pop("failed", None)
    chain.pop("error", None)
    _set_state(project, _CHAIN_KEY, chain)
    project.status = "generating"
    loop = _loop_shot(project)
    shot = (db.get(models.VideoShot, chain["shot_id"]) if chain.get("shot_id") else None) or loop
    for sh in (loop, shot):
        sh.status, sh.error = "polling", ""
    db.commit()
    try:
        cfg = _config_of(project)
        k = variant_count(cfg)
        precheck(db, project, cfg, LoopPlanOut.model_validate(chain["plan"]),
                 [s.prompt or "" for s in clip_shots(project)][:k])
        segs = [db.get(models.VideoShot, i) for i in chain.get("segment_ids") or []]
        if not segs:
            # The take never started (its still or its first submit failed).
            _start_video_chain(db, project, shot, _config_of(project), LoopPlanOut.model_validate(chain["plan"]),
                               regenerate_music=bool(chain.get("regenerate_music", True)),
                               render_after=bool(chain.get("render_after")),
                               variant=int(chain.get("variant") or 0), anchor0_url=chain.get("anchor0_url"))
            return
        index = next((i for i, s in enumerate(segs) if not _segment_done(s)), len(segs))
        if index == len(segs):
            _finish_chain(db, project)  # every clip is made: join them and finish
            return
        planned_model = LoopPlanOut.model_validate(chain["plan"]).model
        if planned_model:
            # Chains kept from before clips were pinned to their model.
            for sh in segs[index:]:
                sh.model_override = planned_model
            db.commit()
        prev_url = chain.get("anchor_url")
        if index > 0:
            frames_dir = storage.render_subdir(project.id) / "frames"
            frames_dir.mkdir(exist_ok=True)
            last = extract_frame(Path(segs[index - 1].clip_path), frames_dir / f"seg{index}_last.png", last=True)
            _, prev_url = _save_frame_public(last)
        _submit_segment(db, project, index, prev_url=prev_url)
    except Exception as e:  # noqa: BLE001
        log.exception("resuming the ambient loop failed")
        _fail_generation(db, project_id, e)
        raise


def resume_loop_job(project_id: int, claim_token: str = "") -> None:
    """Queue entry point for resume_loop."""
    from ..db import SessionLocal
    from . import pipeline, provider_keys, spend

    db = SessionLocal()
    try:
        # Cancelled or replaced while queued: do nothing (and pay nothing).
        if claim_token:
            if not pipeline.consume_claim(db, project_id, "generating", claim_token):
                db.rollback()
                return
            db.commit()
        with spend.scope(project_id=project_id), provider_keys.continuing():  # checked when queued
            resume_loop(db, project_id)
    finally:
        db.close()


def generate_cost(project: models.VideoProject, cfg: AmbientConfig, plan: LoopPlanOut) -> float:
    """Rate-card estimate of what Generate loop buys now: the loop, plus the
    music and sound beds the scene doesn't have yet (the scene page keeps
    the beds it has)."""
    has_music = bool(project.music_upload_path and Path(project.music_upload_path).exists())
    skip = {"repeat"} | ({"track"} if has_music else set()) | ({"sound"} if has_music and sound_path(project).exists() else set())
    return round(sum(ln["cost"] for ln in estimate_ambient_cost(cfg, plan)["lines"] if ln["unit"] not in skip), 2)


# ---------- loop points (services.loop_point) ----------

_LOOP_POINT_KEY = "_loop_point"  # the last "find a better loop point" run
LOOP_POINT_STALE_SECONDS = 600   # a "running" flag older than this is a crash's leftover


def _loop_record(project: models.VideoProject) -> Optional[dict]:
    """The found loop stretch of the loop clip as it is now: None when none
    was found, or the clip has changed since."""
    lp = _generated_of(project).get("loop")
    shot = _loop_shot(project)
    if not lp or shot is None or not shot.clip_path or shot.status != "completed":
        return None
    if lp.get("clip_path") != shot.clip_path or lp.get("clip_mtime_ns") != loop_health._clip_stamp(shot.clip_path):
        return None
    return lp


def loop_point_applies(project: models.VideoProject) -> bool:
    """Loop points apply to single-clip video loops only (for now:
    variations and day-night play their whole clips)."""
    cfg = _config_of(project)
    k = max(int(_generated_of(project).get("variants") or 1), variant_count(cfg))
    return cfg.source == "video" and k == 1


def active_loop_point(project: models.VideoProject) -> Optional[dict]:
    """The stretch the render loops (current, switched on, and applicable),
    or None: the whole clip loops."""
    lp = _loop_record(project)
    if lp is None or lp.get("off") or not loop_point_applies(project):
        return None
    return lp


def _slow(cfg: AmbientConfig) -> float:
    return float(cfg.slow_factor or 1.0) if cfg.source == "video" else 1.0


def _loop_seconds(lp: dict, cfg: AmbientConfig) -> float:
    return (float(lp["out"]) - float(lp["in"])) * _slow(cfg)


def _loop_room(lp: dict, cfg: AmbientConfig) -> float:
    """The longest dissolve there is room for (it is centred on the join:
    half before `in`, half after `out`), in finished-video seconds."""
    clip = float(lp.get("usable_end") or lp.get("clip_seconds") or lp["out"])
    raw = 2.0 * min(float(lp["in"]), max(0.0, clip - float(lp["out"])), (float(lp["out"]) - float(lp["in"])) / 4)
    return max(0.0, raw * _slow(cfg))


def _loop_entry(found: dict, shot: models.VideoShot) -> dict:
    keep = ("in", "out", "crossfade", "ratio", "raw_ratio", "calm", "mismatch", "mismatch_ok", "checked_blend",
            "verdict", "clip_seconds", "snap", "usable_end")
    return {**{k: found[k] for k in keep if k in found}, "intro": True,
            "clip_path": shot.clip_path, "clip_mtime_ns": loop_health._clip_stamp(shot.clip_path),
            "found_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat()}


def _improves(found: dict) -> bool:
    """The found stretch beats looping the whole clip. A snapping take's
    whole-clip join reads small (its last frame does land on the target),
    but it jumps there in its final frames: any stretch found clear of that
    tail is better."""
    raw = found.get("raw_ratio")
    if not found.get("found"):
        return False
    return bool(found.get("snap")) or raw is None or float(found["ratio"]) < float(raw)


def _hidden_jump(entry: Optional[dict]) -> bool:
    """A join that reads seamless only because of TYPICAL_FLOOR: against the
    clip's own (tiny) steps it jumps. Readings stored before raw_ratio was
    kept don't trigger."""
    seam = (entry or {}).get("seam") or {}
    raw = seam.get("raw_ratio")
    return seam.get("verdict") == "seamless" and raw is not None and raw > loop_health.SEAM_SEAMLESS_RATIO


def _snaps(project: models.VideoProject, shot: models.VideoShot) -> bool:
    entry = loop_health.current_entry(project, shot)
    return ((entry or {}).get("seam") or {}).get("verdict") == "snap"


def _maybe_find_loop_point(db: Session, project: models.VideoProject, cfg: AmbientConfig,
                           plan: LoopPlanOut, generated: dict) -> None:
    """After a loop is made: look for a better loop point when the clip's
    join isn't seamless (a snap included: the take jumps to its last frame
    at the very end) or the plan is open (free, about 23-40 CPU-s for an
    8-15 s clip, 1-1.5 CPU-min for a 30 s chain; never in the way). Kept in
    generated["loop"] when it beats the whole clip. A snapping take is
    searched clear of its snapping tail."""
    if cfg.source != "video" or plan.strategy == "drift" or not loop_point_applies(project):
        return
    shot = _loop_shot(project)
    if shot is None or not shot.clip_path or not Path(shot.clip_path).is_file():
        return
    entry = loop_health.current_entry(project, shot)
    raw_verdict = ((entry or {}).get("seam") or {}).get("verdict")
    hidden = _hidden_jump(entry)
    if raw_verdict == "seamless" and plan.closed and not hidden:
        return
    try:
        found = loop_point.find_loop_point(Path(shot.clip_path), snap=raw_verdict == "snap")
    except Exception as e:  # noqa: BLE001 — a nicety, never a failure
        log.warning("loop point of scene %s not found: %s", project.id, e)
        return
    # A seamless clip keeps looping whole (an open plan's clip that joins
    # well needs no trim).
    if (raw_verdict != "seamless" or hidden) and _improves(found):
        generated["loop"] = _loop_entry(found, shot)


def loop_point_state(project: models.VideoProject) -> Optional[dict]:
    """The last search, as the page shows it. A "running" flag left by a
    worker that died (older than LOOP_POINT_STALE_SECONDS) reads as failed,
    so the page stops waiting and the search can be started again."""
    st = (project.ambient_config_json or {}).get(_LOOP_POINT_KEY)
    if not st:
        return None
    st = dict(st)
    if st.get("status") == "running" and not _running(st):
        st.update(status="failed", message="The search didn't finish. Try again.")
    return st


def _running(state: Optional[dict]) -> bool:
    """A search is still on its way: its job is queued or running (asked of
    the queue, as the sweepers do: a search waiting behind a long render
    isn't "didn't finish"); without a job id yet, or when Redis doesn't
    answer, a flag younger than LOOP_POINT_STALE_SECONDS."""
    if not state or state.get("status") != "running":
        return False
    job_id = str(state.get("job_id") or "")
    if job_id:
        from ..workers.queue import queue_entry_state

        entry = queue_entry_state(job_id)
        if entry == "alive":
            return True
        if entry == "gone":
            return False
    try:
        started = datetime.fromisoformat(str(state.get("started_at")))
    except ValueError:
        return False
    return (datetime.now(timezone.utc) - started).total_seconds() < LOOP_POINT_STALE_SECONDS


def claim_loop_point_search(db: Session, project: models.VideoProject) -> bool:
    """Mark a search running (False when one already is). The scene's own
    status is left alone: a search never claims the scene."""
    db.refresh(project)
    if _running(loop_point_state(project)):
        return False
    _set_state(project, _LOOP_POINT_KEY, {
        "status": "running", "started_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat()})
    db.commit()
    return True


def note_loop_point_job(db: Session, project: models.VideoProject, job_id: str) -> None:
    """Keep the queue id of the search just started (see _running). A search
    that already finished (inline) is left as it is."""
    db.refresh(project)
    st = (project.ambient_config_json or {}).get(_LOOP_POINT_KEY) or {}
    if st.get("status") != "running":
        return
    _set_state(project, _LOOP_POINT_KEY, {**st, "job_id": str(job_id)[:80]})
    db.commit()


def _finish_loop_point_search(db: Session, project: models.VideoProject, status: str, *,
                              found: Optional[bool] = None, message: str = "") -> None:
    st = loop_point_state(project) or {}
    _set_state(project, _LOOP_POINT_KEY, {
        **st, "status": status, "found": found, "message": message[:300],
        "finished_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat()})
    db.commit()


def release_loop_point_search(db: Session, project: models.VideoProject, message: str) -> None:
    db.refresh(project)
    _finish_loop_point_search(db, project, "failed", message=message)


def find_better_loop_point(db: Session, project_id: int) -> None:
    """The "find a better loop point" job: look, keep the stretch when it
    beats the whole clip, and say what happened. Never touches the scene's
    status; never raises."""
    project = db.get(models.VideoProject, project_id)
    if project is None:
        return
    try:
        shot = _loop_shot(project)
        if shot is None or not shot.clip_path or not Path(shot.clip_path).is_file():
            _finish_loop_point_search(db, project, "failed", message="There's no loop to look at yet.")
            return
        if loop_health.current_entry(project, shot) is None:
            # No current reading (a new take, an old one): measure first, as
            # the render does, so a snapping take is searched clear of its tail.
            loop_health.measure_quietly(db, project.id)
            db.refresh(project)
            shot = _loop_shot(project)
            if shot is None or not shot.clip_path or not Path(shot.clip_path).is_file():
                _finish_loop_point_search(db, project, "failed", message="There's no loop to look at yet.")
                return
            if loop_health.current_entry(project, shot) is None:
                # The measurement failed again (a read timeout, say): without
                # a reading there is no snap guard, so don't search blind.
                _finish_loop_point_search(db, project, "failed",
                                          message="Couldn't check how the loop repeats. Try again.")
                return
        entry = loop_health.current_entry(project, shot)
        seam = (entry or {}).get("seam") or {}
        if seam.get("verdict") == "seamless" and "raw_ratio" not in seam:
            # Read before raw_ratio was kept: it can't tell a hidden jump, so
            # read the loop clip again (a failure keeps the old reading).
            try:
                loop_health.measure_shot(db, project, shot, force=True)
            except Exception as e:  # noqa: BLE001
                db.rollback()
                log.warning("loop health of scene %s not refreshed: %s", project.id, e)
            db.refresh(project)
            shot = _loop_shot(project)
            if shot is None or not shot.clip_path or not Path(shot.clip_path).is_file():
                _finish_loop_point_search(db, project, "failed", message="There's no loop to look at yet.")
                return
            entry = loop_health.current_entry(project, shot)
        if ((entry or {}).get("seam") or {}).get("verdict") == "seamless" and not _hidden_jump(entry):
            # As after generation: a clip whose own join is seamless loops
            # whole (a trim made such a join worse).
            _finish_loop_point_search(db, project, "done", found=False,
                                      message="Nothing smoother found: the whole clip already repeats smoothly.")
            return
        clip, stamp = shot.clip_path, loop_health._clip_stamp(shot.clip_path)
        found = loop_point.find_loop_point(Path(clip), snap=_snaps(project, shot))
        db.refresh(project)  # the scene may have moved on while we looked
        shot = _loop_shot(project)
        if shot is None or shot.clip_path != clip or loop_health._clip_stamp(clip) != stamp:
            _finish_loop_point_search(db, project, "failed",
                                      message="The loop changed while looking. Try again.")
            return
        if _improves(found):
            gen = _generated_of(project)
            gen["loop"] = _loop_entry(found, shot)
            _set_state(project, _GENERATED_KEY, gen)
            treatment = seam_treatment(project)
            gen["seam_verdict"], gen["seam_ratio"] = treatment["verdict"], treatment["ratio"]
            _set_state(project, _GENERATED_KEY, gen)
            _finish_loop_point_search(
                db, project, "done", found=True,
                message=f"Repeats {found['in']:.1f}–{found['out']:.1f} s of the clip ({found['out'] - found['in']:.1f} s).")
        else:
            why = ("the best part found still jumps where it starts again"
                   if found["ratio"] > loop_health.SEAM_SLIGHT_RATIO
                   else "smoothing it would mix two different pictures" if not found.get("mismatch_ok", True)
                   else "the whole clip repeats just as well")
            _finish_loop_point_search(db, project, "done", found=False, message=f"Nothing smoother found: {why}.")
    except Exception as e:  # noqa: BLE001
        db.rollback()
        log.warning("loop point search for scene %s failed: %s", project_id, e)
        project = db.get(models.VideoProject, project_id)
        if project is not None:
            _finish_loop_point_search(db, project, "failed", message=f"Couldn't look for a smoother repeat: {e}")


def use_whole_clip(db: Session, project: models.VideoProject, whole: bool = True) -> None:
    """"Use the whole clip" (or the found stretch again): the stretch is kept."""
    gen = _generated_of(project)
    if not gen.get("loop"):
        return
    gen["loop"] = {**gen["loop"], "off": bool(whole)}
    _set_state(project, _GENERATED_KEY, gen)
    treatment = seam_treatment(project)
    gen["seam_verdict"], gen["seam_ratio"] = treatment["verdict"], treatment["ratio"]
    _set_state(project, _GENERATED_KEY, gen)
    db.commit()


def loop_point_out(project: models.VideoProject) -> Optional[dict]:
    lp = _loop_record(project)
    if lp is None:
        return None
    cfg = _config_of(project)
    return {"in_seconds": float(lp["in"]), "out_seconds": float(lp["out"]),
            "loop_seconds": round(_loop_seconds(lp, cfg), 2),
            "crossfade": float(lp.get("crossfade") or 0.0), "ratio": float(lp.get("ratio") or 0.0),
            "raw_ratio": lp.get("raw_ratio"), "verdict": loop_point.verdict_for(float(lp.get("ratio") or 0.0)),
            "calm": bool(lp.get("calm")), "mismatch": lp.get("mismatch"),
            "mismatch_ok": bool(lp.get("mismatch_ok", True)), "snap": bool(lp.get("snap")),
            "intro": bool(lp.get("intro", True)),
            "off": bool(lp.get("off")), "applies": loop_point_applies(project)}


def _seam_reading(project: models.VideoProject) -> Optional[dict]:
    """The worst current seam reading among the scene's clips (the loop and
    its variations), or None while the loop clip has no current reading."""
    shots = loop_health.clip_shots(project)
    if not shots:
        return None
    entries = [loop_health.current_entry(project, s) for s in shots]
    if entries[0] is None:
        return None
    # "clip": which one it is (0 the loop clip, 1.. its variations), so the
    # messages can name the clip that jumped.
    seams = [dict(e.get("seam") or {}, clip=i) for i, e in enumerate(entries) if e]
    seams = [x for x in seams if x.get("verdict") in _SEAM_RANK]
    if not seams:
        return None
    return max(seams, key=lambda x: (_SEAM_RANK[x["verdict"]], float(x.get("ratio") or 0.0)))


def seam_treatment(project: models.VideoProject) -> dict:
    """What the finished video does at the loop's join: {blend_seconds,
    verdict, ratio, basis, covers}.

    basis "drift": Still + drift loops by construction, no blend. "plan":
    no reading yet, so the scene's crossfade. "measured": from the join's
    reading — seamless gets a short hedge of 0.5 s, a slight jump at least
    1.5 s, a visible jump at least 2 s (and covers=False: no blend hides
    it, so a render asks first). The blend is never shorter than the
    scene's setting unless the join measured seamless. A seamless join
    takes min(setting, 0.5): a setting below the hedge is the person's
    explicit choice and wins (0 = "no blend" stays 0). seam_mode "blend"
    uses the setting as it is. The page mirrors this (seamBlendFor)."""
    cfg = _config_of(project)
    if cfg.source == "image_drift":
        return {"blend_seconds": 0.0, "verdict": None, "ratio": None, "basis": "drift", "covers": True,
                "clip": None, "loop_point": False}
    user = max(0.0, float(cfg.crossfade_seconds or 0.0))
    lp = active_loop_point(project)
    if lp is not None:
        # The render loops a found stretch of the clip: its join, its blend
        # (never below the setting unless it joins seamlessly), within the
        # room there is either side of the stretch.
        ratio = float(lp.get("ratio") or 0.0)
        verdict = loop_point.verdict_for(ratio)
        found_cf = float(lp.get("crossfade") or 0.0)
        if cfg.seam_mode == "blend":
            blend = user
        elif verdict == "seamless":
            # As for the whole clip: a shorter setting (0 = no blend) is the
            # person's explicit choice and wins.
            blend = min(user, found_cf)
        else:
            blend = max(user, found_cf)
        if cfg.seam_mode != "blend":
            # Within the dissolve the mismatch (ghost) check looked at: a wider
            # one mixes frames it never compared. A blend the person chose
            # (seam_mode "blend") is theirs. Stretches found before the check
            # recorded its width keep their own crossfade.
            blend = min(blend, float(lp.get("checked_blend") or found_cf or blend))
        blend = min(blend, _loop_room(lp, cfg))
        return {"blend_seconds": round(blend, 2), "verdict": verdict, "ratio": round(ratio, 2),
                "basis": "measured", "loop_point": True, "clip": 0,
                "covers": ratio <= loop_health.SEAM_SLIGHT_RATIO and bool(lp.get("mismatch_ok", True)),
                "loop_seconds": round(_loop_seconds(lp, cfg), 2)}
    seam = _seam_reading(project)
    if seam is None:
        return {"blend_seconds": round(user, 2), "verdict": None, "ratio": None, "basis": "plan", "covers": True,
                "clip": None, "loop_point": False}
    verdict = seam["verdict"]
    if cfg.seam_mode == "blend":
        blend = user
    elif verdict == "seamless":
        # A shorter setting (0 disables the blend) is an explicit choice.
        blend = min(user, SEAM_SEAMLESS_BLEND)
    elif verdict == "slight_jump":
        blend = max(user, SEAM_SLIGHT_BLEND)
    else:
        blend = max(user, SEAM_VISIBLE_BLEND)
    return {"blend_seconds": round(blend, 2), "verdict": verdict,
            "ratio": round(float(seam.get("ratio") or 0.0), 2), "basis": "measured",
            "covers": verdict not in ("visible_jump", "snap"), "clip": int(seam.get("clip") or 0),
            "loop_point": False}


def seam_clip_name(treatment: dict) -> str:
    """The clip a seam reading is about, in words: the loop clip, or a
    variation by its place in the scene (clip 2, 3, ...)."""
    clip = int(treatment.get("clip") or 0)
    return "the loop clip" if clip == 0 else f"clip {clip + 1} (a variation)"


def seam_jump_words(treatment: dict) -> str:
    """'<clip> jumps ...': a snap (the take jumps to its last frame at the
    very end; its join step ratio is under 1, so the ratio would read as no
    jump) or a visible jump where the loop starts again."""
    who = seam_clip_name(treatment)
    if treatment.get("verdict") == "snap":
        return f"{who} jumps to its last frame at the very end"
    return f"{who} jumps where it starts again"


def seam_stop_message(treatment: dict) -> str:
    """The render's stop reason, naming the clip that jumped (a variation
    can stop a scene whose loop clip measured seamless)."""
    if int(treatment.get("clip") or 0) == 0 and treatment.get("verdict") != "snap":
        return SEAM_STOP_MESSAGE
    return (f"The full video wasn't made: {seam_jump_words(treatment)}, and smoothing won't hide it. "
            "Open the scene to choose longer smoothing, or make the video anyway.")


def _plan_with_seam(plan: LoopPlanOut, cfg: AmbientConfig, treatment: dict) -> LoopPlanOut:
    """The plan with the seam blend the render will actually use, once the
    clip's join is measured (the plan alone only knows the setting)."""
    if treatment["basis"] != "measured" or plan.strategy == "drift":
        return plan
    blend = float(treatment["blend_seconds"])
    if treatment.get("loop_point"):
        # A found stretch: the unit is the stretch itself (the dissolve sits
        # either side of it), after the clip's own opening.
        unit = max(1.0, float(treatment["loop_seconds"]))
        return plan.model_copy(update={
            "seam_crossfade": blend, "unit_seconds": round(unit, 2),
            "repeats": max(1, math.ceil(cfg.total_seconds / unit)),
            "repeat_every_seconds": round(unit, 2),
            "notes": [*plan.notes, f"{HOW_NOTE}Repeats the {unit:g} seconds of the clip that fit "
                                   "together best, after opening on the clip's own start."],
        })
    unit = max(1.0, plan.loop_seconds - blend)
    per_unit = plan.repeat_every_seconds / plan.unit_seconds if plan.unit_seconds else 1.0
    return plan.model_copy(update={
        "seam_crossfade": blend, "unit_seconds": round(unit, 2),
        "repeats": max(1, math.ceil(cfg.total_seconds / unit)),
        "repeat_every_seconds": round(unit * per_unit, 2),
    })


def seam_needs_a_look(project: models.VideoProject, treatment: Optional[dict] = None) -> bool:
    """A render would loop a visibly jumping clip and nobody has said that's OK."""
    treatment = treatment or seam_treatment(project)
    return treatment["verdict"] in ("visible_jump", "snap") and _config_of(project).seam_mode == "auto"


def render_seam_blend_seconds(project: models.VideoProject) -> float:
    """How many seconds the finished video dissolves across the loop's join
    (the same choice render_scene makes); 0 when the clip loops by
    construction (Still + drift)."""
    return float(seam_treatment(project)["blend_seconds"])


class SeamJumpStop(RuntimeError):
    """The render found a visibly jumping join that nobody accepted."""

    def __init__(self, message: str, treatment: dict):
        super().__init__(message)
        self.treatment = treatment


SEAM_STOP_MESSAGE = ("The full video wasn't made: the loop clip jumps visibly where it starts again, and smoothing "
                     "won't hide it. Open the scene to choose longer smoothing, or make the video anyway.")
SEAM_UNMEASURED_MESSAGE = ("The full video wasn't made: how the loop repeats couldn't be measured, so it may jump. "
                           "Open the scene to check it again, choose the smoothing, or make the video anyway.")

# POST /render's claim token says whether the person accepted a jumping
# join, so the job needs no new argument (a worker deployed before this
# would fail on an unknown keyword; it just uses the token as it is).
# A token without either prefix was queued before the gate travelled with
# the job: its request already passed the gate, so it counts as accepted.
SEAM_ACCEPTED_CLAIM = "seam:ok:"
SEAM_ASK_CLAIM = "seam:ask:"
BATCH_CLAIM = "batch:"  # queued by a batch after its loop was made: nobody was asked


def render_claim_token(accept_seam: bool) -> str:
    return (SEAM_ACCEPTED_CLAIM if accept_seam else SEAM_ASK_CLAIM) + secrets.token_hex(12)


def claim_accepts_seam(token: str) -> bool:
    return not (token or "").startswith(SEAM_ASK_CLAIM)


def _stop_for_seam(db: Session, project: models.VideoProject, render: models.Render, stop: SeamJumpStop,
                   *, batch: bool, claim_token: str) -> models.Render:
    """End a render the seam gate stopped. Both writes are conditional: a
    cancel committed meanwhile keeps the render "cancelled" (no reason, no
    event), and the scene is released only while it is still this render's
    (a newer Generate or render claim is left alone).

    Asked from the page: the render fails with the reason. Queued by a
    batch (nobody was asked): the render ends "cancelled" with the reason
    in its error (the page shows it as stopped, not cancelled), the scene
    goes back to "planned" and a needs_look event asks."""
    from sqlalchemy import or_

    db.rollback()
    stopped = (db.query(models.Render)
               .filter(models.Render.id == render.id, models.Render.status == "rendering")
               .update({"status": "cancelled" if batch else "failed", "error": str(stop)},
                       synchronize_session=False))
    if not stopped:
        db.commit()
        db.refresh(render)
        log.info("ambient render %s was cancelled before its seam stop landed", render.id)
        return render
    P = models.VideoProject
    held = (P.claim_token == claim_token) if claim_token else or_(P.claim_token == "", P.claim_token.is_(None))
    (db.query(P).filter(P.id == project.id, P.status == "generating", held)
     .update({"status": "planned" if batch else "failed"}, synchronize_session=False))
    db.commit()
    db.refresh(render)
    db.refresh(project)
    if batch:
        events.ambient_seam_event(db, project, stop.treatment)
    else:
        events.render_event(db, render, project, "failed", error=str(stop))
    db.commit()
    return render


# What a finished Ambient video takes per second, before this scene has one
# to go by: hours exported at 1080p came to 2.8-6.3 GB, so the middle of
# that. 4K takes about 3x (the same take rendered at both: 2.8x).
RENDER_BYTES_PER_SECOND = {"1080p": 1_250_000, "4k": 3_750_000}
RENDER_SPACE_FACTOR = 3
RENDER_SPACE_SPARE = 1_000_000_000
_RENDERED = re.compile(r"\btotal=(\d+)s res=(\S+)")


class NoRenderSpace(RuntimeError):
    """Too little free disk for this render: nothing was started."""


def expected_render_bytes(db: Session, project: models.VideoProject) -> int:
    """About how large the scene's finished video will be: its newest
    render's size per second at the same resolution when that file is still
    here, else RENDER_BYTES_PER_SECOND."""
    seconds = float(project.target_duration_seconds or 0)
    resolution = _config_of(project).output_resolution
    R = models.Render
    for r in (db.query(R).filter(R.project_id == project.id, R.status == "completed")
              .order_by(R.id.desc()).limit(5)):
        made = _RENDERED.search((r.render_log or "").split("\n", 1)[0])
        path = Path(r.final_video_path) if r.final_video_path else None
        if made and made.group(2) == resolution and int(made.group(1)) > 0 and path and path.is_file():
            return int(path.stat().st_size / int(made.group(1)) * seconds)
    return int(RENDER_BYTES_PER_SECOND.get(resolution, RENDER_BYTES_PER_SECOND["1080p"]) * seconds)


# A lossless working picture, by the picture's shorter side: about three
# times what a real rain take needed (0.32 and 1.29 MB).
LOSSLESS_PICTURE_BYTES = {1080: 1_000_000, 2160: 4_000_000}


def _render_clips(project: models.VideoProject) -> list[Path]:
    """The clips a render repeats: the loop's, then its variations'."""
    k = int(_generated_of(project).get("variants") or 1)
    shots = [_loop_shot(project), *(_variant_shots(project)[:k - 1] if k > 1 else [])]
    return [Path(s.clip_path) for s in shots if s is not None and s.clip_path and Path(s.clip_path).is_file()]


def lossless_bytes(project: models.VideoProject) -> int:
    """About how much room a render's lossless working copies take at once:
    every clip's loop, and the longest clip once more (its first copy, or an
    opening piece)."""
    cfg = _config_of(project)
    slow = max(1.0, cfg.slow_factor) if cfg.source == "video" else 1.0
    pictures = [i.frames for i in map(clip_length, _render_clips(project)) if i is not None]
    if not pictures:
        return 0
    side = min(_dims_for_aspect(project.aspect_ratio, cfg.output_resolution))
    return int((sum(pictures) + max(pictures)) * slow
               * LOSSLESS_PICTURE_BYTES.get(side, LOSSLESS_PICTURE_BYTES[1080]))


def require_render_time(project: models.VideoProject) -> None:
    """Raise RenderTooLong, in plain words, for a video with a timer that
    can't be finished in the time a job has: hours in is too late to say so."""
    cfg = _config_of(project)
    clips = _render_clips(project)
    if cfg.timer == "none" or not clips:
        return
    length = clip_length(clips[0])
    timer_source(float(project.target_duration_seconds or 0), float(length.rate if length else FPS),
                 side=min(_dims_for_aspect(project.aspect_ratio, cfg.output_resolution)))


def require_render_space(db: Session, project: models.VideoProject) -> None:
    """Raise NoRenderSpace, in plain words, unless there's room for
    RENDER_SPACE_FACTOR times the finished video (or for the working copies,
    when they need more) plus RENDER_SPACE_SPARE."""
    finished, working = RENDER_SPACE_FACTOR * expected_render_bytes(db, project), lossless_bytes(project)
    # The lossless copies are gone before the video is put together, except
    # under a timer, which is drawn on them.
    timer = _config_of(project).timer != "none"
    need = (finished + working if timer else max(finished, working)) + RENDER_SPACE_SPARE
    # What a killed render left behind counts as free: this one writes over it.
    folder = storage.render_subdir(project.id)
    free = disk.free_bytes(folder) + render_files.ambient_leftover_bytes(folder)
    if free < need:
        raise NoRenderSpace(disk.message(
            need, free, "Delete scenes, projects or stories you no longer need, make a shorter video, "
                        "or ask for more space."))


def render_scene(db: Session, project_id: int, *, accept_seam: bool = False,
                 batch: bool = False) -> models.Render:
    """Tile the loop clip to the full target duration under the music bed.

    `accept_seam`: the person said a visibly jumping join is OK (POST
    /render?accept_seam=true). Without it, a reading taken here that finds
    a visible jump (seam_mode "auto") stops the render before composing.
    Asked from the page (`batch` False), the render fails with
    SEAM_STOP_MESSAGE and the scene is released. Queued by a batch after
    its loop was made (`batch`), nobody was asked: as when the batch finds
    the jump at generate time, the scene goes back to "planned" with a
    needs_look event, and the render row ends "cancelled" with the reason
    in its error (no failure event, no alert). A batch render also stops
    and asks when the join can't be measured at all (SEAM_UNMEASURED_MESSAGE)."""
    from .pipeline import RenderCancelled, _check_cancel, _music_path_if_any

    def _cancel_requested(render_id: int) -> bool:
        # Asked once a second while each ffmpeg step runs (the Cancel
        # button writes status "cancelled" from another request). A
        # short-lived session from the pool and one primary-key read: cheap
        # next to the ffmpeg step, and the render's own session isn't
        # shared with the watcher thread.
        from ..db import SessionLocal

        probe = SessionLocal()
        try:
            fresh = probe.get(models.Render, render_id)
            return bool(fresh is not None and fresh.status == "cancelled")
        finally:
            probe.close()

    project = db.get(models.VideoProject, project_id)
    if project is None or project.mode != AMBIENT_MODE:
        raise ValueError(f"ambient scene {project_id} not found")
    cfg = _config_of(project)
    shot = _loop_shot(project)
    gen = _generated_of(project)
    k = int(gen.get("variants") or 1)
    extra: list[Path] = []
    problem = None
    if shot is None or not shot.clip_path or not Path(shot.clip_path).exists():
        problem = "Make the loop first, then the full video."
    elif k > 1:
        variants = _variant_shots(project)[:k - 1]
        if len(variants) < k - 1 or any(not v.clip_path or not Path(v.clip_path).exists() for v in variants):
            problem = "Make the loop first, then the full video: some of its clips are missing."
        else:
            extra = [Path(v.clip_path) for v in variants]
    if problem:
        if project.status == "generating" and not db.query(models.Render.id).filter(
                models.Render.project_id == project.id,
                models.Render.status.notin_(("completed", "failed", "cancelled", "expired"))).first():
            # Claimed by the render request: don't leave the scene spinning.
            project.status = "failed"
            db.commit()
        raise ValueError(problem)

    # Tiling is local FFmpeg work: nothing is billed at render time. The
    # provider spend was incurred (and recorded) when the loop was generated.
    # What the claim holds while this render runs ("" once a job took a
    # plain claim over): a seam stop releases the scene only if it still is.
    claim_token = project.claim_token or ""
    render = models.Render(project_id=project.id, status="rendering", estimated_cost=0.0)
    db.add(render)
    project.status = "generating"
    db.flush()
    events.render_event(db, render, project, "started")
    db.commit()
    db.refresh(render)

    try:
        _check_cancel(db, render)
        # Asked again here: a batch never asked, and the disk may have
        # filled while this render waited its turn.
        require_render_time(project)
        require_render_space(db, project)
        # What it counted as free: a killed render's files, not all written over.
        render_files.drop_ambient_leftovers(storage.render_subdir(project.id))
        if cfg.source == "video" and loop_health.unmeasured(project):
            loop_health.measure_quietly(db, project.id)  # local, a few seconds
            db.refresh(project)
        # Cancelled while measuring: that wins over anything the reading says.
        _check_cancel(db, render)
        treatment = seam_treatment(project)
        if not accept_seam and seam_needs_a_look(project, treatment):
            # A reading taken just now (the request's own may have failed,
            # or skipped a variation): don't render an hour of a jumping
            # loop nobody agreed to.
            raise SeamJumpStop(seam_stop_message(treatment), treatment)
        if (not accept_seam and cfg.source == "video" and cfg.seam_mode == "auto"
                and ((batch and treatment["basis"] == "plan") or loop_health.unmeasured(project))):
            # Nobody accepted it and the worker's own reading failed, for the
            # loop clip or for a variation the render repeats (the scene's
            # treatment then rests on the other clips only): the render can't
            # tell whether that clip jumps. Ask, as the page does.
            raise SeamJumpStop(SEAM_UNMEASURED_MESSAGE, treatment)
        seam = float(treatment["blend_seconds"])
        lp = active_loop_point(project) if k == 1 else None
        outputs = compose_ambient(
            AmbientRenderInputs(
                project_id=project.id,
                out_dir=storage.render_subdir(project.id),
                clip_path=Path(shot.clip_path),
                total_seconds=float(project.target_duration_seconds),
                aspect_ratio=project.aspect_ratio,
                crossfade_seconds=seam,
                slow_factor=cfg.slow_factor if cfg.source == "video" else 1.0,
                fade_seconds=cfg.fade_seconds,
                music_path=_music_path_if_any(project) if cfg.music_mood != "none" else None,
                music_volume=float(cfg.music_volume),
                sound_path=(sound_path(project) if cfg.sound != "none" and sound_path(project).exists() else None),
                sound_volume=float(cfg.sound_volume),
                clip_is_periodic=(cfg.source == "image_drift"),
                resolution=cfg.output_resolution,
                extra_clips=extra,
                variety=str(gen.get("variety") or "none"),
                transition_seconds=transition_seconds(cfg),
                overlay_title=cfg.overlay_title,
                title_seconds=cfg.title_seconds,
                watermark=cfg.watermark,
                watermark_position=cfg.watermark_position,
                watermark_opacity=cfg.watermark_opacity,
                timer=cfg.timer,
                timer_position=cfg.timer_position,
                loop_in=float(lp["in"]) if lp else None,
                loop_out=float(lp["out"]) if lp else None,
                loop_usable_end=(float(lp["usable_end"]) if lp and lp.get("usable_end") is not None else None),
                intro=bool(lp and lp.get("intro", True)),
                should_stop=lambda: _cancel_requested(render.id),
            )
        )
        _check_cancel(db, render)
        # Best frame of the loop clip as the thumbnail (YouTube: 1280×720).
        try:
            tw, th = _dims_for_aspect(project.aspect_ratio)
            scale = 1280 / max(tw, th)
            best_frame(Path(shot.clip_path), outputs.thumbnail_path,
                       width=int(tw * scale) // 2 * 2, height=int(th * scale) // 2 * 2)
        except Exception as e:  # noqa: BLE001 — keep compose's default thumbnail
            log.warning("best-frame thumbnail failed: %s", e)
        render_files.finalize(db, render, outputs.final_video_path, outputs.thumbnail_path)
        segs = gen.get("segments") or []
        # Summary line first (it's what the UI shows), ffmpeg tail after.
        render.render_log = (
            f"ambient: clips={len(segs) or 1} variations={k} unit={outputs.unit_seconds:.2f}s "
            f"repeats={outputs.repeats} total={project.target_duration_seconds}s "
            f"res={cfg.output_resolution} overlays={overlay_summary(cfg) or 'none'} "
            f"seam={treatment['verdict'] or ('drift' if treatment['basis'] == 'drift' else 'unmeasured')} "
            f"blend={seam:g}s" + (f" loop={float(lp['in']):g}-{float(lp['out']):g}s" if lp else "")
            + (f" audio={outputs.audio['lufs']}LUFS tp={outputs.audio['true_peak']}dBTP "
               f"lra={outputs.audio['lra']}LU" if outputs.audio else "")
            + (f" audio_note={outputs.audio['warning']}" if outputs.audio and outputs.audio.get("warning") else "")
            + "\n" + outputs.log  # already cut to size, its decisions first (_render_log)
        )
        render.actual_cost = 0.0
        render.status = "completed"
        project.status = "completed"
        events.render_event(db, render, project, "completed")
        db.commit()
        render_files.prune(db, project.id)
        return render
    except (RenderCancelled, RenderStopped):
        # The cancel wrote the scene's status; it may be claimed again by now.
        render.status = "cancelled"
        render.error = ""
        db.commit()
        render_files.drop_ambient_leftovers(storage.render_subdir(project.id))
        return render
    except SeamJumpStop as e:
        # Not a fault (no alert, no retry): the render stops and says why;
        # the scene is free to render again from the page.
        log.info("ambient render of scene %s stopped at the join: %s", project.id, e)
        return _stop_for_seam(db, project, render, e, batch=batch, claim_token=claim_token)
    except Exception as e:  # noqa: BLE001
        log.exception("ambient render failed")
        render.status = "failed"
        render.error = str(e)[:800]
        project.status = "failed"
        events.render_event(db, render, project, "failed", error=str(e))
        db.commit()
        render_files.drop_ambient_leftovers(storage.render_subdir(project.id))
        alerts.render_failed("ambient render", project.id, project.title, str(e))
        raise
