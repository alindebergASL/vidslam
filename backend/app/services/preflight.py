"""Pre-generation quality checks. Run before kicking off a real-provider video job
so the user doesn't burn API budget on a project that's structurally broken."""
from __future__ import annotations

import logging
import os
import tempfile
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.orm import Session

from .. import models
from ..config import get_settings
from . import storage

log = logging.getLogger("avs.preflight")

CheckStatus = Literal["ok", "warn", "fail"]

# ~150 words/min ≈ 2.5 words/sec. Soft cap = 1.2× target duration's worth of words,
# hard cap = 2× — beyond that the TTS will outrun the visuals.
_WORDS_PER_SECOND = 2.5
_LONGEST_SECONDS = 60  # the longest Target length Project settings offers


def _names(xs: list[str]) -> str:
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]


@dataclass
class CheckResult:
    id: str
    label: str
    status: CheckStatus
    message: str
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "status": self.status,
            "message": self.message,
            "detail": self.detail,
        }


def _check_avatar_hero(db: Session, project: models.VideoProject) -> CheckResult:
    avatars: list[models.Avatar] = []
    for cm in project.cast_members:
        if cm.member_kind == "avatar" and cm.avatar is not None:
            avatars.append(cm.avatar)
    if not avatars:
        return CheckResult(
            id="avatar_hero",
            label="Pictures of your characters",
            status="fail",
            message="There is no character in this video yet.",
            detail="Open Project settings and tap a character under Cast. You can make a new one on the Cast page.",
        )
    missing = [a.name for a in avatars if not any(x.asset_type == "hero" for x in a.assets)]
    if missing:
        return CheckResult(
            id="avatar_hero",
            label="Pictures of your characters",
            status="fail",
            message=f"{_names(missing)} {'has' if len(missing) == 1 else 'have'} no main picture.",
            detail="Open Cast, tap the character and add a picture as Main picture.",
        )
    return CheckResult(
        id="avatar_hero",
        label="Pictures of your characters",
        status="ok",
        message="Your character has a main picture." if len(avatars) == 1
        else f"All {len(avatars)} characters have a main picture.",
    )


def _check_script_length(db: Session, project: models.VideoProject) -> CheckResult:
    script = (project.original_script or "").strip()
    if not script:
        return CheckResult(
            id="script_length",
            label="Script length",
            status="fail",
            message="The script is empty.",
            detail="Write what is said in the video in the Original script box.",
        )
    word_count = len([w for w in script.split() if w])
    target = max(project.target_duration_seconds or 25, 5)
    recommended = int(target * _WORDS_PER_SECOND)
    soft_cap = int(recommended * 1.2)
    hard_cap = int(recommended * 2)
    if word_count > hard_cap:
        needed = int(word_count / _WORDS_PER_SECOND)
        return CheckResult(
            id="script_length",
            label="Script length",
            status="fail",
            message=f"The script has {word_count} words. About {recommended} fit in {target} seconds.",
            detail=(
                f"The voice would still be talking when the video ends. Cut the original script to about "
                f"{recommended} words"
                + (f", or set Target length in Project settings above {needed} seconds." if needed < _LONGEST_SECONDS
                   else ".")
            ),
        )
    if word_count > soft_cap:
        return CheckResult(
            id="script_length",
            label="Script length",
            status="warn",
            message=f"The script has {word_count} words. About {recommended} fit comfortably in {target} seconds.",
            detail="The voice may sound rushed. Cut a few sentences, or make the video longer in Project settings.",
        )
    return CheckResult(
        id="script_length",
        label="Script length",
        status="ok",
        message=f"The script has {word_count} words, which fits in {target} seconds.",
    )


def _check_cta(db: Session, project: models.VideoProject) -> CheckResult:
    cta = (project.cta_text or "").strip()
    if cta:
        return CheckResult(
            id="cta_or_disabled",
            label="Closing line",
            status="ok",
            message=f"The video ends with: “{cta[:60]}”.",
        )
    return CheckResult(
        id="cta_or_disabled",
        label="Closing line",
        status="warn",
        message="There is no closing line, so the video ends on the last shot.",
        detail="That is fine if you want it that way. To add one, fill in Closing line in Project settings.",
    )


def _check_providers(db: Session, project: models.VideoProject) -> CheckResult:
    s = get_settings()
    if s.mock_providers:
        return CheckResult(
            id="providers_configured",
            label="AI accounts",
            status="ok",
            message="Practice mode: nothing is paid for.",
        )
    from . import provider_keys

    missing: list[str] = []
    if not provider_keys.has("openrouter"):
        missing.append("OpenRouter")
    if not provider_keys.has("elevenlabs"):
        # ElevenLabs is optional: mock TTS will be used.
        pass
    if missing:
        return CheckResult(
            id="providers_configured",
            label="AI accounts",
            status="fail",
            message=f"There is no key for {_names(missing)} yet, so nothing can be made.",
            detail="Open Settings → API keys and add it.",
        )
    detail_bits = []
    if not provider_keys.has("elevenlabs"):
        detail_bits.append("Without one, an ElevenLabs voice stays silent. Add the key in Settings → API keys, "
                           "or pick another voice model in Settings → Models.")
    if detail_bits:
        return CheckResult(
            id="providers_configured",
            label="AI accounts",
            status="warn",
            message="OpenRouter is connected. There is no key for ElevenLabs.",
            detail=" ".join(detail_bits),
        )
    return CheckResult(
        id="providers_configured",
        label="AI accounts",
        status="ok",
        message="OpenRouter and ElevenLabs are connected.",
    )


