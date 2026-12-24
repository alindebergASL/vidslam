"""Draft YouTube metadata for a project: title, description, tags,
category and disclosure flags, inside YouTube's documented limits
(title ≤ 100 chars, description ≤ 5000 bytes, tags ≤ 500 chars total,
no '<' or '>' anywhere)."""
from __future__ import annotations

from typing import Optional

from .. import models

TITLE_MAX = 100
DESC_MAX_BYTES = 5000
TAGS_MAX_CHARS = 500
# YouTube category ids: 10 = Music, 22 = People & Blogs (widely used ids;
# verify against videoCategories.list for your region if a call 400s).
CATEGORY_MUSIC = "10"
CATEGORY_PEOPLE = "22"
CATEGORY_ENTERTAINMENT = "24"


def _clean(text: str) -> str:
    return (text or "").replace("<", "‹").replace(">", "›").strip()


def _fit_title(t: str) -> str:
    t = _clean(t)
    return t if len(t) <= TITLE_MAX else t[: TITLE_MAX - 1].rstrip() + "…"


def _fit_desc(d: str) -> str:
    d = _clean(d)
    b = d.encode("utf-8")
    if len(b) <= DESC_MAX_BYTES:
        return d
    return b[: DESC_MAX_BYTES - 3].decode("utf-8", "ignore") + "…"


def fit_tags(tags: list[str]) -> list[str]:
    """De-duplicate and keep tags while the YouTube total stays ≤ 500 chars
    (commas count; a tag with a space counts as quoted)."""
    out, total, seen = [], 0, set()
    for t in tags:
        t = _clean(t).replace(",", " ")[:100]
        if not t or t.lower() in seen:
            continue
        cost = len(t) + (2 if " " in t else 0) + (1 if out else 0)
        if total + cost > TAGS_MAX_CHARS:
            break
        out.append(t)
        seen.add(t.lower())
        total += cost
    return out


def _hours(seconds: int) -> str:
    if seconds >= 3600 and seconds % 3600 == 0:
        h = seconds // 3600
        return f"{h} Hour{'s' if h > 1 else ''}"
    if seconds >= 3600:
        return f"{seconds / 3600:.1f} Hours"
    return f"{max(1, round(seconds / 60))} Minutes"


def draft(project: models.VideoProject, render: Optional[models.Render] = None) -> dict:
    """The draft for `project`; with `render`, for that render (its own
    script and opening, e.g. a hook-lab variant's)."""
    if project.mode == "ambient_loop":
        return _ambient(project)
    if project.mode == "story_video":
        return _story(project, render)
    return _storyboard(project, render)


def _ambient(project: models.VideoProject) -> dict:
    from ..schemas.ambient import AmbientConfig
    from .ambient import _MOOD_BY_ID, _PRESET_BY_ID

    cfg = AmbientConfig.model_validate(project.ambient_config_json or {})
    preset = _PRESET_BY_ID.get(cfg.scene_preset)
    mood = _MOOD_BY_ID.get(cfg.music_mood)
    scene = preset.label if preset and preset.id != "custom" else (project.title or "Ambient Scene")
    length = _hours(int(project.target_duration_seconds))
    music_label = (mood.label if mood and mood.id != "none" else "")
    uses = "Sleep, Relaxation, Meditation & Study"
    res = " 4K" if cfg.output_resolution == "4k" else ""
    title = f"{scene}{res} — {length}" + (f" of {music_label} Music" if music_label else " Ambience") + f" for {uses}"
    if len(title) > TITLE_MAX:
        title = f"{scene}{res} — {length} Ambience for Sleep & Relaxation"
    lines = [
        f"{length} of {scene.lower()} ambience" + (f" with soft {music_label.lower()} music." if music_label else "."),
        (preset.prompt if preset and preset.prompt else cfg.scene_prompt) or "",
        "",
        "Perfect for: sleep · relaxation · meditation · yoga · spa · study · focus · background ambience.",
        "",
        "🌿 Seamlessly looped, no ads in the middle, gentle fade in and out.",
        "",
        "This video's visuals and music were created with AI.",
    ]
    tags = [scene, f"{scene} ambience", f"{length.lower()} {scene.lower()}", "ambient", "relaxing",
            "sleep music" if music_label else "sleep sounds", "relaxation", "meditation", "spa",
            "study music", "calm", "background ambience", "nature sounds"]
    if music_label:
        tags.insert(2, f"{music_label} music")
    if res:
        tags.append("4K")
    return {
        "title": _fit_title(title),
        "description": _fit_desc("\n".join(lines)),
        "tags": fit_tags(tags),
        "category_id": CATEGORY_MUSIC if music_label else CATEGORY_PEOPLE,
        "contains_synthetic_media": True,
        "made_for_kids": False,
    }


# What a story is called, by its style (sound_studio.STYLES).
_STORY_WORDS = {"sleep": "sleep story", "whisper": "whispered story", "asmr": "ASMR story", "cozy": "cozy story",
                "spooky": "spooky story", "meditation": "guided meditation", "romance": "romance story",
                "drama": "audio drama", "adventure": "adventure story"}
CHILD_NOTE = ("A child is in this story. That alone doesn't make it for kids: say yes if children are who you "
              "made it for.")
ADULT_NOTE = ("This story is written for adults. YouTube removes sexual audio, and a romantic one may need its age "
              "limit switched on in YouTube Studio. It uploads as private so you can check it there first.")


def _length(seconds: int) -> str:
    h, m = divmod(max(1, round(seconds / 60)), 60)
    parts = [f"{n} {word}{'' if n == 1 else 's'}" for n, word in ((h, "hour"), (m, "minute")) if n]
    return " and ".join(parts)


def _story(project: models.VideoProject, render: Optional[models.Render]) -> dict:
    """A story's video, from what that version was made of. Whether it is
    made for kids is never guessed (None): the person has to say."""
    from .story_video import youtube_chapters

    if render is None:
        render = max((r for r in project.renders if r.status == "completed"), key=lambda r: r.id, default=None)
    comp = (render.composition_json or {}) if render is not None else {}
    total = float(comp.get("duration_seconds") or project.target_duration_seconds or 0)
    title = comp.get("story_title") or project.title or "A story"
    style = str(comp.get("style") or "")
    what = _STORY_WORDS.get(style, "ASMR story" if comp.get("story_kind") == "asmr" else "audio story")
    lines = [f"{title}: {'an' if what[0] in 'aeiouA' else 'a'} {what} to listen to, {_length(int(total))} long."]
    chapters = youtube_chapters(comp.get("chapters") or [], total)
    if chapters:
        lines += ["", "Chapters", *chapters]
    lines += ["", "The voices, sounds and pictures in this video were made with AI."]
    who = comp.get("audience") or {}
    words = [w.strip(".,!?:;'\"").lower() for w in title.split()]
    return {
        "title": _fit_title(title),
        "description": _fit_desc("\n".join(lines)),
        "tags": fit_tags([what, "audio story", "storytelling", "narrated story", *[w for w in words if len(w) > 3]]),
        "category_id": CATEGORY_ENTERTAINMENT,
        "contains_synthetic_media": True,
        "made_for_kids": None,
        "notes": [n for n, on in ((ADULT_NOTE, who.get("adult")), (CHILD_NOTE, who.get("child"))) if on],
    }


def _render_script(project: models.VideoProject, render: Optional[models.Render]) -> tuple[str, str]:
    """(hook, script) the render was made with: its composition_json when
    recorded (a variant's own opening), else the project's current plan."""
    from .hook_lab import plan_hook

    comp = (render.composition_json or {}) if render is not None else {}
    plan = project.generated_plan_json or {}
    if comp.get("script"):
        script = str(comp["script"])
        hook = str(comp.get("hook") or "") or plan_hook({"cleaned_voice_script": script})
        return hook, script
    if comp.get("spoken_unknown"):
        # Re-composed over an older voiceover whose words aren't recorded:
        # the plan's (edited, unspoken) script would describe the wrong words.
        return "", ""
    script = plan.get("cleaned_voice_script") or project.original_script or ""
    return plan_hook({**plan, "cleaned_voice_script": script}), script


def _storyboard(project: models.VideoProject, render: Optional[models.Render] = None) -> dict:
    from .hook_lab import first_sentence, rest_of_script

    plan = project.generated_plan_json or {}
    hook, script = _render_script(project, render)
    disclosure = plan.get("disclosure_text") or project.disclosure_text or "AI-generated video"
    # The hook opens the description once: the script follows without its
    # first sentence when that sentence is the hook (it usually is).
    body = script
    opening = first_sentence(script).strip()
    if hook and opening in (hook.strip(), hook.strip() + "."):
        # An opening typed without end punctuation is voiced with a period:
        # the description shows that sentence, and the body starts after it.
        hook, body = opening, rest_of_script(script)
    elif hook and script.strip().startswith(hook.strip()):
        body = script.strip()[len(hook.strip()):].lstrip(" .!?…").strip()
    lines = [hook, "", body] if hook else [script]
    if project.cta_text:
        lines += ["", project.cta_text]
    lines += ["", f"{disclosure}."]
    text = "\n".join(ln for ln in lines if ln is not None)
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    words = [w.strip(".,!?").lower() for w in (project.title or "").split() if len(w) > 3]
    return {
        "title": _fit_title(project.title or hook or "New video"),
        "description": _fit_desc(text),
        "tags": fit_tags(words + ["shorts" if project.aspect_ratio == "9:16" else "video", "ai video"]),
        "category_id": CATEGORY_PEOPLE,
        "contains_synthetic_media": True,
        "made_for_kids": False,
    }