def _check_output_writable(db: Session, project: models.VideoProject) -> CheckResult:
    target = storage.render_subdir(project.id)
    try:
        with tempfile.NamedTemporaryFile(dir=target, prefix=".preflight-", delete=True):
            pass
    except OSError:
        log.warning("preflight: can't write to %s", target, exc_info=True)
        return CheckResult(
            id="output_writable",
            label="Space to save the video",
            status="fail",
            message="The video can't be saved right now.",
            detail="Try again in a few minutes. If it keeps happening, the app's storage needs a look.",
        )
    # Bonus: warn on low disk space (< 100 MB).
    try:
        stats = os.statvfs(target)
        free_mb = (stats.f_bavail * stats.f_frsize) / (1024 * 1024)
    except OSError:
        free_mb = -1
    if free_mb >= 0 and free_mb < 100:
        return CheckResult(
            id="output_writable",
            label="Space to save the video",
            status="warn",
            message=f"Only {free_mb:.0f} MB of space is left.",
            detail="A video needs about 5 to 50 MB. Delete projects you no longer need to make room.",
        )
    return CheckResult(
        id="output_writable",
        label="Space to save the video",
        status="ok",
        message="There is room to save the video.",
    )


def _check_models(db: Session, project: models.VideoProject) -> CheckResult:
    """With live providers, a kind whose active model is still a mock/*
    placeholder (nothing chosen in Settings → Models, no OPENROUTER_*_MODEL)
    silently produces placeholder output while the rest is billed."""
    from . import model_registry as reg

    if get_settings().mock_providers:
        return CheckResult(id="models_selected", label="AI models", status="ok",
                           message="Practice mode: test pictures and clips are used.")
    from .content_mode import chat_model

    # The planner that will run (the adult text model in adult mode).
    mocked = {k: (chat_model() if k == "chat" else reg.active_model(k)) for k in ("chat", "video", "image")}
    mocked = {k: m for k, m in mocked.items() if m.startswith("mock/")}
    if not mocked:
        return CheckResult(id="models_selected", label="AI models", status="ok",
                           message="A model is chosen for planning, video and pictures.")
    names = {"chat": "planning", "video": "video", "image": "pictures"}
    blocking = [k for k in mocked if k in ("chat", "video")]
    return CheckResult(
        id="models_selected", label="AI models",
        status="fail" if blocking else "warn",
        message=f"No AI model is chosen yet for {_names([names[k] for k in mocked])}.",
        detail="You would get test results instead of the real thing. Pick one in Settings → Models.",
    )


def _check_voice(db: Session, project: models.VideoProject) -> CheckResult:
    """ElevenLabs needs a voice: the project's own, the avatar's
    (fingerprints.tts_voice_id, as the render picks it), or
    ELEVENLABS_DEFAULT_VOICE_ID.
    Without one the TTS call fails, and the render stops there (before any
    clip is paid for) — so this blocks rather than warns."""
    from . import fingerprints
    from . import model_registry as reg

    s = get_settings()
    source = (project.voiceover_source or "tts").lower()
    if (project.generated_plan_json and source != "silent"
            and fingerprints.voice_source(project) == "silent"):
        # Nothing to say: the render goes ahead without a voice, so no voice
        # is needed. Said here so it is not a surprise in the finished video.
        return CheckResult(id="voice_selected", label="Voice", status="warn",
                           message="The spoken script is empty, so the video is made without a voice. "
                                   "No voiceover is paid for.",
                           detail="Write the spoken script in Voiceover & captions if you want a voice.")
    if source != "tts" or s.mock_providers or reg.provider_for("tts") != "elevenlabs":
        return CheckResult(id="voice_selected", label="Voice", status="ok",
                           message="No voice needs to be chosen for this video.")
    if fingerprints.tts_voice_id(db, project) or s.elevenlabs_default_voice_id:
        return CheckResult(id="voice_selected", label="Voice", status="ok",
                           message="A voice is chosen.")
    return CheckResult(
        id="voice_selected", label="Voice", status="fail",
        message="No voice is chosen, so the voiceover can't be made. "
                "The video would stop before any clip is made.",
        detail="Choose a voice for this video under Audio, or open Cast and give the character one. "
               "Or tap Silent under Audio, or pick another voice model in Settings → Models.",
    )


def run_preflight(db: Session, project: models.VideoProject) -> dict:
    checks = [
        _check_avatar_hero(db, project),
        _check_script_length(db, project),
        _check_cta(db, project),
        _check_providers(db, project),
        _check_models(db, project),
        _check_voice(db, project),
        _check_output_writable(db, project),
    ]
    has_fail = any(c.status == "fail" for c in checks)
    has_warn = any(c.status == "warn" for c in checks)
    return {
        "ok": not has_fail,
        "summary": "fail" if has_fail else ("warn" if has_warn else "ok"),
        "checks": [c.to_dict() for c in checks],
    }
