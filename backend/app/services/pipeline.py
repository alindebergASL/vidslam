from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence, Union

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from .. import models
from ..config import get_settings
from ..db import SessionLocal
from ..providers import (
    get_chat,
    get_tts,
    get_video,
    provider_label,
    routes_per_model,
    uses_webhooks,
)
from ..providers.base import CastContext, ImageRef
from ..providers.refusals import ContentRefused, is_content_refusal, is_refusal_text
from ..schemas.storyboard import StoryboardPlan
from . import alerts, caption_timing, events, fingerprints, render_files, storage, takes
from .captions import CaptionTiming, chunks_to_timed
from .image_ops import NOBODY
from .model_registry import active_model as _active_model
from .prompting import effective_negative
from .renderer import RenderInputs, RenderOutputs, compose
from .safety import UnsafeScriptError

log = logging.getLogger("avs.pipeline")
settings = get_settings()


# ---------- helpers ----------


def _build_cast_context(db: Session, project: models.VideoProject) -> CastContext:
    avatars_payload = []
    ingredients_payload = []
    for cm in project.cast_members:
        if cm.member_kind == "avatar" and cm.avatar is not None:
            a = cm.avatar
            refs = [
                {"url": storage.public_url_for_token(asset.public_token), "type": asset.asset_type}
                for asset in a.assets[:6]
            ]
            avatars_payload.append(
                {
                    "name": a.name,
                    "role": cm.role,
                    "persona": a.persona,
                    "visual_identity": a.visual_identity,
                    "asset_types": sorted({asset.asset_type for asset in a.assets}),
                    "refs": refs,
                }
            )
        elif cm.member_kind == "ingredient" and cm.ingredient is not None:
            i = cm.ingredient
            refs = [
                {"url": storage.public_url_for_token(asset.public_token), "type": asset.asset_type}
                for asset in i.assets[:6]
            ]
            ingredients_payload.append(
                {
                    "name": i.name,
                    "kind": i.kind,
                    "visual_identity": i.visual_identity,
                    "refs": refs,
                }
            )
    return CastContext(avatars=avatars_payload, ingredients=ingredients_payload)


def _project_dict(project: models.VideoProject) -> dict:
    return {
        "title": project.title,
        "mode": project.mode,
        "aspect_ratio": project.aspect_ratio,
        "target_duration_seconds": project.target_duration_seconds,
        "cta_text": project.cta_text,
        "caption_style": project.caption_style,
        "include_disclosure": project.include_disclosure,
        "disclosure_text": project.disclosure_text,
        "creative_direction": project.creative_direction,
        "original_script": project.original_script,
    }


def _brand_kit_for(db: Session, project: models.VideoProject) -> Optional[models.BrandKit]:
    if not project.brand_kit_id:
        return None
    return db.get(models.BrandKit, project.brand_kit_id)


def _disclosure_for(
    project: models.VideoProject,
    plan: StoryboardPlan,
    brand: Optional[models.BrandKit] = None,
) -> Optional[str]:
    """Burn-in disclosure precedence: project override → brand kit → planner → default.
    Returns None when the project disables the overlay."""
    if not project.include_disclosure:
        return None
    return (
        (project.disclosure_text or "").strip()
        or (brand.default_disclosure_text.strip() if brand and brand.default_disclosure_text else "")
        or (plan.disclosure_text or "").strip()
        or "AI-generated virtual creator"
    )


def _pname(provider) -> str:
    """The adapter's class name for the provider-call log (not the safety wrapper's)."""
    from ..providers.registry import unwrap

    return type(unwrap(provider)).__name__


def _log_provider_call(
    db: Session,
    *,
    project_id: Optional[int],
    provider: str,
    endpoint: str,
    request_summary: dict,
    response_summary: dict,
    status: str = "ok",
) -> None:
    db.add(
        models.ProviderLog(
            project_id=project_id,
            provider=provider,
            endpoint=endpoint,
            request_summary_json=request_summary,
            response_summary_json=response_summary,
            status=status,
        )
    )
    db.commit()
    if status == "error":
        alerts.provider_error(provider, endpoint, str((response_summary or {}).get("error", "")))


def _resolve_model(db: Session, model: str) -> str:
    """Expand a `custom:<id>` selector to the trained model's
    `provider_model_id`. Studio + (eventually) shot pipelines surface user-
    trained LoRAs as `custom:<CustomModel.id>` in their dropdowns; the
    underlying provider needs the real adapter id (a Replicate version
    hash or, in mock mode, a deterministic `mock/<digest>`). Untrained
    model strings pass through unchanged."""
    if not model.startswith("custom:"):
        return model
    try:
        cm_id = int(model.split(":", 1)[1])
    except (IndexError, ValueError):
        return model
    cm = db.get(models.CustomModel, cm_id)
    if cm is None or cm.status != "completed" or not cm.provider_model_id:
        # Caller asked for a trained model that no longer applies; fall
        # back to the unresolved string so the provider raises a clean
        # error instead of silently using the wrong adapter.
        return model
    return cm.provider_model_id


def _resolve_references_for_shot(
    db: Session, project: models.VideoProject, shot: models.VideoShot
) -> list[ImageRef]:
    """Convert per-shot reference_asset_ids (or fall back to all project cast assets) → ImageRefs."""
    # Shots keep asset-id order (what IN() gave before): a frame_images shot
    # pins refs[0] as its first frame, and the shot picker shows no order.
    return _asset_refs(db, reference_asset_ids(project, shot))


def reference_asset_ids(project: models.VideoProject, shot: models.VideoShot) -> list[int]:
    """The asset ids a shot's clip is made with: its own picks, else the
    first two pictures of each Cast member; sorted."""
    asset_ids: list = list(shot.reference_asset_ids_json or [])
    if not asset_ids:
        for cm in project.cast_members:
            owner = cm.avatar if cm.member_kind == "avatar" else cm.ingredient
            if owner is None:
                continue
            for a in owner.assets[:2]:
                asset_ids.append(a.id)
    return sorted(_asset_ids(asset_ids))


def _asset_ids(raw) -> list[int]:
    """Stored asset ids as ints (an API client may have stored "12")."""
    out = []
    for x in raw or []:
        text = str(x).strip()
        if text.isascii() and text.isdecimal():
            out.append(int(text))
    return out


def _asset_refs(db: Session, asset_ids: list) -> list[ImageRef]:
    """Assets as reference pictures, in the order given (Studio: the order
    the user picked them; IN() returns database order), each with its role
    (a Cast character, or an ingredient's kind) and name."""
    ids = _asset_ids(asset_ids)
    if not ids:
        return []
    rows = {r.id: r for r in db.query(models.Asset).filter(models.Asset.id.in_(ids)).all()}
    from .content_mode import adult_ok_avatars

    marked = adult_ok_avatars()
    refs: list[ImageRef] = []
    for aid in dict.fromkeys(ids):
        row = rows.get(aid)
        if row is None:
            continue
        role, name = "character" if row.owner_kind == "avatar" else "scene", ""
        if row.owner_kind == "avatar" and row.asset_type == "logo":
            role = "object"  # a character's logo is a thing to include, not a likeness
        if row.owner_kind == "avatar" and row.avatar is not None:
            name = row.avatar.name if role == "character" else f"{row.avatar.name}'s logo"
        elif row.owner_kind == "ingredient" and row.ingredient is not None:
            role = {"scene": "scene", "style": "style", "object": "object", "prop": "object"}.get(
                row.ingredient.kind, "scene")
            name = row.ingredient.name
        refs.append(ImageRef(url=storage.public_url_for_token(row.public_token),
                             role=role, name=name,  # type: ignore[arg-type]
                             adult_ok=role == "character" and _exempt_asset(row, marked)))
    return refs


def _exempt_asset(asset: Optional[models.Asset], marked: Mapping[int, AbstractSet[int]]) -> bool:
    """Whether a Cast picture counts as its marked character ("adult content
    allowed"): a non-logo picture on a marked character's card that the
    safety check looked at when the character was ticked (`marked` is
    content_mode.adult_ok_avatars(): only ticks that still hold, each with
    the pictures checked). How the picture was made doesn't matter. One
    added to the card since keeps the filter until it is checked."""
    if asset is None or asset.owner_kind != "avatar" or asset.asset_type == "logo" or asset.avatar_id is None:
        return False
    return asset.id in marked.get(asset.avatar_id, ())


def cast_avatar_of(asset: Optional[models.Asset]) -> Optional[int]:
    """The Cast character a picture shows: any non-logo picture on their
    card. None for a logo or an ingredient's picture."""
    if asset is None or asset.owner_kind != "avatar" or asset.asset_type == "logo" or asset.avatar_id is None:
        return None
    return int(asset.avatar_id)


def avatar_adult_ok(avatar_id: Optional[int], asset_id: Optional[int],
                    marked: Mapping[int, AbstractSet[int]]) -> bool:
    """Whether a copy of a Cast picture (a cutout, an upscale, an ambient
    scene's picture) skips the forced content filter: the picture it was
    made from is one the tick covers (as _exempt_asset). Not when that
    picture isn't known or was deleted since."""
    return avatar_id is not None and asset_id is not None and asset_id in marked.get(avatar_id, ())


def studio_cast_source(db: Session, job: Optional[models.AssetGenerationJob],
                       marked: Optional[Mapping[int, AbstractSet[int]]] = None) -> tuple[Optional[int], Optional[int]]:
    """(the Cast character a Studio picture shows, the card picture it was
    made from) when it is a copy of one of their pictures, else (None,
    None): a picture made in Studio is a new picture, not the
    character's. A copy is a cutout or upscale of the picture, or a saved
    frame ("extract_frame") of a clip animated from it or made with it as a
    reference, followed back through each step (a cutout of a frame of a
    clip animated from an upscale of the picture still counts). Clips made
    from other clips are followed back too: a continuation ("Continue this
    clip": a clip animated from a saved last frame) leads to the clip it
    continues, however many continuations deep, and joined clips
    ("join_clips") to every clip they join, so a frame of a join is a copy
    of every Cast picture any of its clips was made from (whichever clip it
    shows). A video uploaded as a clip ("upload_video") is like a frame of
    an uploaded video: its owner, with no picture. When the starting
    picture was deleted since, the picture is None (never covered by a
    tick) and whose it was comes from the step: a cutout's owner (copied
    from its source), what a clip recorded when the picture was deleted
    (_deleted_picture), else the clip's owner when a character, else
    UNKNOWN_CAST, so a frame of a clip whose picture is gone keeps the
    filter whoever owns the clip (also a join whose clip can't be found).
    A frame of a clip made from more than one Cast picture: with `marked`
    (the ticks now, content_mode.adult_ok_avatars()), the first of them a
    tick doesn't cover (so the filter stays on), else the first; without,
    the first one's character with no picture, which keeps the filter
    whatever the ticks say later. A frame of an uploaded video has no
    source: its owner, with no picture. A frame of a clip made from a
    prompt alone is a new picture."""
    found = list(dict.fromkeys(_cast_sources(db, job)))
    if not found:
        return None, None
    if len(found) == 1:
        return found[0]
    if marked is None:
        return found[0][0], None
    return next((x for x in found if not avatar_adult_ok(*x, marked)), found[0])


def _owner_avatar(job: models.AssetGenerationJob) -> list[tuple[int, Optional[int]]]:
    """The owner as a source with no picture: their character, or nobody's
    for a scene or object. An owner that is neither (a result made for
    nobody) isn't known: UNKNOWN_CAST, so the filter stays on."""
    if job.owner_kind == "ingredient":
        return []
    if job.owner_kind == "avatar" and job.owner_id is not None:
        return [(int(job.owner_id), None)]
    return [(UNKNOWN_CAST, None)]


def _unknown(job: models.AssetGenerationJob) -> list[tuple[int, Optional[int]]]:
    """A source of `job` that can't be found: its owner when a character,
    else UNKNOWN_CAST (the filter stays on either way)."""
    return _owner_avatar(job) or [(UNKNOWN_CAST, None)]


# A Cast character no longer known (studio_cast_source): a clip's starting
# or reference picture that is gone with nothing recorded about it, on a
# clip whose owner isn't a character (a scene's clip may start from
# anyone's Cast picture). Never an avatar's id and never covered by a tick:
# frames of the clip keep the content filter, sent as a character's.
UNKNOWN_CAST = 0
# options_json of a Studio clip: {"<asset id>": the character whose Cast
# picture it was, or None} for each picture it was made from that has been
# deleted since (remember_deleted_pictures).
DELETED_PICTURES = "deleted_pictures"


def disown_results(db: Session, avatar_id: int) -> None:
    """Call when a character is deleted: its Studio results stay, made for
    nobody, so they can still be run again and a character that is given
    the same id later doesn't inherit them. The content filter sees them
    as before (a character's picture nobody's mark covers). `updated_at`
    is kept: the sweepers read it as activity. Committed with the delete."""
    Job = models.AssetGenerationJob
    db.query(Job).filter(Job.owner_kind == "avatar", Job.owner_id == avatar_id).update(
        {Job.owner_kind: NOBODY, Job.owner_id: 0, Job.updated_at: Job.updated_at}, synchronize_session=False)


def release_saved_results(db: Session, asset_ids: list[int]) -> None:
    """Call before Cast pictures are deleted: a Studio result saved as one
    of them goes back to plain "completed" (savable again); its link would
    otherwise refuse the delete. Flushed, so it runs first; committed with
    the delete."""
    if not asset_ids:
        return
    Job = models.AssetGenerationJob
    for job in db.query(Job).filter(Job.result_asset_id.in_(asset_ids)).all():
        job.result_asset_id = None
        if job.status == "saved":
            job.status = "completed"
    db.flush()


def remember_deleted_pictures(db: Session, assets: list[models.Asset]) -> None:
    """Call before `assets` are deleted: every Studio clip animated from one
    of them or made with one as a reference records whose Cast picture it
    was (None: not a Cast picture), so its frames are still that
    character's picture once it is gone (_deleted_picture). And every
    result made from one (a clip, a change, a cutout, an upscale) records
    the Studio result the picture was saved from (None: an upload), so the
    words behind it are still read (picture_change.history). Committed with
    the delete."""
    from .picture_change import DELETED_SOURCES

    gone = {int(a.id): a for a in assets if a.id is not None}
    if not gone:
        return
    Job = models.AssetGenerationJob
    made = (db.query(Job)
            .filter(or_(Job.source_asset_id.in_(list(gone)),
                        and_(Job.output_kind == "video_clip",
                             or_(Job.first_frame_asset_id.in_(list(gone)), Job.reference_asset_ids_json.is_not(None)))))
            .all())

    def noted(options: dict, key: str, new: dict) -> None:
        # The first note for an id stands: SQLite gives a deleted picture's id
        # to a later one, which this result wasn't made from.
        record = options.get(key)
        options[key] = {**new, **(record if isinstance(record, dict) else {})}

    for job in made:
        options = dict(job.options_json or {})
        clip = [x for x in dict.fromkeys([job.first_frame_asset_id, *_asset_ids(job.reference_asset_ids_json)])
                if x in gone] if job.output_kind == "video_clip" else []
        used = clip + [x for x in [job.source_asset_id] if x in gone]
        if not used:
            continue
        if clip:
            noted(options, DELETED_PICTURES, {str(x): cast_avatar_of(gone[x]) for x in clip})
        noted(options, DELETED_SOURCES, {str(x): gone[x].generation_job_id for x in used})
        job.options_json = options
    # A storyboard shot starting from one keeps saying so (its clip is still
    # made from it), but never finds another picture under that id.
    for shot in db.query(models.VideoShot).filter(models.VideoShot.first_frame_asset_id.in_(list(gone))):
        shot.first_frame_asset_id = -int(shot.first_frame_asset_id or 0)


def _deleted_picture(clip: models.AssetGenerationJob, asset_id: int) -> list[tuple[int, Optional[int]]]:
    """Whose Cast picture the deleted picture `asset_id` a clip was made
    from was, with no picture (never covered by a tick): as the clip
    recorded when it was deleted (none when it wasn't a Cast picture), else
    the clip's owner when a character, else UNKNOWN_CAST."""
    record = (clip.options_json or {}).get(DELETED_PICTURES)
    if isinstance(record, dict) and str(asset_id) in record:
        avatar_id = record[str(asset_id)]
        ok = isinstance(avatar_id, int) and not isinstance(avatar_id, bool)
        return [(avatar_id, None)] if ok else []
    return _unknown(clip)


# One step back from a Studio result (_steps): Cast pictures found there
# (a list of (character, card picture or None)), or a Studio job to follow
# back next.
_Step = Union[list[tuple[int, Optional[int]]], models.AssetGenerationJob]


def _cast_sources(db: Session, job: Optional[models.AssetGenerationJob]) -> list[tuple[int, Optional[int]]]:
    """Every (character, card picture or None) a Studio result is a copy
    of (studio_cast_source), in order. Followed back one step at a time
    from a list of steps still to take (not by recursion: a clip continued
    hundreds of times is followed to its start), each Studio job once (a
    clip joined twice, or a loop, is looked at once)."""
    found: list[tuple[int, Optional[int]]] = []
    seen: set[int] = set()
    todo: list[Optional[_Step]] = [job]  # the next step is the last one
    while todo:
        step = todo.pop()
        if isinstance(step, list):
            found += step
        elif step is not None and step.id not in seen:
            seen.add(step.id)
            todo += reversed(_steps(db, step))
    return found


def _steps(db: Session, job: models.AssetGenerationJob) -> list[_Step]:
    """What one Studio result is a copy of, in order (_Step)."""
    if job.output_kind == "video_clip":
        return _clip_steps(db, job)
    if not job.operation:
        return []  # made in Studio: a new picture
    if job.source_asset_id:
        asset = db.get(models.Asset, job.source_asset_id)
        if asset is not None:
            avatar_id = cast_avatar_of(asset)
            return [[(avatar_id, int(asset.id))]] if avatar_id is not None else []
    elif job.source_job_id:
        src = db.get(models.AssetGenerationJob, job.source_job_id)
        if src is not None:
            return [src]
    # The source is gone (its owner was copied from it), or it has none (a
    # frame of an uploaded video, an uploaded photo): the owner, no picture.
    return [_owner_avatar(job)]


def _clip_steps(db: Session, clip: models.AssetGenerationJob) -> list[_Step]:
    """The Cast pictures a clip was made from (its frames are copies of
    them). A generated clip: the picture it was animated from (a Studio
    picture is followed back: a continuation's saved last frame leads to
    the clip it continues) and its character reference pictures; a picture
    deleted since: _deleted_picture. Joined clips: every clip they join (a
    clip that can't be found: _unknown). A video uploaded as a clip: its
    owner, with no picture. Any other clip made here: _unknown."""
    from . import video_ops

    Job = models.AssetGenerationJob
    if clip.operation == video_ops.JOIN_OP:
        ids, _transition, _crossfade = video_ops.join_options(clip)
        steps: list[_Step] = []
        for i in dict.fromkeys(ids):
            src = db.get(Job, i)  # tombstones keep their sources
            steps.append(src if src is not None else _unknown(clip))
        return steps or [_unknown(clip)]
    if clip.operation == video_ops.UPLOAD_OP:
        return [_owner_avatar(clip)]
    if clip.operation:
        return [_unknown(clip)]
    steps = []
    if clip.first_frame_job_id:
        src = db.get(Job, clip.first_frame_job_id)  # tombstones keep their sources
        steps.append(src if src is not None else _unknown(clip))
    elif clip.first_frame_asset_id:
        asset = db.get(models.Asset, clip.first_frame_asset_id)
        if asset is None:
            steps.append(_deleted_picture(clip, clip.first_frame_asset_id))
        elif (avatar_id := cast_avatar_of(asset)) is not None:
            steps.append([(avatar_id, int(asset.id))])
    ids = _asset_ids(clip.reference_asset_ids_json)
    if ids:
        rows = {r.id: r for r in db.query(models.Asset).filter(models.Asset.id.in_(ids)).all()}
        for aid in dict.fromkeys(ids):
            row = rows.get(aid)
            if row is None:
                steps.append(_deleted_picture(clip, aid))
            elif (avatar_id := cast_avatar_of(row)) is not None:
                steps.append([(avatar_id, int(row.id))])
    return steps


# ---------- public entry points ----------


def _check_plan(plan: StoryboardPlan) -> None:
    """The planner's own output gets the minors checks too (in adult mode a
    permissive model plans): every shot prompt, with its avoid list, and
    the spoken script."""
    from .safety import check_prompt, check_script

    check_script(plan.cleaned_voice_script or "")
    check_script(plan.hook or "")  # normally the script's first sentence (the schema sees to it)
    for shot in plan.shots:
        check_prompt(shot.visual_prompt or "")
    # The AI safety check, once per distinct shot prompt (fills its cache,
    # so the clip calls later are hits), and on the script when it's sexual.
    # An avoid list that removes signs of adulthood (steers_young) always
    # gets the AI check, which sees the avoid list, and is refused when the
    # check can't run: no refusal on the words alone ("wrinkled sheets",
    # "men in background").
    from .minor_check import check_generation

    seen: set[tuple[str, str]] = set()
    for shot in plan.shots:
        key = (shot.visual_prompt or "", effective_negative("video", shot.negative_prompt or ""))
        if key[0].strip() and key not in seen:
            seen.add(key)
            check_generation(key[0], key[1], kind="video")
    check_generation(plan.cleaned_voice_script or "", kind="script")
    # A clean deployment: no explicit words in the video, whatever the
    # planner wrote.
    from . import explicit_check

    if explicit_check.active():
        explicit_check.check(*explicit_check.plan_texts(plan.model_dump()))


def _check_kept_edits(project: models.VideoProject) -> None:
    """"Keep my edits" keeps the Voiceover & captions card's words and the
    shots' captions over the new plan: on a clean deployment they get the
    explicit-content check too (they may have been saved before it)."""
    from . import explicit_check

    if not explicit_check.active():
        return
    old = project.generated_plan_json or {}
    kept = {k: old[k] for k in ("cleaned_voice_script", "hook", "end_card_text", "caption_chunks") if k in old}
    explicit_check.check(*explicit_check.plan_texts(kept),
                         "\n".join(s.caption_text or "" for s in project.shots))


def claim_held(db: Session, project_id: int, claim: str, token: Optional[str] = None) -> bool:
    """Whether the claim the API made when it queued this job still holds:
    the project is still `claim` and, when the job carries a token, it is
    still this claim's token. Not when the claim was cancelled, replaced by
    a newer one, or given up by the sweeper while the job waited in the
    queue: the job then does nothing (and pays for nothing)."""
    row = (db.query(models.VideoProject.status, models.VideoProject.claim_token)
           .filter(models.VideoProject.id == project_id).first())
    if row is None or row[0] != claim or (token and row[1] != token):
        log.info("project %s is no longer claimed by this job (%s, now %s); skipping it",
                 project_id, claim, row[0] if row else "gone")
        return False
    return True


# A hook-lab "Make videos" claim: its token starts with this, then the
# status the project goes back to, then the random part (dropped once the
# job takes the claim over). The project page and the sweeper read it, so
# the claim never ends as "cancelled" or "failed" on a finished video.
HOOK_CLAIM = "hl:"
_HOOK_PREVIOUS = ("draft", "planned", "completed", "failed", "cancelled")


def hook_claim_token(previous: str) -> str:
    import secrets

    return f"{HOOK_CLAIM}{previous}:{secrets.token_hex(12)}"


def hook_claim_previous(token: Optional[str]) -> Optional[str]:
    """The status a hook-lab claim goes back to; None when `token` is not
    a hook-lab claim's."""
    if not token or not token.startswith(HOOK_CLAIM):
        return None
    previous = token[len(HOOK_CLAIM):].split(":", 1)[0]
    return previous if previous in _HOOK_PREVIOUS else "completed"


def claim_marker(token: Optional[str]) -> str:
    """What claim_token holds once a job took the claim with `token` over."""
    previous = hook_claim_previous(token)
    return f"{HOOK_CLAIM}{previous}:" if previous else ""


def consume_claim(db: Session, project_id: int, claim: str, token: Optional[str]) -> bool:
    """Take over the claim atomically (conditional UPDATE, not committed:
    the caller commits it together with its first write). After this a
    cancel can no longer release the claim, and a second entry with the
    same token can't start. Without a token (older queue entries) it only
    checks the status. A hook-lab claim keeps its marker (without the
    random part), so it is still known as one while its job runs."""
    if not token:
        return claim_held(db, project_id, claim)
    done = (db.query(models.VideoProject)
            .filter(models.VideoProject.id == project_id, models.VideoProject.status == claim,
                    models.VideoProject.claim_token == token)
            .update({"claim_token": claim_marker(token)}, synchronize_session=False))
    if done != 1:
        log.info("project %s claim %s was cancelled or replaced; skipping its job", project_id, claim)
        return False
    return True


def generate_plan(
    db: Session, project_id: int, *, preserve_edits: bool = False, claim: Optional[str] = None,
    claim_token: Optional[str] = None,
) -> Optional[StoryboardPlan]:
    """`claim` / `claim_token`: the claim the API made ("planning"). When it
    no longer holds, nothing is done and None is returned. The claim stays
    cancellable while the planner runs; the plan is only written if it
    still holds then (consumed in the same commit), so a cancelled or
    replaced run never overwrites the project."""
    if claim and not claim_held(db, project_id, claim, claim_token):
        return None
    project = db.get(models.VideoProject, project_id)
    if project is None:
        raise ValueError(f"project {project_id} not found")
    project.status = "planning"
    events.plan_event(db, project, "started")
    db.commit()

    chat = None
    try:
        chat = get_chat()
        cast = _build_cast_context(db, project)
        plan = chat.generate_storyboard(project=_project_dict(project), cast=cast)
        _check_plan(plan)
        if preserve_edits:
            _check_kept_edits(project)
    except Exception as e:  # noqa: BLE001
        db.rollback()
        # Cancelled (or replaced) while the planner ran: leave that state.
        if not claim or consume_claim(db, project_id, claim, claim_token):
            project = db.get(models.VideoProject, project_id)
            project.status = "failed"
            events.plan_event(db, project, "failed", error=str(e))
        db.commit()
        _log_provider_call(
            db,
            project_id=project.id,
            provider=type(chat).__name__ if chat is not None else "chat",
            endpoint="generate_storyboard",
            request_summary={"title": project.title, "mode": project.mode},
            response_summary={"error": str(e)[:500]},
            status="error",
        )
        raise

    # Publish only if the claim still holds, in the same commit as the plan.
    db.rollback()
    if claim and not consume_claim(db, project_id, claim, claim_token):
        db.rollback()
        return None
    project = db.get(models.VideoProject, project_id)
    new_plan = plan.model_dump()
    old_plan = project.generated_plan_json or {}
    if preserve_edits and old_plan:
        # "Keep my edits" keeps what the Voiceover & captions card edits:
        # the spoken script, its opening line (hook), the end-card text and
        # the captions.
        for key in ("cleaned_voice_script", "hook", "end_card_text", "caption_chunks"):
            if key in old_plan:
                new_plan[key] = old_plan[key]
        if "cleaned_voice_script" in old_plan and not str(old_plan.get("hook") or "").strip():
            # A plan from before the hook was stored: its hook is the kept
            # script's first sentence, not the new planner's.
            from .hook_lab import first_sentence

            new_plan["hook"] = first_sentence(str(old_plan.get("cleaned_voice_script") or ""))
    project.generated_plan_json = new_plan
    project.status = "planned"

    # Reconcile shots against the new plan.
    #
    # When `preserve_edits` is set we keep user-editable fields (prompt,
    # avoid text, duration, references, caption, model) on shots that match
    # an existing order (position in the storyboard as it is now), only
    # refreshing fields the planner is authoritative for. New plan
    # entries get added; existing shots whose order isn't in the new plan
    # get dropped. This lets a creator iterate on the script and re-plan
    # without losing the per-shot tweaks they've already made.
    #
    # When unset (default), wipe and recreate — the legacy behavior, so
    # callers that *want* a clean slate (e.g. the very first plan) still
    # work without an extra flag.
    if preserve_edits and project.shots:
        existing = {s.shot_order: s for s in project.shots}
        new_orders = {s.order for s in plan.shots}
        for s in plan.shots:
            if s.order in existing:
                shot = existing[s.order]
                # Planner-authoritative fields refresh; user-editable fields
                # (prompt, negative_prompt, duration_seconds,
                # reference_asset_ids_json, caption_text) stay untouched.
                shot.shot_type = s.shot_type
                # Camera direction and reference strategy are part of what a
                # clip was made from: on a shot that has a clip (or one being
                # made) they stay, or "keep my edits" would mark the clip out
                # of date and the next render would buy it again.
                if not (shot.clip_path or shot.status in ("submitted", "running", "completed")):
                    shot.reference_strategy = s.reference_strategy
                    shot.camera_direction = s.camera_direction
            else:
                db.add(
                    models.VideoShot(
                        project_id=project.id,
                        shot_order=s.order,
                        shot_type=s.shot_type,
                        prompt=s.visual_prompt,
                        negative_prompt=s.negative_prompt,
                        duration_seconds=s.duration_seconds,
                        reference_strategy=s.reference_strategy,
                        caption_text=s.caption_text,
                        camera_direction=s.camera_direction,
                        reference_asset_ids_json=[],
                    )
                )
        # Drop shots the new plan no longer includes.
        for order, shot in existing.items():
            if order not in new_orders:
                db.delete(shot)
    else:
        for s in list(project.shots):
            db.delete(s)
        db.flush()
        for s in plan.shots:
            db.add(
                models.VideoShot(
                    project_id=project.id,
                    shot_order=s.order,
                    shot_type=s.shot_type,
                    prompt=s.visual_prompt,
                    negative_prompt=s.negative_prompt,
                    duration_seconds=s.duration_seconds,
                    reference_strategy=s.reference_strategy,
                    caption_text=s.caption_text,
                    camera_direction=s.camera_direction,
                    reference_asset_ids_json=[],
                )
            )
    events.plan_event(db, project, "completed")
    db.commit()

    _log_provider_call(
        db,
        project_id=project.id,
        provider=type(chat).__name__,
        endpoint="generate_storyboard",
        request_summary={"title": project.title, "mode": project.mode},
        response_summary={"shots": len(plan.shots), "duration": plan.estimated_duration_seconds},
    )
    return plan


def submit_shot_clip(
    db: Session,
    project: models.VideoProject,
    shot: models.VideoShot,
    *,
    render_id: Optional[int] = None,
    after: str = "compose",
    references: Optional[list[ImageRef]] = None,
    purpose: str = "shot",
    context: Optional[dict] = None,
    note: str = "",
) -> models.VideoJob:
    """Submit a shot's clip as a VideoJob and return without waiting.

    Completion (webhook or sweeper) lands in on_shot_clip_ready, which marks
    the shot done and — per `after` — composes the waiting render
    ("compose"), recomposes the project once every regenerated shot is back
    ("recompose"), or does nothing ("none"). `references` overrides the
    cast-asset lookup (the ambient chain pins first/last frames with it).
    `note` is kept on the shot's error once the clip lands (e.g. why a
    lip-sync shot fell back to the video model)."""
    from . import video_jobs

    strategy = shot.reference_strategy or "input_references"
    if references is not None:
        refs = references
    elif purpose == "shot" and shot.starts_from_picture:
        # As the Studio's "Animate this": the clip starts on that picture,
        # which is the one picture sent.
        # Checked before (precheck_render), and again here: the picture may be
        # gone since, or the shot's model changed while its clip waited for credit.
        problem = picture_problem(db, [shot])
        if problem is None:
            try:
                first = studio_first_frame(db, shot, effective_negative("video", shot.negative_prompt or ""))
            except ValueError:
                problem = _picture_deleted(shot)
        if problem:
            shot.status = "failed"
            shot.error = problem
            db.commit()
            raise ValueError(problem)
        refs, strategy = [first] if first is not None else [], "frame_images"
    else:
        refs = _resolve_references_for_shot(db, project, shot)
    if references is None:
        opens_on = [] if purpose == "shot" and shot.starts_from_picture else shot_opens_on(db, project, shot)
        avoid = effective_negative("video", shot.negative_prompt or "")
        try:
            if opens_on or strategy == "frame_images":
                check_start_picture(db, shot, avoid, opens_on)
        except ValueError as e:  # refused (UnsafeScriptError)
            shot.status = "failed"
            shot.error = str(e)[:500]
            db.commit()
            raise
        refs = filtered_opening(db, shot, refs, opens_on, avoid)
    # Per-shot override (raw id or custom:<id> trained-LoRA selector) wins
    # over the deployment-wide default.
    model = _resolve_model(db, shot.model_override or _active_model("video"))
    # A sogni/ or runware/ model is served by its provider whatever video model is active.
    per_model = routes_per_model("video", model)
    video = get_video(model) if per_model else get_video()
    # The clip being replaced stays selectable.
    replaced = _replaced_by(db, shot, takes.ensure_current_take(db, shot)) if purpose == "shot" else None
    shot.status = "submitted"
    shot.error = note
    shot.clip_path = ""
    shot.clip_fingerprint = ""
    shot.provider = provider_label("video", model)
    shot.provider_model = model
    db.commit()
    # What this clip is made from, kept with the job: the shot may be edited
    # again before the clip lands. Storyboard shots only (the ambient chain
    # passes its own references and never reuses by fingerprint).
    fingerprint = ""
    if purpose == "shot" and references is None:
        fingerprint = fingerprints.video_fingerprint(project, shot)

    # Storyboard shots: the shot's own avoid text plus the Settings video
    # defaults. Ambient keeps its own list (it is slow on purpose, and the
    # defaults' "slow motion" would fight it).
    negative = shot.negative_prompt or ""
    if purpose != "ambient_segment" and project.mode != "ambient_loop":
        negative = effective_negative("video", negative)

    def start(callback: Optional[str]):
        settings_extra = {
            "aspect_ratio": project.aspect_ratio or None,
            # generate_audio defaults to true on audio-capable models (Veo…);
            # the renderer strips clip audio and lays in voice/music itself.
            "generate_audio": False,
        }
        if callback:
            settings_extra["callback_url"] = callback
        return video.submit(
            model=model, prompt=shot.prompt, references=refs,
            negative_prompt=negative,
            reference_strategy=strategy,
            duration_seconds=shot.duration_seconds or 5.0, settings=settings_extra,
        )

    try:
        job = video_jobs.submit(
            db, purpose=purpose, ref_id=shot.id, project_id=project.id, render_id=render_id,
            # audio False: asked for no sound (stripped on download if a model adds it anyway).
            context={"after": after, **({"note": note} if note else {}), "audio": False,
                     **({"replaced_take": replaced} if replaced else {}),
                     "aspect": project.aspect_ratio or "",
                     # The length asked for: a rate-card estimate prices it
                     # (Sogni and Runware record the length they snap to).
                     **({"duration": float(shot.duration_seconds or 5.0)}
                        if shot.provider == "openrouter" else {}),
                     **({"fingerprint": fingerprint} if fingerprint else {}), **(context or {})}, start=start,
            webhooks=uses_webhooks(model), model=model,
        )
    except Exception as e:  # noqa: BLE001 — submit itself failed
        shot.status = "failed"
        shot.error = str(e)[:500]
        db.commit()
        _log_provider_call(db, project_id=project.id, provider="video", endpoint="video.submit",
                           request_summary={"shot": shot.id, "model": model},
                           response_summary={"error": str(e)[:500]}, status="error")
        raise
    _log_provider_call(db, project_id=project.id, provider=job.provider, endpoint="video.submit",
                       request_summary={"model": model, "refs": len(refs), "shot": shot.id,
                                        "webhook": job.uses_webhook},
                       response_summary={"job": job.provider_job_id})
    return job


def _clip_wanted(job: models.VideoJob) -> bool:
    """Whether a clip waiting for OpenRouter credit should still be sent:
    its shot is still there and wasn't made again, and what it is for is
    still going: its render (not cancelled, failed or finished; a Retry
    moves the clip to the new one), its re-roll (the project is still
    "regenerating"), or the Ambient chain that holds it. Read in a fresh
    session, so a cancel written by a web request is seen."""
    with SessionLocal() as probe:
        shot = probe.get(models.VideoShot, job.ref_id)
        if shot is None or _newer_job(probe, job):
            return False
        project = probe.get(models.VideoProject, job.project_id)
        if project is None:
            return False
        if job.render_id is not None:
            render = probe.get(models.Render, job.render_id)
            return render is not None and render.status not in _DONE_RENDER
        if job.purpose == "ambient_segment":
            from .ambient import _CHAIN_KEY

            chain = (project.ambient_config_json or {}).get(_CHAIN_KEY) or {}
            return project.status == "generating" and shot.id in (chain.get("segment_ids") or [])
        if (job.context_json or {}).get("after") == "recompose":
            return project.status in ("submitting", "regenerating")
        return True


def waiting_clip_outdated(db: Session, job: models.VideoJob) -> bool:
    """The shot (or, for lip-sync, the voiceover) was edited since this
    unsent clip was asked for: sent as it is, it would only be made again."""
    ctx = job.context_json or {}
    shot = db.get(models.VideoShot, job.ref_id)
    project = db.get(models.VideoProject, job.project_id)
    if shot is None or project is None or not ctx.get("fingerprint"):
        return False
    db.refresh(shot)
    db.refresh(project)
    if (project.aspect_ratio or "") != (ctx.get("aspect") or ""):
        return True
    if job.render_id is not None:
        render = db.get(models.Render, job.render_id)
        return render is not None and _outdated_for(db, project, shot, render, ctx["fingerprint"])
    # A re-roll: the shot's state when it was asked for ("" for a silent
    # project's lip-sync, which has no voiceover to follow).
    asked = ctx["asked_at"] if "asked_at" in ctx else ctx["fingerprint"]
    return fingerprints.current_fingerprint(db, project, shot) != asked


def make_waiting_clip_again(db: Session, old: models.VideoJob, wait: dict) -> None:
    """Ask for a waiting clip's shot as it is now, for what the old one was
    for. It joins the end of the line, with the time it has waited (`wait`,
    the old one's) kept."""
    ctx = old.context_json or {}
    shot, project = db.get(models.VideoShot, old.ref_id), db.get(models.VideoProject, old.project_id)
    after = ctx.get("after", "compose")
    try:
        if old.render_id is None:
            _submit_regen(db, project, shot, after=after)
        else:
            render, note = db.get(models.Render, old.render_id), ""
            if shot.shot_type == "talking_head":
                ok = submit_talking_head(
                    db, project, shot, plan=StoryboardPlan.model_validate(project.generated_plan_json),
                    audio_path=render.audio_path, start=_shot_start(project, shot), render_id=render.id,
                    voice_fingerprint=render.voice_fingerprint)
                note = "" if ok is True else (ok or "")
            else:
                ok = False
            if ok is not True:
                shot = db.get(models.VideoShot, old.ref_id)
                submit_shot_clip(db, project, shot, render_id=render.id, after=after, note=note)
    except Exception as e:  # noqa: BLE001 — what waits for the shot hears why
        db.rollback()
        log.exception("asking again for the edited shot %s failed", old.ref_id)
        shot = db.get(models.VideoShot, old.ref_id)
        shot.status = "failed"
        shot.error = f"could not remake the edited shot: {str(e)[:300]}"
        db.commit()
        _after_shot(db, old)
        return
    from . import video_jobs

    new = _active_job_for(db, old.ref_id)
    if new is not None:
        if ctx.get("replaced_take"):
            new.context_json = {**(new.context_json or {}), "replaced_take": ctx["replaced_take"]}
        video_jobs.keep_waiting_time(new, wait)
        db.commit()


def _newer_job(db: Session, job: models.VideoJob) -> bool:
    """The shot was made again since `job`: that newer clip stands."""
    return (db.query(models.VideoJob.id)
            .filter(models.VideoJob.ref_id == job.ref_id, models.VideoJob.id > job.id,
                    models.VideoJob.purpose.in_(("shot", "avatar")),
                    models.VideoJob.status != "failed").first()) is not None


def _studio_wanted(job_id: int) -> bool:
    """As _clip_wanted, for a Studio clip (not cancelled or deleted)."""
    with SessionLocal() as probe:
        job = probe.get(models.AssetGenerationJob, job_id)
        return job is not None and job.status in STUDIO_RUNNING


def on_waiting_clip_dropped(db: Session, job: models.VideoJob) -> None:
    """A shot's clip was taken out of the credit line. The shot isn't left
    "submitted" with no job: a re-roll gets the clip back that it was to
    replace; for a render it failed. Nothing is made in its place (a
    lip-sync doesn't fall back to the video model)."""
    shot = db.get(models.VideoShot, job.ref_id)
    if shot is None or _newer_job(db, job):
        return
    ctx = job.context_json or {}
    take = db.get(models.ShotTake, ctx["replaced_take"]) if ctx.get("replaced_take") else None
    if job.render_id is None and take is not None and take.shot_id == shot.id and Path(take.clip_path).is_file():
        takes.use(db, shot, take)
    else:
        shot.status = "failed"
        shot.error = job.error
        db.commit()
    _after_shot(db, job)


def _give_back_after_cancel(db: Session, project: models.VideoProject, status: str, *, out: bool) -> None:
    """The project's re-rolls were cancelled: it is as it was before them,
    or still "regenerating" while a sent one is `out`."""
    from sqlalchemy import update as sa_update

    P = models.VideoProject
    done = (db.query(models.Render.id).filter(models.Render.project_id == project.id,
                                              models.Render.hook_variant_id.is_(None),
                                              models.Render.status == "completed").first())
    db.execute(sa_update(P).where(P.id == project.id, P.status == status)
               .values(status="regenerating" if out else "completed" if done else "cancelled")
               .execution_options(synchronize_session=False))
    db.commit()


def on_cancelled_reroll_refused(db: Session, job: models.VideoJob) -> None:
    """A re-roll cancelled while it was being sent wasn't taken. Before it is
    dropped: give the project back, unless another re-roll is still being
    made, or has landed and isn't in the video yet (it recomposes then)."""
    project = db.get(models.VideoProject, job.project_id)
    if project is None or job.render_id is not None or (job.context_json or {}).get("after") != "recompose":
        return
    from . import video_jobs

    if any(j.id != job.id for j in video_jobs.pending(db, project_id=project.id)):
        return
    last = (db.query(models.Render.created_at)
            .filter(models.Render.project_id == project.id, models.Render.hook_variant_id.is_(None),
                    models.Render.status == "completed").order_by(models.Render.created_at.desc()).first())
    J = models.VideoJob
    landed = db.query(J).filter(J.project_id == project.id, J.render_id.is_(None), J.status == "completed",
                                J.purpose.in_(("shot", "avatar")))
    if last is not None:
        landed = landed.filter(J.completed_at >= last[0])
    if not any((j.context_json or {}).get("after") == "recompose" for j in landed):
        _give_back_after_cancel(db, project, "regenerating", out=False)


def cancel_waiting_rerolls(db: Session, project: models.VideoProject) -> int:
    """Cancel, with no render running: take the project's unsent re-rolls
    ("Regenerate clip only" included) out of the credit line, stop a bulk
    re-roll that is still sending, and give the project back unless a sent
    re-roll is still being made (that one recomposes the video when it
    lands). One being sent right now is dropped if OpenRouter refuses it.
    Returns how many things were stopped."""
    from . import video_jobs

    # First: one refused a moment later is either marked or in line by now.
    marked = sum(video_jobs.cancel_sending(db, j) for j in video_jobs.pending(db, project_id=project.id)
                 if j.render_id is None and j.status == "sending" and not j.provider_job_id)
    waiting = [j for j in video_jobs.waiting_for(db, project_id=project.id) if j.render_id is None]
    sending = project.status == "submitting"
    if not waiting and not sending:
        return 0 if project.status in ("generating", "planning") else marked
    if project.status in ("submitting", "regenerating"):
        # First, so that dropping the last one doesn't start a recompose.
        out = [j for j in video_jobs.pending(db, project_id=project.id)
               if j.render_id is None and (j.context_json or {}).get("after") == "recompose"
               and not video_jobs.is_waiting(j)]
        _give_back_after_cancel(db, project, project.status, out=bool(out))
    dropped = sum(video_jobs.drop_waiting(db, j) == "dropped" for j in waiting)
    return dropped or int(sending)


def _replaced_by(db: Session, shot: models.VideoShot, take: Optional[models.ShotTake]) -> Optional[int]:
    """The take a new clip of `shot` is to replace: its current one, or,
    when that is an unsent clip's, the one that was to replace."""
    from . import video_jobs

    if take is not None:
        return take.id
    old = _active_job_for(db, shot.id)
    return (old.context_json or {}).get("replaced_take") if old is not None and video_jobs.is_waiting(old) else None


def on_shot_clip_ready(db: Session, job: models.VideoJob) -> None:
    db.refresh(job)  # a resumed render may have taken the job over meanwhile
    shot = db.get(models.VideoShot, job.ref_id)
    if shot is None:
        return
    path = Path(job.result_path)
    if job.purpose == "avatar":
        # Avatar models size the clip to their audio/script; trim to the shot.
        from .renderer import trim_clip

        # One file per job: an earlier take of this shot keeps its own file.
        trimmed = path.with_name(f"shot_{shot.shot_order:02d}_{shot.id}_{job.id}.mp4")
        trim_clip(path, trimmed, duration=float((job.context_json or {}).get("duration") or shot.duration_seconds or 5.0))
        path.unlink(missing_ok=True)
        path = trimmed
    ctx = job.context_json or {}
    shot.clip_path = str(path)
    shot.clip_fingerprint = ctx.get("fingerprint", "")
    if "aspect" in ctx:
        shot.clip_aspect_ratio = ctx.get("aspect") or ""
    else:  # a job submitted before the aspect was kept with it
        project = db.get(models.VideoProject, job.project_id) if job.project_id else None
        shot.clip_aspect_ratio = (project.aspect_ratio if project else "") or ""
    shot.status = "completed"
    shot.error = ctx.get("note", "")
    db.commit()
    try:
        takes.record(db, shot, job)
    except Exception:  # noqa: BLE001 — losing a take row must not stop the render
        db.rollback()
        log.exception("shot %s: could not record the take", shot.id)
        shot = db.get(models.VideoShot, job.ref_id)
    if _remake_outdated(db, job, shot):
        return
    _shot_progress(db, job)
    _after_shot(db, job)
    # The clip check runs after the render has moved on: advisory, never in its way.
    from . import inspector

    inspector.queue_auto_check(db, db.get(models.VideoShot, job.ref_id) or shot)


def _outdated_for(db: Session, project: models.VideoProject, shot: models.VideoShot, render: models.Render,
                  made_from: str) -> bool:
    """Whether a clip made from `made_from` (its fingerprint) differs from
    what `render` would ask for now. A render keeps the voiceover it was
    made with, so its lip-sync is compared with that one, never with the
    project's voice by now: asked for again, it would only come out the
    same, and be bought again every time it lands."""
    if not made_from:
        return False
    if shot.provider != "lipsync":
        return fingerprints.video_fingerprint(project, shot) != made_from
    portrait = _hero_portrait(db, project)
    now = fingerprints.lipsync_fingerprint(project, shot, voice=render.voice_fingerprint or "",
                                           start=_shot_start(project, shot),
                                           portrait_id=portrait.id if portrait else None)
    return bool(now) and now != made_from


def _remake_outdated(db: Session, job: models.VideoJob, shot: models.VideoShot) -> bool:
    """A clip that was still being made when its shot (or, for lip-sync, the
    voiceover) was edited lands out of date. A render waiting on it must not
    be put together with it: make the shot again for that render instead.
    True when a new clip was submitted."""
    if (job.context_json or {}).get("after", "compose") != "compose" or not job.render_id:
        return False
    render = db.get(models.Render, job.render_id)
    if render is None or render.status != "generating_shots":
        return False
    project = db.get(models.VideoProject, render.project_id)
    if project is None:
        return False
    db.refresh(project)
    if not (fingerprints.aspect_changed(shot, project)
            or _outdated_for(db, project, shot, render, shot.clip_fingerprint or "")):
        return False
    log.info("shot %s: the clip that just landed was made from older settings; making it again", shot.id)
    try:
        note = ""
        if shot.shot_type == "talking_head":
            ok = submit_talking_head(
                db, project, shot, plan=StoryboardPlan.model_validate(project.generated_plan_json),
                audio_path=render.audio_path,
                start=_shot_start(project, shot), render_id=render.id,
                voice_fingerprint=render.voice_fingerprint,
            )
            if ok is True:
                return True
            note = ok or ""
            shot = db.get(models.VideoShot, shot.id)
        submit_shot_clip(db, project, shot, render_id=render.id, after="compose", note=note)
        return True
    except Exception as e:  # noqa: BLE001 — the render fails with the reason
        log.exception("remaking outdated shot %s failed", shot.id)
        shot = db.get(models.VideoShot, shot.id)
        shot.status = "failed"
        shot.error = f"could not remake the edited shot: {str(e)[:300]}"
        db.commit()
        return False


def on_shot_clip_failed(db: Session, job: models.VideoJob) -> None:
    db.refresh(job)  # a resumed render may have taken the job over meanwhile
    shot = db.get(models.VideoShot, job.ref_id)
    if shot is None:
        return
    if _newer_job(db, job):
        # The shot was made again since (an old job that was stuck and is
        # failed late by the sweeper): its newer clip stands.
        return
    project = db.get(models.VideoProject, job.project_id)
    error = job.error or ""
    if job.purpose == "avatar" and project is not None and is_refusal_text(error):
        # Refused for its content: the video model doesn't get it instead
        # (it may have no filter). The shot fails, like any other refusal.
        error = lipsync_refused_message(error)
    elif job.purpose == "avatar" and project is not None and not _no_fallback(job):
        # Lip-sync failed (an outage, a timeout…) → fall back to the
        # regular video model for this shot.
        shot.error = f"lip-sync failed, used video model instead: {job.error[:300]}"
        db.commit()
        _log_provider_call(db, project_id=project.id, provider="avatar", endpoint="avatar.submit",
                           request_summary={"shot": shot.id}, response_summary={"error": job.error[:500]},
                           status="error")
        try:
            submit_shot_clip(db, project, shot, render_id=job.render_id,
                             after=(job.context_json or {}).get("after", "compose"), note=shot.error)
        except Exception:  # noqa: BLE001
            log.exception("fallback video submit failed for shot %s", shot.id)
            _after_shot(db, job)
        return
    shot.status = "failed"
    shot.error = error[:500]
    db.commit()
    _log_provider_call(db, project_id=job.project_id, provider=job.provider or "video",
                       endpoint="video.job", request_summary={"shot": shot.id, "job": job.id},
                       response_summary={"error": (job.error or "")[:500]}, status="error")
    _after_shot(db, job)


def _shot_progress(db: Session, job: models.VideoJob) -> None:
    """One progress event per landed clip of a render that is making clips:
    "Clips: 2 of 5 ready". Never in the render's way."""
    try:
        if not job.render_id:
            return
        render = db.get(models.Render, job.render_id)
        if render is None or render.status != "generating_shots":
            return
        project = db.get(models.VideoProject, render.project_id)
        body = _body_shots(project)
        done = sum(1 for s in body if s.status == "completed")
        events.render_event(db, render, project, "progress", detail=f"Clips: {done} of {len(body)} ready")
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        log.exception("render progress event failed")


def _after_shot(db: Session, job: models.VideoJob) -> None:
    after = (job.context_json or {}).get("after", "compose")
    if after == "compose" and job.render_id:
        maybe_compose(db, job.render_id)
    elif after == "recompose" and job.project_id:
        maybe_recompose(db, job.project_id)
    if job.project_id:
        # A render that is waiting on this shot without owning its job (it
        # was resumed while the clip was still being made) composes too.
        waiting = [rid for (rid,) in db.query(models.Render.id).filter(
            models.Render.project_id == job.project_id,
            models.Render.status == "generating_shots",
            models.Render.hook_variant_id.is_(None),
            models.Render.id != (job.render_id or 0))]
        for rid in waiting:
            maybe_compose(db, rid)


def _body_shots(project: models.VideoProject) -> list[models.VideoShot]:
    return [s for s in project.shots if s.shot_type not in ("end_card", "ambient_segment")]


def maybe_compose(db: Session, render_id: int) -> None:
    """Compose once every body shot of the render's project has its clip.
    Exactly-once: the render moves generating_shots → rendering atomically."""
    from sqlalchemy import update as sa_update

    from ..workers.jobs import compose_render_job
    from ..workers.queue import enqueue

    render = db.get(models.Render, render_id)
    if render is None or render.status != "generating_shots" or render.hook_variant_id:
        return  # a hook-lab variant is composed from its own clips, never the project's
    db.refresh(render)
    project = db.get(models.VideoProject, render.project_id)
    db.refresh(project)
    shots = _body_shots(project)
    for s in shots:
        db.refresh(s)
    failed = [s for s in shots if s.status == "failed"]
    if failed:
        _fail_render(db, render, project, f"shot {failed[0].shot_order} failed: {failed[0].error[:300]}")
        return
    if any(s.status != "completed" or not s.clip_path for s in shots):
        return
    res = db.execute(sa_update(models.Render)
                     .where(models.Render.id == render_id, models.Render.status == "generating_shots")
                     .values(status="rendering", updated_at=datetime.utcnow()))
    if res.rowcount == 1:
        events.render_event(db, render, project, "progress", detail="Putting the video together")
    db.commit()
    if res.rowcount == 1:
        enqueue(compose_render_job, render_id)


def maybe_recompose(db: Session, project_id: int) -> None:
    """After shot regenerations: recompose once none are outstanding."""
    from sqlalchemy import update as sa_update

    from ..workers.jobs import recompose_after_regen_job
    from ..workers.queue import enqueue
    from . import video_jobs

    if video_jobs.pending_for(db, project_id=project_id) > 0:
        return
    project = db.get(models.VideoProject, project_id)
    if project is not None:
        db.refresh(project)
    if project is not None and (project.mode == "ambient_loop" or not project.generated_plan_json):
        # Nothing a storyboard recompose could put together (an Ambient
        # scene, or no plan): give the project back instead of queueing a
        # recompose that would fail and leave it stuck in "generating".
        db.execute(sa_update(models.VideoProject)
                   .where(models.VideoProject.id == project_id, models.VideoProject.status == "regenerating")
                   .values(status=stranded_status(project)))
        db.commit()
        return
    # The placeholder queue id goes in with the status change, so a Cancel
    # landing before the real id is recorded never reads the project's older,
    # finished queue entry as "gone" and frees a recompose about to be queued.
    res = db.execute(sa_update(models.VideoProject)
                     .where(models.VideoProject.id == project_id, models.VideoProject.status == "regenerating")
                     .values(status="generating", queue_job_id=RECOMPOSE_QUEUING))
    db.commit()
    if res.rowcount == 1:
        qid = enqueue(recompose_after_regen_job, project_id)
        # Recorded like a claimed job's, so Cancel and the sweeper see this
        # recompose waiting in the queue rather than an older, finished entry.
        db.execute(sa_update(models.VideoProject)
                   .where(models.VideoProject.id == project_id, models.VideoProject.status == "generating")
                   .values(queue_job_id=str(qid or "")[:80]))
        db.commit()


RECOMPOSE_QUEUING = "recompose:queuing"


def stranded_status(project: models.VideoProject) -> str:
    """Where a project goes back to when a storyboard re-roll or recompose
    can't run for it: an Ambient scene whose loop clip is made is "planned"
    (ready to render, as after making the loop), anything else "failed"."""
    if project.mode == "ambient_loop":
        loop = next((s for s in project.shots if s.shot_type == "ambient_loop"), None)
        if loop is not None and loop.clip_path and Path(loop.clip_path).exists():
            return "planned"
    return "failed"


def _settle_project(db: Session, project: models.VideoProject, to: str) -> None:
    """A compose is over: the project's status becomes `to`, unless a re-roll
    has taken the project meanwhile. Composes run on the render worker and
    re-rolls on the default one, so they can overlap; writing over
    "regenerating" would leave the new clip without its recompose."""
    from sqlalchemy import update as sa_update

    db.flush()
    db.execute(sa_update(models.VideoProject)
               .where(models.VideoProject.id == project.id,
                      models.VideoProject.status.notin_(("submitting", "regenerating")))
               .values(status=to).execution_options(synchronize_session=False))
    db.expire(project, ["status"])


def _after_compose(db: Session, project_id: int, clips: Optional[list[ComposeClip]] = None) -> None:
    """After a compose has ended and its outcome is committed: a re-roll
    that landed meanwhile has left the project "regenerating" with nothing
    more to wake it. With no clip still being made, the project is done if
    this compose (`clips`, a finished one) used every shot's current clip;
    otherwise the recompose is queued now."""
    from sqlalchemy import update as sa_update

    from . import video_jobs

    project = db.get(models.VideoProject, project_id)
    db.refresh(project)
    if project.status != "regenerating" or video_jobs.pending_for(db, project_id=project_id) > 0:
        return
    for shot in project.shots:
        db.refresh(shot)
    if clips is not None:
        try:
            current = [c.path for c in shot_clips(project)]
        except ValueError:
            current = []
        if current == [c.path for c in clips]:
            db.execute(sa_update(models.VideoProject)
                       .where(models.VideoProject.id == project_id, models.VideoProject.status == "regenerating")
                       .values(status="completed").execution_options(synchronize_session=False))
            db.commit()
            return
    maybe_recompose(db, project_id)


def _fail_render(db: Session, render: models.Render, project: models.VideoProject, error: str, *,
                 composing: bool = False) -> None:
    render.status = "failed"
    render.error = error[:800]
    if composing:
        _settle_project(db, project, "failed")
    else:
        project.status = "failed"
    events.render_event(db, render, project, "failed", error=error)
    db.commit()
    alerts.render_failed("render", project.id, project.title, error)


def _hero_portrait(db: Session, project: models.VideoProject) -> Optional[models.Asset]:
    """The primary avatar's hero image (or first image) — the face a
    talking-head model animates."""
    avatar = db.get(models.Avatar, project.primary_avatar_id) if project.primary_avatar_id else None
    if avatar is None:
        for cm in project.cast_members:
            if cm.member_kind == "avatar" and cm.avatar is not None:
                avatar = cm.avatar
                break
    if avatar is None or not avatar.assets:
        return None
    heroes = [a for a in avatar.assets if a.asset_type == "hero"]
    return (heroes or avatar.assets)[0]


def _shot_start(project: models.VideoProject, shot: models.VideoShot) -> float:
    """Where `shot` starts in the voiceover: the summed length of the body
    shots before it (end cards are appended after the voice)."""
    t = 0.0
    for s in project.shots:
        if s.id == shot.id:
            break
        if s.shot_type != "end_card":
            t += float(s.duration_seconds or 0)
    return t


def submit_talking_head(
    db: Session, project: models.VideoProject, shot: models.VideoShot,
    *, plan: StoryboardPlan, audio_path: str, start: float, render_id: Optional[int],
    after: str = "compose", voice_fingerprint: str = "",
) -> bool | str:
    """Submit a lip-synced talking-head job (portrait + this shot's slice of
    the voiceover) when a lip-sync model is active. Returns True when
    submitted; False when lip-sync is off or there's no portrait; or, when
    the submit itself fails, a note to keep on the shot. Anything but True
    means the caller uses the regular video model.
    If the avatar job later fails, on_shot_clip_failed falls back to the
    regular video model for this shot.

    A refusal is never worked around with the video model: the app's
    minors refusal raises UnsafeScriptError, and a lip-sync provider
    refusing the shot for its content marks the shot failed and raises
    ContentRefused (on_shot_clip_failed does the same for a job refused
    later)."""
    from ..providers import get_avatar
    from . import public_media, video_jobs
    from .renderer import slice_audio

    avatar = get_avatar()
    if avatar is None:
        return False
    portrait = _hero_portrait(db, project)
    if portrait is None:
        log.info("talking-head lip-sync skipped for shot %s: no avatar image", shot.id)
        return False
    out_dir = storage.render_subdir(project.id)
    dur = float(shot.duration_seconds or 5.0)
    audio_url = None
    speech = dur
    if audio_path and Path(audio_path).exists():
        # Each talking-head shot speaks only its own part of the voiceover,
        # so lips, captions and the voice track stay aligned.
        seg = slice_audio(Path(audio_path), out_dir / f"voice_shot_{shot.id}.m4a", start=start, duration=dur)
        audio_url = public_media.publish(seg, "m4a")
        # The clip comes back as long as this audio, which is shorter than
        # the shot when the voiceover ends first: that's what is billed.
        from .renderer import _probe_duration

        speech = min(dur, _probe_duration(seg) or dur)
    script = _talking_head_script(project, shot, plan)
    replaced = _replaced_by(db, shot, takes.ensure_current_take(db, shot))  # the clip being replaced stays selectable
    shot.status = "submitted"
    shot.provider = "lipsync"
    shot.provider_model = getattr(avatar, "model", "")
    shot.error = ""
    shot.clip_path = ""
    shot.clip_fingerprint = ""
    db.commit()
    # The clip follows this voiceover: a new voiceover (or a new place in
    # the video) makes it out of date. `voice_fingerprint` is the
    # fingerprint of the audio in `audio_path` ("" when unknown).
    fingerprint = fingerprints.lipsync_fingerprint(
        project, shot, voice=voice_fingerprint if audio_url else "", start=start, portrait_id=portrait.id)

    def start_fn(callback: Optional[str]):
        return avatar.submit_avatar(
            portrait_url=storage.public_url_for_token(portrait.public_token), audio_url=audio_url,
            script=script, aspect_ratio=project.aspect_ratio, motion_prompt=shot.camera_direction or "",
            duration_seconds=dur, callback_url=callback,
        )

    try:
        video_jobs.submit(db, purpose="avatar", ref_id=shot.id, project_id=project.id, render_id=render_id,
                          model=getattr(avatar, "model", ""),
                          context={"after": after, "duration": dur, "speech_seconds": round(speech, 2),
                                   "aspect": project.aspect_ratio or "",
                                   **({"replaced_take": replaced} if replaced else {}),
                                   **({"fingerprint": fingerprint} if fingerprint else {}),
                                   "asked_at": fingerprints.current_fingerprint(db, project, shot)},
                          start=start_fn)
    except UnsafeScriptError:
        # A safety refusal is never worked around with the video model: the
        # voiceover carries the refused script. The render fails.
        db.rollback()
        raise
    except Exception as e:  # noqa: BLE001 — submit failed: use the video model
        db.rollback()
        if _credit_stop(e):
            # Out of OpenRouter credit: the
            # video model bills the same account, so it isn't tried. A clip
            # too dear for the credit left may still fit as a video clip.
            shot = db.get(models.VideoShot, shot.id)
            shot.status = "failed"
            shot.error = str(e)[:500]
            db.commit()
            raise
        if is_content_refusal(e):
            # Refused for its content by the lip-sync provider: never redone
            # on the video model (it may have no filter). The shot fails.
            msg = lipsync_refused_message(str(e))
            log.warning("talking-head shot %s refused for its content: %s", shot.id, e)
            shot = db.get(models.VideoShot, shot.id)
            shot.status = "failed"
            shot.error = msg
            db.commit()
            _log_provider_call(db, project_id=project.id, provider="avatar", endpoint="avatar.submit",
                               request_summary={"shot": shot.id}, response_summary={"error": str(e)[:500],
                                                                                    "refused": True},
                               status="error")
            raise ContentRefused(msg) from e
        log.warning("talking-head submit failed for shot %s, falling back: %s", shot.id, e)
        return f"lip-sync failed, used video model instead: {str(e)[:300]}"
    return True


def _no_fallback(job: models.VideoJob) -> bool:
    """A failed lip-sync the video model isn't tried for: out of OpenRouter
    credit (_credit_stop), OpenRouter may have made it after all, or it was
    made and paid for but couldn't be downloaded (a second one is only bought
    when the person asks for it)."""
    from ..providers.openrouter_errors import CREDIT, TOO_BIG
    from .video_jobs import made

    if made(job):
        return True

    err = (job.context_json or {}).get("error") or {}
    return err.get("kind") == "unknown" or (err.get("kind") == CREDIT and err.get("reason") != TOO_BIG)


def _credit_stop(e: BaseException) -> bool:
    """An OpenRouter credit error that no other OpenRouter model can get
    around: all but `weight_exceeds_budget` (a cheaper clip may fit)."""
    from ..providers.openrouter_errors import CREDIT, TOO_BIG, OpenRouterError

    while e is not None:
        if isinstance(e, OpenRouterError):
            return e.kind == CREDIT and e.reason != TOO_BIG
        e = e.__cause__
    return False


def lipsync_refused_message(error: str) -> str:
    """The shot's error when the lip-sync provider refused it for its content."""
    why = str(error or "").removeprefix("submit failed: ").strip()
    return ("The lip-sync provider refused this shot for its content, so it wasn't made "
            f"(and wasn't redone on the video model): {why[:300]}")


def _talking_head_script(project: models.VideoProject, shot: models.VideoShot, plan: StoryboardPlan) -> str:
    """The text a talking-head shot speaks (sent with its lip-sync job)."""
    body = [s for s in project.shots if s.shot_type != "end_card"]
    return (plan.cleaned_voice_script if len(body) == 1 else "") or shot.caption_text \
        or plan.cleaned_voice_script or shot.prompt


def lipsync_explicit(motion: str, script: str) -> None:
    """A clean deployment: the explicit-content checks a lip-sync call meets
    (GuardedAvatarProvider.submit_avatar), the motion and the script each
    on its own, so the checks at the provider are cache hits."""
    from . import explicit_check

    if not explicit_check.active():
        return
    if (motion or "").strip():
        explicit_check.check_prompt(motion)
    explicit_check.check(script or "")


def _picture_deleted(shot: models.VideoShot) -> str:
    return (f"Shot {shot.shot_order}'s picture was deleted. Choose another one for it, or make the clip "
            "without a picture.")


def picture_problem(db: Session, shots: list[models.VideoShot]) -> Optional[str]:
    """Why one of these shots' clips can't start from its picture (deleted,
    or the video model can't start from one), or None. Asked before
    anything is paid for; pass only the shots that will be made."""
    from ..providers import video_capabilities

    for shot in shots:
        if not shot.starts_from_picture:
            continue
        if (shot.start_picture or {}).get("missing"):
            return _picture_deleted(shot)
        model = _resolve_model(db, shot.model_override or _active_model("video"))
        if not video_capabilities(model).first_frame:
            return (f"Shot {shot.shot_order} starts from a picture, and {model or 'its video model'} can't do "
                    "that. Choose another model for the shot, or make the clip without a picture.")
    return None


def shots_to_make(db: Session, project: models.VideoProject) -> list[models.VideoShot]:
    """The shots "Generate video" would ask a new clip for: no clip, or one
    out of date, and none being made."""
    return [s for s in _body_shots(project)
            if not (s.status == "completed" and s.clip_path and Path(s.clip_path).exists()
                    and not fingerprints.shot_is_stale(s))
            and _active_job_for(db, s.id) is None]


def precheck_render(db: Session, project: models.VideoProject, plan: StoryboardPlan) -> None:
    """The safety checks every paid step of a render will meet, run before
    anything is paid for (the voiceover first of all): each body shot's clip
    prompt with its avoid list, the lip-sync text (motion + script) of
    talking-head shots, and the spoken script. Raises UnsafeScriptError.
    Verdicts are cached, so the checks at submit time are hits."""
    from ..providers import get_avatar
    from .minor_check import check_generation
    from .safety import check_prompt

    ambient = project.mode == "ambient_loop"
    problem = None if ambient else picture_problem(db, shots_to_make(db, project))
    if problem:
        raise ValueError(problem)
    avatar = None
    seen: set[tuple[str, str, str]] = set()

    def once(text: str, negative: str, kind: str) -> None:
        key = (text, negative, kind)
        if text.strip() and key not in seen:
            seen.add(key)
            check_generation(text, negative, kind=kind)

    for shot in _body_shots(project):
        if shot.status == "completed" and shot.clip_path and Path(shot.clip_path).exists() \
                and not fingerprints.shot_is_stale(shot):
            continue  # reused, not submitted
        negative = shot.negative_prompt or ""
        if not ambient:
            negative = effective_negative("video", negative)
        once(shot.prompt or "", negative, "video")
        if not ambient:
            check_shot_start(db, project, shot, negative)
        if shot.shot_type == "talking_head":
            if avatar is None:
                avatar = get_avatar() or False
            if avatar and _hero_portrait(db, project) is not None:
                motion = shot.camera_direction or ""
                if motion.strip():
                    check_prompt(motion)
                script = _talking_head_script(project, shot, plan)
                once(" ".join(x for x in (motion, script) if x.strip()), "", "lipsync")
                lipsync_explicit(motion, script)
    if (project.voiceover_source or "tts").lower() == "tts":
        once(plan.cleaned_voice_script or "", "", "script")


def generate_audio(
    db: Session, project: models.VideoProject, *, plan: StoryboardPlan,
    render_id: Optional[int] = None,
) -> Optional[Path]:
    """Produce the project's voiceover track. Source is controlled by
    `project.voiceover_source`:

      - "upload": return the user-uploaded file from `voiceover_upload_path`.
      - "silent": return None (renderer will skip the voice track).
      - "tts" (default): call the TTS provider. An empty spoken script is
        the same as silent (providers reject empty text). A failure raises
        VoiceoverFailed: the caller must not go on to pay for clips that
        would end up in a video with no voice.

    The synthesized file is `voice_<render_id>.m4a` (`voice_<fingerprint>.m4a`
    without a render), never a shared name: an older render's audio_path
    keeps pointing at the audio it was made with.
    """
    source = (project.voiceover_source or "tts").lower()
    if source == "upload":
        from . import content_mode

        path = Path(project.voiceover_upload_path or "")
        if path.exists():
            if not content_mode.own_audio_allowed():
                # A clean deployment: one uploaded before can't be checked either.
                raise VoiceoverFailed(content_mode.VOICEOVER_UPLOAD_OFF)
            return path
        log.warning(
            "voiceover_source=upload but file missing for project %s; falling back to TTS",
            project.id,
        )
        source = "tts"
    if source == "silent" or not (plan.cleaned_voice_script or "").strip():
        return None

    tts = get_tts()
    voice_id = fingerprints.tts_voice_id(db, project)
    try:
        audio_bytes = tts.synthesize(text=plan.cleaned_voice_script, voice_id=voice_id, settings={"with_times": True})
        out_dir = storage.render_subdir(project.id)
        name = (f"voice_{render_id}" if render_id
                else f"voice_{fingerprints.voice_fingerprint(db, project)[:16]}")
        audio_path = out_dir / f"{name}.m4a"
        audio_path.write_bytes(audio_bytes)
        caption_timing.keep_times(audio_path, audio_bytes, plan.cleaned_voice_script)
        _log_provider_call(
            db,
            project_id=project.id,
            provider=_pname(tts),
            endpoint="tts.synthesize",
            request_summary={"chars": len(plan.cleaned_voice_script), "voice_id": bool(voice_id)},
            response_summary={"bytes": len(audio_bytes)},
        )
        return audio_path
    except Exception as e:  # noqa: BLE001
        _log_provider_call(
            db,
            project_id=project.id,
            provider=_pname(tts),
            endpoint="tts.synthesize",
            request_summary={"chars": len(plan.cleaned_voice_script)},
            response_summary={"error": str(e)[:500]},
            status="error",
        )
        if isinstance(e, UnsafeScriptError):
            raise VoiceoverFailed(f"Voiceover not made: {e}") from e
        raise VoiceoverFailed(
            "Voiceover failed, so no clips were made and nothing was spent on video. "
            f"The voice provider said: {str(e)[:400] or type(e).__name__}. "
            "Retry, or set the voiceover to an uploaded file or to silent in Audio."
        ) from e


class VoiceoverFailed(RuntimeError):
    """The voiceover could not be synthesized."""


def voiceover_preview_path(project: models.VideoProject) -> Optional[Path]:
    """The preview voiceover's file, when one was made and is on disk."""
    path = str((project.voiceover_preview_json or {}).get("path") or "")
    return Path(path) if path and Path(path).is_file() else None


def _tts_cost(script: str) -> float:
    return len(script or "") / 1000.0 * get_settings().cost_tts_per_1k_chars


def _body_seconds(project: models.VideoProject) -> float:
    return float(sum(float(s.duration_seconds or 0) for s in _body_shots(project)))


def _played_seconds(project: models.VideoProject) -> float:
    """How long the body shots play in the video: a shot whose clip the
    next render reuses plays for the clip's length, cut to the shot's
    length when longer (as clip_seconds does at compose time); a shot
    without a clip yet, or whose clip is out of date and made again at the
    shot's length, counts its planned length."""
    from .renderer import _probe_duration

    total = 0.0
    for shot in _body_shots(project):
        planned = float(shot.duration_seconds or 0)
        path = str(getattr(shot, "clip_path", None) or "")
        reused = bool(path) and Path(path).is_file() and getattr(shot, "status", "completed") == "completed" \
            and not (isinstance(shot, models.VideoShot) and fingerprints.shot_is_stale(shot))
        real = _probe_duration(Path(path)) if reused else 0.0
        total += min(real, planned) if real and planned else (real or planned)
    return total


END_CARD_SECONDS = 2.5  # renderer._make_end_card's default length
# The longest the last shot plays on past its own length (its footage, then
# its last frame) so a voiceover longer than the video can finish. Enough
# for a closing sentence (a call to action is 2-4 s spoken); a still picture
# held much longer reads as a stalled video in a short-form feed, so past
# this the voice is cut at the end of the video instead.
VOICE_HOLD_MAX_SECONDS = 4.0


def _recompose_seconds(project: models.VideoProject) -> Optional[float]:
    """How long the body shots play in a Re-compose (recompose_project): it
    reuses each shot's clip on disk as it is, out of date or not, cut to
    the shot's length when longer (shot_clips, clip_seconds). None when a
    shot has no clip on disk, so there is nothing to Re-compose."""
    from .renderer import _probe_duration

    total = 0.0
    shots = _body_shots(project)
    if not shots:
        return None
    for shot in shots:
        path = str(getattr(shot, "clip_path", None) or "")
        if not path or not Path(path).is_file():
            return None
        planned = float(shot.duration_seconds or 0)
        real = _probe_duration(Path(path))
        total += min(real, planned) if real and planned else (real or planned)
    return total


def _fit_verdict(shots: float, end_card: float, audio_seconds: float) -> dict:
    """The voiceover against `shots` seconds of body shots, in plain words
    that say what the render does with it (cover_voice)."""
    diff = round(audio_seconds - shots, 1)
    over = audio_seconds - (shots + end_card)  # past the video's planned end
    cut = 0.0  # seconds of the voice the render cuts off at the end
    if audio_seconds > shots + 0.5:
        verdict = "too_long"
        if over <= 0.05:
            text = f"about {abs(diff):g} s longer than the shots: it runs over the end card"
        elif over <= VOICE_HOLD_MAX_SECONDS:
            text = (f"about {abs(diff):g} s longer than the shots: the last shot is held "
                    f"for about {max(round(over, 1), 0.1):g} s more so the voice can finish")
        else:
            cut = round(over - VOICE_HOLD_MAX_SECONDS, 1)
            text = (f"about {abs(diff):g} s longer than the video: the last shot is held for "
                    f"{VOICE_HOLD_MAX_SECONDS:g} s more at most, then the last {cut:g} s of the voice are cut")
    elif audio_seconds < shots - 1.5:
        verdict = "too_short"
        text = f"about {abs(diff):g} s shorter than the video: the last {abs(diff):g} s have no voice"
    else:
        verdict, text = "fits", "fits"
    return {"video_seconds": round(shots, 2), "difference_seconds": diff, "fit": verdict,
            "fit_text": text, "cut_seconds": cut}


def voiceover_fit(project: models.VideoProject, audio_seconds: float,
                  db: Optional[Session] = None) -> dict:
    """The voiceover's real length against the shots' total time, in plain
    words that say what the render does with it (cover_voice). Counts the
    clips' real lengths where they are made: a clip shorter than its shot
    makes the video shorter, and the render holds and cuts from there.

    The fit is what Generate video does (an out-of-date clip is made again
    at its shot's length). A Re-compose reuses the clips as they are: when
    that gives a different result, the recompose_* fields say what it does
    and recompose_note says both in one plain sentence. With no storyboard
    yet there are no shots to fit: fit is "no_plan". With `db`, the
    Re-compose prediction is left out when a Re-compose would play a
    different recording (it keeps the older voiceover the lip-synced clips
    follow), since this length says nothing about that one."""
    audio_seconds = float(audio_seconds or 0.0)
    if not _body_shots(project):
        return {"audio_seconds": round(audio_seconds, 2), "video_seconds": 0.0,
                "difference_seconds": 0.0, "fit": "no_plan",
                "fit_text": "the fit is shown once there's a storyboard", "cut_seconds": 0.0,
                "recompose_fit": None, "recompose_fit_text": "", "recompose_video_seconds": None,
                "recompose_cut_seconds": None, "recompose_note": ""}
    end_card = END_CARD_SECONDS if (project.cta_text or "").strip() else 0.0
    out = {"audio_seconds": round(audio_seconds, 2),
           **_fit_verdict(_played_seconds(project), end_card, audio_seconds),
           "recompose_fit": None, "recompose_fit_text": "", "recompose_video_seconds": None,
           "recompose_cut_seconds": None, "recompose_note": ""}
    again = _recompose_seconds(project)
    if again is None or abs(again - out["video_seconds"]) <= 0.05:
        return out
    if db is not None and not _recompose_plays_current_voice(db, project):
        return out
    re = _fit_verdict(again, end_card, audio_seconds)
    if re["fit"] == out["fit"] and abs(re["cut_seconds"] - out["cut_seconds"]) < 0.1:
        return out
    after = ("Fits after Generate video" if out["fit"] == "fits"
             else f"After Generate video the voiceover is {out['fit_text']}")
    if re["cut_seconds"] > 0:
        now = f"putting it together again with the current clips cuts the last {re['cut_seconds']:g} s of the voice"
    elif re["fit"] == "fits":
        now = "putting it together again with the current clips fits"
    else:
        now = f"put together again with the current clips it is {re['fit_text']}"
    out.update(recompose_fit=re["fit"], recompose_fit_text=re["fit_text"],
               recompose_video_seconds=re["video_seconds"], recompose_cut_seconds=re["cut_seconds"],
               recompose_note=f"{after}; {now}.")
    return out


def _recompose_plays_current_voice(db: Session, project: models.VideoProject) -> bool:
    """Whether a Re-compose would play the voiceover being checked (the
    current one), not an older one it keeps for the lip-synced clips."""
    try:
        _audio, fp = _recompose_voiceover(db, project)
    except Exception:  # noqa: BLE001 — unknown: don't predict
        return False
    return fp == fingerprints.voice_fingerprint(db, project)


def make_voiceover_preview(db: Session, project: models.VideoProject) -> dict:
    """Synthesize the current spoken script with the project's voice and keep
    it as the project's current voiceover: the next render uses it at no
    charge. When a voiceover made from exactly the same script, voice and
    voice model already exists, nothing is paid for and that one is returned."""
    from .renderer import _probe_duration

    if not project.generated_plan_json:
        raise ValueError("generate a storyboard plan first")
    if fingerprints.voice_source(project) != "tts":
        raise VoiceoverNotSynthesized(project)
    adopt_unfingerprinted_voiceover(db, project)
    fingerprint = fingerprints.voice_fingerprint(db, project)
    existing = _reusable_voiceover(db, project, fingerprint)
    if existing:
        return {"path": existing, "fingerprint": fingerprint, "cost_estimate": 0.0, "reused": True}
    script = str(project.generated_plan_json.get("cleaned_voice_script") or "")
    tts = get_tts()
    voice_id = fingerprints.tts_voice_id(db, project)
    out_dir = storage.render_subdir(project.id)
    try:
        data = tts.synthesize(text=script, voice_id=voice_id, settings={"with_times": True})
    except Exception as e:  # noqa: BLE001
        _log_provider_call(db, project_id=project.id, provider=_pname(tts), endpoint="tts.synthesize",
                           request_summary={"chars": len(script), "preview": True},
                           response_summary={"error": str(e)[:500]}, status="error")
        if isinstance(e, UnsafeScriptError):
            raise VoiceoverFailed(str(e)) from e
        raise VoiceoverFailed(f"The voice provider said: {str(e)[:400] or type(e).__name__}") from e
    # One file per fingerprint: a render that used an earlier preview keeps
    # pointing at the audio it was made with.
    path = out_dir / f"voice_preview_{fingerprint[:16]}.m4a"
    path.write_bytes(data)
    caption_timing.keep_times(path, data, script)
    old = voiceover_preview_path(project)
    if old is not None and old != path and not db.query(models.Render.id).filter(
            models.Render.project_id == project.id, models.Render.audio_path == str(old)).first():
        old.unlink(missing_ok=True)
        caption_timing.drop_times(old)
    cost = round(_tts_cost(script), 4)
    project.voiceover_preview_json = {
        "path": str(path), "fingerprint": fingerprint,
        "duration_seconds": round(_probe_duration(path), 2), "cost_estimate": cost,
        "created_at": datetime.utcnow().isoformat(),
    }
    db.commit()
    _log_provider_call(db, project_id=project.id, provider=_pname(tts), endpoint="tts.synthesize",
                       request_summary={"chars": len(script), "voice_id": bool(voice_id), "preview": True},
                       response_summary={"bytes": len(data)})
    return {"path": str(path), "fingerprint": fingerprint, "cost_estimate": cost, "reused": False}


def current_voiceover(db: Session, project: models.VideoProject) -> Optional[dict]:
    """The voiceover to play in the editor: whichever of the preview and the
    newest render's voiceover still matches the script and voice (the
    preview first), else the newer of the two. `current` says whether it
    still matches."""
    from .renderer import _probe_duration

    # A voiceover from before fingerprints existed is current until the
    # script or voice changes (same rule as Retry and as clips).
    adopt_unfingerprinted_voiceover(db, project)
    fp_now = fingerprints.voice_fingerprint(db, project) if fingerprints.voice_source(project) == "tts" else ""
    candidates: list[dict] = []
    preview = voiceover_preview_path(project)
    if preview is not None:
        meta = project.voiceover_preview_json or {}
        candidates.append({
            "source": "preview", "path": str(preview), "fingerprint": str(meta.get("fingerprint") or ""),
            "duration_seconds": float(meta.get("duration_seconds") or 0) or round(_probe_duration(preview), 2),
            "cost_estimate": float(meta.get("cost_estimate") or 0.0), "created_at": meta.get("created_at")})
    latest = _latest_audio_render(db, project.id)
    if latest is not None and str(preview or "") != latest.audio_path:
        candidates.append({
            "source": "render", "path": latest.audio_path, "fingerprint": latest.voice_fingerprint or "",
            "duration_seconds": round(_probe_duration(Path(latest.audio_path)), 2), "cost_estimate": 0.0,
            "created_at": latest.created_at.isoformat() if latest.created_at else None})
    if not candidates:
        return None
    for c in candidates:
        c["current"] = bool(fp_now) and c["fingerprint"] == fp_now
    for c in candidates:
        if c["current"]:
            return c
    return max(candidates, key=lambda c: c["created_at"] or "")


class VoiceoverNotSynthesized(ValueError):
    """The project's voiceover is an uploaded file or silent: nothing to synthesize."""

    def __init__(self, project: models.VideoProject) -> None:
        source = fingerprints.voice_source(project)
        msg = ("The voiceover is your uploaded file, so there is nothing to make."
               if source == "upload" else
               "This project is silent (or has no spoken script), so there is no voiceover to make.")
        super().__init__(msg)


def _latest_audio_render(db: Session, project_id: int) -> Optional[models.Render]:
    """The newest render that has a voiceover, if its file is still on disk.
    Hook-lab variants never count: their voiceover is the base one with
    another opening, never the project's current voiceover."""
    for r in (db.query(models.Render)
              .filter(models.Render.project_id == project_id, models.Render.audio_path != "",
                      models.Render.hook_variant_id.is_(None))
              .order_by(models.Render.id.desc()).limit(5)):
        if Path(r.audio_path).is_file():
            return r
    return None


def _reusable_voiceover(db: Session, project: models.VideoProject, fingerprint: str) -> Optional[str]:
    """The voiceover already on disk, when it was made from exactly the
    current spoken script, voice and voice model: the preview ("Make
    voiceover") first, then the newest render (not a hook-lab variant) whose
    voiceover matches. Each synthesis has its own file, so an older render's
    voiceover is still the audio it was made with."""
    preview = voiceover_preview_path(project)
    if preview is not None and fingerprint and (project.voiceover_preview_json or {}).get("fingerprint") == fingerprint:
        return str(preview)
    if not fingerprint:
        return None
    for r in (db.query(models.Render)
              .filter(models.Render.project_id == project.id, models.Render.audio_path != "",
                      models.Render.voice_fingerprint == fingerprint,
                      models.Render.hook_variant_id.is_(None))
              .order_by(models.Render.id.desc()).limit(20)):
        if Path(r.audio_path).is_file() and not audio_overwritten(db, r):
            return r.audio_path
    return None


def audio_overwritten(db: Session, render: models.Render) -> bool:
    """The render's voiceover file no longer holds its audio: a newer render
    (not a hook-lab variant) points at the same file with another
    fingerprint. Before each synthesis got its own file, every render wrote
    the shared `voice.m4a`, so only the newest render pointing at it still
    owns what is in it."""
    if not render.audio_path:
        return False
    newer = (db.query(models.Render.voice_fingerprint)
             .filter(models.Render.project_id == render.project_id,
                     models.Render.audio_path == render.audio_path,
                     models.Render.hook_variant_id.is_(None),
                     models.Render.id > render.id)
             .order_by(models.Render.id.desc()).first())
    return newer is not None and (newer[0] or "") != (render.voice_fingerprint or "")


def adopt_unfingerprinted_voiceover(db: Session, project: models.VideoProject) -> bool:
    """Retry on a project last rendered before voiceover fingerprints
    existed: its voice file has an unknown ("") fingerprint, which would
    never match and be bought again. Like a clip without a fingerprint, it
    counts as current: stamp it with the current fingerprint so the retry
    reuses it (and lip-synced clips cut from it stay in step). Returns
    True when a voiceover was adopted."""
    if fingerprints.voice_source(project) != "tts":
        return False
    latest = _latest_audio_render(db, project.id)
    if latest is None or latest.voice_fingerprint:
        return False
    if (project.voiceover_upload_path and Path(latest.audio_path) == Path(project.voiceover_upload_path)) \
            or is_voice_copy(Path(latest.audio_path)):
        return False  # that render used the uploaded file, not a synthesized voice
    latest.voice_fingerprint = fingerprints.voice_fingerprint(db, project)
    db.commit()
    return True


def _voiceover_changed(db: Session, project: models.VideoProject) -> bool:
    """The newest voiceover on disk no longer matches the spoken script,
    voice or voice model: the next render makes a new one."""
    latest = _latest_audio_render(db, project.id)
    return bool(
        fingerprints.voice_source(project) != "silent" and latest is not None
        and latest.voice_fingerprint
        and latest.voice_fingerprint != fingerprints.voice_fingerprint(db, project))


def _lipsync_available(db: Session, project: models.VideoProject) -> bool:
    from ..providers import get_avatar

    return (fingerprints.voice_source(project) != "silent" and get_avatar() is not None
            and _hero_portrait(db, project) is not None)


def _clip_follows_voice(db: Session, project: models.VideoProject, shot: models.VideoShot,
                        voice_fp: str) -> bool:
    """The shot's lip-synced clip was cut from the voiceover with this
    fingerprint (at the shot's current place and length)."""
    if not voice_fp or not shot.clip_fingerprint:
        return False
    portrait = _hero_portrait(db, project)
    return shot.clip_fingerprint == fingerprints.lipsync_fingerprint(
        project, shot, voice=voice_fp, start=_shot_start(project, shot),
        portrait_id=portrait.id if portrait else None)


def _lipsynced_clips(project: models.VideoProject) -> list[models.VideoShot]:
    return [s for s in _body_shots(project)
            if s.provider == "lipsync" and s.clip_path and s.clip_fingerprint]


def current_voiceover_made(db: Session, project: models.VideoProject) -> bool:
    """The voiceover for the current spoken script and voice is already on
    disk (from "Make voiceover" or a render)."""
    fp = fingerprints.voice_fingerprint(db, project)
    return bool(fp and _reusable_voiceover(db, project, fp))


def regen_needs_new_voiceover(db: Session, project: models.VideoProject,
                              shots: list[models.VideoShot], *,
                              recompose: bool = True) -> list[models.VideoShot]:
    """The shots a re-roll cannot fix: lip-synced shots while the voiceover
    is out of date.

    Without the new voiceover on disk, a re-roll lip-syncs to the old one, so
    the paid clip would still be out of date and the next render would buy it
    again. Only Generate video makes the new voiceover.

    With the new voiceover already made ("Make voiceover"), the re-roll cuts
    its clip from it, and a recompose puts that voiceover under the video.
    Any other lip-synced clip still cut from the old voiceover would then be
    out of step, so a recomposing re-roll is refused unless it takes those
    shots along too (they are returned with the re-rolled ones)."""
    talking = [s for s in shots if s.shot_type == "talking_head"]
    if not talking or not _voiceover_changed(db, project) or not _lipsync_available(db, project):
        return []
    voice_fp = fingerprints.voice_fingerprint(db, project)
    if not _reusable_voiceover(db, project, voice_fp):
        return talking
    if not recompose:
        return []  # the clip is cut from the new voiceover; nothing is composed yet
    picked = {s.id for s in shots}
    left_behind = [s for s in _lipsynced_clips(project)
                   if s.id not in picked and not _clip_follows_voice(db, project, s, voice_fp)]
    return talking + left_behind if left_behind else []


def _active_job_for(db: Session, shot_id: int) -> Optional[models.VideoJob]:
    """A clip for this shot that is still being made and can still finish.
    A job whose download was interrupted (stuck in "completing") does not
    count: adopting it would leave the render waiting with no end."""
    from . import video_jobs

    return (db.query(models.VideoJob)
            .filter(models.VideoJob.ref_id == shot_id,
                    models.VideoJob.purpose.in_(("shot", "avatar")),
                    video_jobs.still_in_progress())
            .order_by(models.VideoJob.id.desc()).first())


# Project / render states during which a planning, render or re-roll step is
# running (anything else: draft, planned, completed, failed, cancelled).
_IDLE_PROJECT = ("draft", "planned", "completed", "failed", "cancelled")
_DONE_RENDER = ("completed", "failed", "cancelled", "expired")


def busy_reason(db: Session, project: models.VideoProject) -> Optional[str]:
    """Why the storyboard can't be changed in a way that affects clips right
    now: a plan, render or re-roll is running. None when nothing is."""
    from . import video_jobs

    if (project.status or "draft") not in _IDLE_PROJECT:
        step = "planning" if project.status == "planning" else "making the video"
        return f"Wait until the current step ({step}) finishes."
    latest = (db.query(models.Render).filter(models.Render.project_id == project.id,
                                              models.Render.hook_variant_id.is_(None))
              .order_by(models.Render.id.desc()).first())
    if latest is not None and latest.status not in _DONE_RENDER:
        return "Wait until the current step (making the video) finishes."
    pending = video_jobs.pending_for(db, project_id=project.id)
    if pending:
        if len(video_jobs.waiting_for(db, project_id=project.id)) == pending:
            return "A clip for this project is waiting for OpenRouter credit. Wait until it is made, or cancel it."
        return ("A clip for this project is still being made (and is already paid for). "
                "Wait until it is back.")
    return hook_lab_busy(db, project.id)


def hook_lab_busy(db: Session, project_id: int) -> Optional[str]:
    """Why hook-lab work blocks the storyboard: an opening's render or one
    of its clips is still being made. None when nothing is."""
    from . import video_jobs

    variant_running = (db.query(models.Render.id)
                       .filter(models.Render.project_id == project_id, models.Render.hook_variant_id.isnot(None),
                               models.Render.status.notin_(_DONE_RENDER + ("expired",))).first())
    pending = video_jobs.pending_for(db, project_id=project_id, purposes=video_jobs.HOOK_PURPOSES)
    if pending and len(video_jobs.waiting_for(db, project_id=project_id,
                                              purposes=video_jobs.HOOK_PURPOSES)) == pending:
        return ("Other openings (hook lab) for this project are waiting for OpenRouter credit. "
                "Wait until they are made, or stop them there.")
    if variant_running is not None or pending:
        return ("Other openings (hook lab) are being made for this project and are already paid for. "
                "Wait until they are back.")
    return None


def _video_rate(shot: models.VideoShot) -> float:
    """Rate-card price per second of a clip on the shot's video model."""
    from ..providers import runware, sogni

    model = (shot.model_override or _active_model("video") or "").strip()
    if model.startswith(sogni.PREFIX):
        return sogni.video_spend_rate_usd(model)
    if model.startswith(runware.PREFIX):
        return runware.video_rate_usd(model)
    return get_settings().cost_video_per_second


def render_plan(db: Session, project: models.VideoProject) -> dict:
    """What "Generate video" would do right now, before anything is paid
    for: whether a voiceover is made or reused, and which clips are reused,
    still being made, or made new (and why), with a rate-card price."""
    rates = get_settings()
    adopt_unfingerprinted_voiceover(db, project)  # an old voiceover is current, as on Retry
    source = fingerprints.voice_source(project)
    voice_fp = fingerprints.voice_fingerprint(db, project)
    script = str((project.generated_plan_json or {}).get("cleaned_voice_script") or "")
    if source == "silent":
        voiceover, voice_cost = "silent", 0.0
    elif source == "upload":
        voiceover, voice_cost = "upload", 0.0
    elif _reusable_voiceover(db, project, voice_fp):
        voiceover, voice_cost = "reuse", 0.0
    else:
        voiceover, voice_cost = "new", _tts_cost(script)
    # The finished video's voice no longer matches the spoken script / voice.
    voiceover_changed = _voiceover_changed(db, project)
    lipsync_on = _lipsync_available(db, project)

    from . import video_jobs
    from .inspector import flagged_shots

    body_ids = {s.id for s in _body_shots(project)}
    flagged = [f for f in flagged_shots(project) if f["shot_id"] in body_ids]
    shots: list[dict] = []
    clip_cost = 0.0
    for shot in _body_shots(project):
        has_clip = shot.status == "completed" and bool(shot.clip_path) and Path(shot.clip_path).exists()
        active = _active_job_for(db, shot.id)
        unsent = active is not None and video_jobs.is_waiting(active)
        if unsent:
            action, reason = "in_flight", "waiting for OpenRouter credit; paid for once it is sent"
        elif active is not None:
            action, reason = "in_flight", "already being made; it is kept and not paid for again"
        elif has_clip and not fingerprints.shot_is_stale(shot):
            action, reason = "reuse", ""
        elif has_clip and fingerprints.aspect_changed(shot, project):
            action, reason = "generate", "the video's shape (aspect ratio) changed"
        elif has_clip and shot.provider == "lipsync" and voiceover_changed:
            action, reason = "generate", "lip-sync follows the voiceover, which changed"
        elif has_clip:
            action = "generate"
            reason = ("its place or length in the voiceover changed" if shot.provider == "lipsync"
                      else "edited since this clip was made")
        else:
            action, reason = "generate", "no clip yet"
        lipsync = shot.shot_type == "talking_head" and lipsync_on
        seconds = float(shot.duration_seconds or 5.0)
        new_clip_cost = seconds * (rates.cost_avatar_per_second if lipsync else _video_rate(shot))
        cost = new_clip_cost if action == "generate" or unsent else 0.0
        clip_cost += cost
        shots.append({"id": shot.id, "shot_order": shot.shot_order, "action": action, "reason": reason,
                      "lipsync": lipsync, "cost": round(cost, 4),
                      # What a new clip costs even when this one is reused.
                      "new_clip_cost": round(new_clip_cost, 4),
                      # A single re-roll would lip-sync to the old voiceover.
                      "needs_new_voiceover": lipsync and voiceover_changed})
    return {
        "voiceover": voiceover,
        "voiceover_changed": voiceover_changed,
        "voiceover_cost": round(voice_cost, 4),
        "shots": shots,
        "reuse": sum(1 for s in shots if s["action"] == "reuse"),
        "in_flight": sum(1 for s in shots if s["action"] == "in_flight"),
        "generate": sum(1 for s in shots if s["action"] == "generate"),
        "clip_cost": round(clip_cost, 4),
        "total": round(clip_cost + voice_cost, 4),
        "currency": "USD",
        "is_estimate": True,
        # Current clips the clip check flagged ("2 clips flagged by the check").
        "flagged": flagged,
        "flagged_count": len(flagged),
    }


def edit_impact(db: Session, project: models.VideoProject, *, op: str,
                shot_id: Optional[int] = None, after_shot_id: Optional[int] = None,
                duration: Optional[float] = None, shot_type: str = "b_roll") -> dict:
    """What adding (`op="add"`), duplicating or deleting a shot would put out
    of date, before it is done. Lip-synced clips are cut from their slice of
    the voiceover: a shot added or removed before them moves that slice, so
    the next Generate video makes them again (paid). Same rule and prices as
    render_plan. Also prices the new shot's own clip (add / duplicate)."""
    rates = get_settings()
    ordered = sorted(project.shots, key=lambda s: (s.shot_order, s.id))
    by_id = {s.id: s for s in ordered}
    lipsync_on = _lipsync_available(db, project)

    def rate(s: models.VideoShot) -> float:
        lipsync = s.shot_type == "talking_head" and lipsync_on
        return rates.cost_avatar_per_second if lipsync else _video_rate(s)

    new_shot: Optional[models.VideoShot] = None
    after: Optional[models.VideoShot] = None
    layout: list[Optional[models.VideoShot]] = list(ordered)  # None = the new shot
    if op == "delete":
        layout = [s for s in ordered if s.id != shot_id]
    else:
        if op == "duplicate":
            src = by_id.get(shot_id) if shot_id is not None else None
            if src is None:
                raise ValueError("shot not found in project")
            after = src
            new_shot = models.VideoShot(shot_type=src.shot_type, duration_seconds=src.duration_seconds,
                                        model_override=src.model_override)
        else:
            after = by_id.get(after_shot_id) if after_shot_id is not None else None
            new_shot = models.VideoShot(shot_type=shot_type, duration_seconds=float(duration or 5.0),
                                        model_override="")
        if after is not None and after.shot_type != "end_card":
            idx = ordered.index(after) + 1
        else:
            idx = len(ordered)
            while idx > 0 and ordered[idx - 1].shot_type == "end_card":
                idx -= 1
        layout.insert(idx, None)

    new_starts: dict[int, float] = {}
    t = 0.0
    for s in layout:
        if s is not None:
            new_starts[s.id] = t
        kind = new_shot.shot_type if s is None else s.shot_type
        if kind != "end_card":
            t += float((new_shot if s is None else s).duration_seconds or 0)

    stale: list[dict] = []
    if fingerprints.voice_source(project) != "silent":
        for s in _body_shots(project):
            if s.id not in new_starts or s.provider != "lipsync" or not s.clip_fingerprint:
                continue
            if s.status != "completed" or not s.clip_path or fingerprints.shot_is_stale(s):
                continue  # no clip, or already out of date (already priced by the render plan)
            if _active_job_for(db, s.id) is not None:
                continue
            if round(new_starts[s.id], 3) == round(_shot_start(project, s), 3):
                continue
            cost = float(s.duration_seconds or 5.0) * rate(s)
            stale.append({"id": s.id, "shot_order": s.shot_order, "cost": round(cost, 4)})
    new_cost = float(new_shot.duration_seconds or 5.0) * rate(new_shot) if new_shot is not None else 0.0
    stale_cost = sum(x["cost"] for x in stale)
    return {
        "stale_shots": stale,
        "stale_count": len(stale),
        "stale_cost": round(stale_cost, 4),
        "new_clip_cost": round(new_cost, 4),
        "currency": "USD",
        "is_estimate": True,
    }


def _music_path_if_any(project: models.VideoProject) -> Optional[Path]:
    p = Path(project.music_upload_path or "") if project.music_upload_path else None
    return p if p and p.exists() else None


class RenderCancelled(Exception):
    """Raised by the pipeline when a cancel request flips the render to
    status='cancelled' between cooperative checkpoints."""


def _check_cancel(db: Session, render: models.Render) -> None:
    """Cooperative cancel check. Reads the render's status from a fresh session so
    a parallel HTTP request that wrote status='cancelled' is visible."""
    probe = SessionLocal()
    try:
        fresh = probe.get(models.Render, render.id)
        if fresh and fresh.status == "cancelled":
            raise RenderCancelled()
    finally:
        probe.close()


def check_audio_prompt(prompt: str) -> None:
    """A clean deployment: a music or sound prompt gets the explicit-content
    check before the provider is paid (a music model may sing what the
    prompt asks for, and the bed is mixed into the video). Raises
    explicit_check.ExplicitPromptError (a ValueError). Nothing with adult
    features, nor for an app-written preset vetted at test time
    (services/vetted_audio.py)."""
    from . import explicit_check, vetted_audio

    text = (prompt or "").strip()
    if explicit_check.active() and text and not vetted_audio.is_vetted(text):
        explicit_check.check_prompt(text)


def generate_music_for_project(
    db: Session,
    project_id: int,
    *,
    prompt: str,
    duration_seconds: Optional[float] = None,
) -> dict:
    """Generate a music bed via the MusicProvider and save it as the project's
    music_upload_path. Overwrites any prior music.

    One call returns at most the active model's cap (ambient.music_cap_seconds,
    10 min for ElevenLabs): a longer request is asked for at the cap, and the
    renderer loops the track under the video. Returns {"path", "seconds",
    "requested", "capped"}; spend is attributed to the project."""
    from . import spend

    with spend.scope(project_id=project_id):
        return _generate_music_for_project(db, project_id, prompt=prompt, duration_seconds=duration_seconds)


def _generate_music_for_project(db: Session, project_id: int, *, prompt: str,
                                duration_seconds: Optional[float]) -> dict:
    from ..providers import get_music
    from .ambient import music_cap_seconds

    project = db.get(models.VideoProject, project_id)
    if project is None:
        raise ValueError(f"project {project_id} not found")
    if not prompt or not prompt.strip():
        raise ValueError("music prompt is empty")
    check_audio_prompt(prompt.strip())

    music = get_music()
    requested = float(duration_seconds or project.target_duration_seconds or 25)
    cap = music_cap_seconds()
    target = min(requested, cap)
    capped = target < requested
    if capped:
        log.info("music for project %s: %.0fs asked, the model makes at most %.0fs; the track loops",
                 project.id, requested, cap)
    try:
        data = music.generate(prompt=prompt.strip(), duration_seconds=target)
        ext = music.output_extension() or "mp3"
    except Exception as e:  # noqa: BLE001
        _log_provider_call(
            db,
            project_id=project.id,
            provider=music.__class__.__name__,
            endpoint="music.generate",
            request_summary={"prompt_chars": len(prompt), "requested": requested, "duration": target},
            response_summary={"error": str(e)[:500]},
            status="error",
        )
        raise

    # Remove any previous music file (any extension) so we never leave orphans.
    out_dir = storage.render_subdir(project.id)
    for stale in out_dir.glob("music.*"):
        try:
            stale.unlink()
        except OSError:
            pass
    if project.music_upload_path:
        try:
            Path(project.music_upload_path).unlink(missing_ok=True)
        except OSError:
            pass

    out_path = out_dir / f"music.{ext.lstrip('.')}"
    out_path.write_bytes(data)
    project.music_upload_path = str(out_path)
    db.commit()

    _log_provider_call(
        db,
        project_id=project.id,
        provider=music.__class__.__name__,
        endpoint="music.generate",
        request_summary={"prompt_chars": len(prompt), "requested": requested, "duration": target},
        response_summary={"bytes": len(data), "ext": ext, "delivered": target, "capped": capped},
    )
    return {"path": out_path, "seconds": target, "requested": requested, "capped": capped}


def render_project(db: Session, project_id: int, *, claim: Optional[str] = None,
                   claim_token: Optional[str] = None) -> Optional[models.Render]:
    """`claim`: the status the API claimed the project with ("generating");
    when it no longer holds (cancelled, or failed by the sweeper while the
    job waited in the queue) nothing is done and None is returned. The claim
    is consumed in the same commit that creates the Render row, after which
    Cancel works through the render."""
    if claim and not claim_held(db, project_id, claim, claim_token):
        return None
    project = db.get(models.VideoProject, project_id)
    if project is None:
        raise ValueError(f"project {project_id} not found")
    try:
        if not project.generated_plan_json:
            raise ValueError("project has no storyboard plan yet")
        plan = StoryboardPlan.model_validate(project.generated_plan_json)
        from .cost import estimate_for_project

        estimate = estimate_for_project(db, project, plan)
    except Exception as e:
        # Nothing was made: give up the claim so Generate works again.
        db.rollback()
        if claim and not consume_claim(db, project_id, claim, claim_token):
            db.rollback()  # cancelled or replaced meanwhile: leave that state
            raise
        if project.status == "generating":
            project.status = "failed"
            events.emit(db, "render", "project", project.id, "failed",
                        f"Render failed: {events.plain_error(str(e))}", detail=str(e)[:600],
                        url=events.project_url(project), project_id=project.id)
            db.commit()
        raise
    if claim and not consume_claim(db, project_id, claim, claim_token):
        db.rollback()
        return None
    render = models.Render(
        project_id=project.id,
        status="generating_audio",
        estimated_cost=estimate["total"],
    )
    db.add(render)
    # Mark the project itself as generating so clients polling project_status keep
    # polling while a worker-backed render runs in the background.
    project.status = "generating"
    db.flush()
    events.render_event(db, render, project, "started", detail="Making the voiceover")
    db.commit()
    db.refresh(render)
    from . import spend

    spend.bind(project_id=project.id, render_id=render.id)  # voiceover etc. count toward this render

    try:
        _check_cancel(db, render)
        # 0. Every safety check this render's paid steps will meet, before
        #    the voiceover is paid for.
        precheck_render(db, project, plan)
        # 1. audio. An unchanged voiceover is reused (not paid for again,
        #    and lip-synced clips cut from it stay in step); a failed
        #    synthesis stops here, before any clip is submitted.
        adopt_unfingerprinted_voiceover(db, project)  # an old voiceover is reused, as on Retry
        voice_fp = fingerprints.voice_fingerprint(db, project)
        audio_path = None
        if fingerprints.voice_source(project) == "tts":
            audio_path = _reusable_voiceover(db, project, voice_fp)
        if audio_path is None:
            audio_path = generate_audio(db, project, plan=plan, render_id=render.id)
        if audio_path:
            render.audio_path = str(audio_path)
            render.voice_fingerprint = voice_fp
        render.status = "generating_shots"
        events.render_event(db, render, project, "progress", detail="Making clips")
        db.commit()
        _check_cancel(db, render)

        from . import video_jobs

        # 2. Submit every body shot at once (they generate in parallel at the
        #    provider); end cards are drawn by compose. Completion arrives by
        #    webhook / sweeper and maybe_compose() runs compose exactly once.
        project = db.get(models.VideoProject, project.id)  # refresh
        # Shots whose clip no longer matches them wait for a new one: mark
        # them first, so a clip that lands while the rest are still being
        # submitted can't compose the video with their old clips.
        for shot in _body_shots(project):
            if shot.status == "completed" and fingerprints.shot_is_stale(shot) \
                    and _active_job_for(db, shot.id) is None:
                takes.ensure_current_take(db, shot)  # the old clip stays selectable
                shot.status = "pending"
        db.commit()
        body = 0
        for shot in project.shots:
            _check_cancel(db, render)
            if shot.shot_type == "end_card":
                shot.status = "completed"
                db.commit()
                continue
            body += 1
            db.refresh(shot)
            job = _active_job_for(db, shot.id)
            if job is not None and video_jobs.is_waiting(job) and waiting_clip_outdated(db, job):
                # Asked for before the shot was edited, and not sent yet.
                video_jobs.drop_waiting(db, job, "The shot was changed while it waited; asked for again.", tell=False)
                job = None
            if job is not None:
                # Still being made (a cancelled run, or a re-roll): never
                # submit and pay for it twice. This render waits for it.
                job.render_id = render.id
                job.context_json = {**(job.context_json or {}), "after": "compose"}
                db.commit()
                continue
            if shot.status == "completed" and shot.clip_path and Path(shot.clip_path).exists():
                continue  # reuse a clip that still matches the shot
            note = ""
            if shot.shot_type == "talking_head":
                ok = submit_talking_head(
                    db, project, shot, plan=plan, audio_path=render.audio_path,
                    start=_shot_start(project, shot), render_id=render.id,
                    voice_fingerprint=render.voice_fingerprint,
                )
                if ok is True:
                    continue
                note = ok or ""
                shot = db.get(models.VideoShot, shot.id)
            submit_shot_clip(db, project, shot, render_id=render.id, after="compose", note=note)
        if body == 0:
            raise RuntimeError("no clips were produced for any shot")
        maybe_compose(db, render.id)
        db.refresh(render)
        return render
    except RenderCancelled:
        log.info("render %s cancelled by user", render.id)
        # The render row was already flipped to 'cancelled' by the cancel endpoint;
        # mirror it onto the project so the editor leaves polling and offers Retry.
        render.status = "cancelled"
        render.error = ""
        project.status = "cancelled"
        db.commit()
        return render
    except Exception as e:  # noqa: BLE001
        log.exception("render failed")
        render.status = "failed"
        render.error = str(e)[:800]
        project.status = "failed"
        events.render_event(db, render, project, "failed", error=str(e))
        db.commit()
        alerts.render_failed("render", project.id, project.title, str(e))
        raise


@dataclass
class ComposeClip:
    """One body clip of a compose and where it came from."""

    path: Path
    # The shot's length: a longer clip is cut to it. None = play it whole.
    seconds: Optional[float] = None
    shot_id: Optional[int] = None
    shot_order: Optional[int] = None
    shot_type: str = ""
    take_id: Optional[int] = None
    fingerprint: str = ""
    provider_model: str = ""
    # Plays for exactly `seconds`: held on its last frame when shorter.
    exact: bool = False
    # The shot's planned length when `seconds` is longer than it: the last
    # clip held on to cover the voiceover (cover_voice). None = `seconds`.
    planned_seconds: Optional[float] = None
    # How long a held clip played before it was held (its footage, cut to
    # the shot's length): the hold's cap counts from it. A hook-lab variant
    # reads it from its base's record, so the opening is held the same way
    # as the version it is compared with. None: worked out from the file.
    own_seconds: Optional[float] = None
    # What the shot was made with, as the render recorded it (None: read
    # the shot row). The hook lab reads these, since a re-plan or a shot
    # delete can change or remove the row after the render.
    lipsynced: Optional[bool] = None
    reference_asset_ids: Optional[list[int]] = None
    reference_strategy: Optional[str] = None
    negative_prompt: Optional[str] = None


def clip_record(db: Session, project: models.VideoProject, clip: ComposeClip) -> dict:
    """What `clip`'s shot was made with, for the render's composition_json:
    whether it is lip-synced, its reference pictures, reference strategy
    and avoid list. The clip's own record when it has one (a hook-lab
    opening of a recorded base), else the shot row and take as they are."""
    shot = db.get(models.VideoShot, clip.shot_id) if clip.shot_id else None
    if shot is not None and shot.project_id != project.id:
        shot = None
    lipsynced = clip.lipsynced
    if lipsynced is None:
        lipsynced = False
        if clip.shot_type == "talking_head":
            take = db.get(models.ShotTake, clip.take_id) if clip.take_id else None
            lipsynced = (take.provider if take is not None else (shot.provider if shot else "")) == "lipsync"
    refs = clip.reference_asset_ids
    if refs is None:
        refs = reference_asset_ids(project, shot) if shot is not None else []
    strategy = clip.reference_strategy
    if strategy is None:
        strategy = (shot.reference_strategy if shot else "") or ""
    negative = clip.negative_prompt
    if negative is None:
        negative = (shot.negative_prompt if shot else "") or ""
    return {"lipsynced": bool(lipsynced), "reference_asset_ids": list(refs),
            "reference_strategy": strategy, "negative_prompt": negative}


def shot_clips(project: models.VideoProject) -> list[ComposeClip]:
    """The project's current body clips, in order (end cards are drawn by
    compose). Raises ValueError naming the shots that have no clip on disk."""
    clips: list[ComposeClip] = []
    missing: list[int] = []
    for shot in _body_shots(project):
        if not shot.clip_path or not Path(shot.clip_path).exists():
            missing.append(shot.shot_order)
            continue
        take = takes.current_take(shot)
        clips.append(ComposeClip(
            path=Path(shot.clip_path), seconds=float(shot.duration_seconds or 0) or None,
            shot_id=shot.id, shot_order=shot.shot_order, shot_type=shot.shot_type or "",
            take_id=take.id if take is not None else None, fingerprint=shot.clip_fingerprint or "",
            provider_model=shot.provider_model or ""))
    if missing:
        raise ValueError(f"shots not yet generated: {missing}")
    if not clips:
        raise ValueError("no shot clips available to recompose")
    return clips


def clip_seconds(clip: ComposeClip) -> float:
    """How long `clip` plays in the video: its file's length, cut to its
    shot's length when longer."""
    from .renderer import _probe_duration

    if clip.exact and clip.seconds:
        return float(clip.seconds)
    real = _probe_duration(clip.path) if clip.path.exists() else 0.0
    if clip.seconds and (not real or real > clip.seconds):
        return float(clip.seconds)
    return float(real or clip.seconds or 0.0)


def cover_voice(clips: list[ComposeClip], audio: Optional[Path], end_card: float, *,
                render_id: Optional[int] = None) -> list[ComposeClip]:
    """`clips` with the last one played longer when the voiceover runs past
    the body plus the end card: clips are cut to their shots' lengths and
    the video ends with the picture, so a long voiceover lost its last words
    (often the call to action). The last clip plays on (its own footage
    first, then held on its last frame) until the voice has finished, for
    VOICE_HOLD_MAX_SECONDS at most past the shot's planned length (also when
    the clip comes in already held, which is never shortened): a longer
    voiceover is cut at the end of the video, as voiceover_fit warns."""
    from dataclasses import replace

    from .renderer import _probe_duration

    if not clips or audio is None or not audio.exists():
        return clips
    voice = _probe_duration(audio)
    last = clips[-1]
    now = clip_seconds(last)
    short = voice - (sum(clip_seconds(c) for c in clips[:-1]) + now + end_card)
    if short <= 0.05:
        return clips
    # A clip already held (a hook-lab variant is composed from its base's
    # clips) plays on from its hold, but the cap counts from the length it
    # played before the base held it (as the base counted it): never held
    # twice over, and never longer than the base's hold for the same voice.
    own = held_from(last) if last.planned_seconds is not None else now
    limit = own + VOICE_HOLD_MAX_SECONDS
    longer = round(min(now + short + 0.05, limit), 3)
    cut = now + short - longer
    log.warning("render %s: voiceover runs %.2f s past the clips; the last clip plays on to %.2f s%s",
                render_id, short, longer,
                f" (held {VOICE_HOLD_MAX_SECONDS:g} s at most: the voice's last {cut:.2f} s are cut)"
                if cut > 0 else "")
    if longer <= now:
        return clips
    planned = last.planned_seconds if last.planned_seconds is not None else last.seconds
    return [*clips[:-1], replace(last, seconds=longer, exact=True, planned_seconds=planned, own_seconds=own)]


def held_from(clip: ComposeClip) -> float:
    """How long a held clip played before it was held: its recorded
    own_seconds, else its file's length cut to the shot's planned length
    (as clip_seconds counted it before the hold)."""
    from dataclasses import replace

    if clip.own_seconds is not None:
        return float(clip.own_seconds)
    if clip.planned_seconds is None:
        return clip_seconds(clip)
    return clip_seconds(replace(clip, seconds=float(clip.planned_seconds), exact=False, planned_seconds=None))


def voice_cut_seconds(clips: list[ComposeClip], audio: Optional[Path], end_card: float) -> float:
    """How much of the voiceover's end the video cuts off: the voice past
    the clips (as cover_voice left them) plus the end card. 0.0 when the
    whole voice is heard. Recorded on the render (composition_json
    "voice_cut_seconds") so the render page can say so."""
    from .renderer import _probe_duration

    if not clips or audio is None or not audio.exists():
        return 0.0
    past = _probe_duration(audio) - (sum(clip_seconds(c) for c in clips) + end_card)
    return round(past, 1) if past > 0.05 else 0.0


def base_captions(plan: StoryboardPlan, body_seconds: float, audio: Optional[Path] = None,
                  script: Optional[str] = None) -> list[CaptionTiming]:
    """The plan's captions, each while the voiceover `audio` says it
    (`script`: what it says, the plan's script by default), over the end
    card too when the voice runs on there. Spread over the video's body
    (its clips, not the end card) without a voice, or when they don't say
    what it says."""
    texts = [c.text for c in plan.caption_chunks]
    spoken = caption_timing.spoken_words(plan.cleaned_voice_script if script is None else script, audio) \
        if texts else None
    return caption_timing.follow(texts, spoken) or chunks_to_timed(plan.caption_chunks, max(body_seconds, 1.0))


def _compose(
    db: Session, project: models.VideoProject, render: models.Render, clips: list[ComposeClip],
    audio: Optional[Path], timed: list[CaptionTiming], *, plan: Optional[StoryboardPlan],
    voice_fingerprint: str = "", hook_window: Optional[float] = None,
    hook_variant_id: Optional[int] = None, hook_text: Optional[str] = None,
    script: Optional[str] = None, extra: Optional[dict] = None,
    settings: Optional[dict] = None,
) -> RenderOutputs:
    """Put one storyboard render together: compose `clips` (each cut to its
    shot length) with `audio`, the captions `timed`, the project's end card,
    music, brand and disclosure, in the render's own scratch dir
    (`tmp_<render id>/`, removed afterwards); move the outputs to
    `render_<id>.mp4/.jpg`; and record what was used on
    `render.composition_json`. Status, events and cost are the caller's.
    Used by compose_render, recompose_project and hook-lab variants."""
    from .hook_lab import first_sentence
    from .renderer import _probe_duration

    look = settings if settings is not None else compose_settings(db, project, plan)
    # A clean deployment, a last check before anything is drawn: the end
    # card, the disclosure and the captions may have been changed since the
    # plan was checked. Fails the render when refused.
    from . import explicit_check

    if explicit_check.active():
        # The spoken script too: a Re-compose reuses an older voiceover (no
        # new voice is made, so the voice check never runs) and says what
        # that audio says, which may differ from the captions.
        spoken = script if script is not None else (plan.cleaned_voice_script if plan is not None else "")
        explicit_check.check(look["cta_text"], look["disclosure_text"], hook_text,
                             "\n".join(t.text for t in timed), spoken or "")
    project_dir = storage.render_subdir(project.id)
    look = keep_music(look, project_dir, render.id)
    voice = voice_identity(db, project, audio, voice_fingerprint)
    audio = keep_voice(project, audio, project_dir, render.id)
    if audio is not None:
        render.audio_path = str(audio)
    work = render_files.scratch_dir(project_dir, render.id)
    end_card = END_CARD_SECONDS if look["cta_text"] else 0.0
    clips = cover_voice(clips, audio, end_card, render_id=render.id)
    voice_cut = voice_cut_seconds(clips, audio, end_card)
    used = [clip_seconds(c) for c in clips]
    try:
        outputs = compose(
            RenderInputs(
                project_id=project.id,
                out_dir=work,
                clip_paths=[c.path for c in clips],
                clip_seconds=[c.seconds for c in clips],
                clip_exact=[c.exact for c in clips],
                audio_path=audio,
                caption_timings=timed,
                caption_style=look["caption_style"] or "clean_white",
                disclosure_text=look["disclosure_text"] or None,
                cta_text=look["cta_text"] or None,
                aspect_ratio=look["aspect_ratio"] or project.aspect_ratio,
                music_path=Path(look["music_path"]) if look["music_path"] else None,
                music_volume=float(look["music_volume"]),
                end_card_bg_color=look["end_card_bg_color"],
                end_card_text_color=look["end_card_text_color"],
                logo_path=Path(look["logo_path"]) if look["logo_path"] else None,
                caption_color=look["caption_color"] or None,
            )
        )
        render.render_log = outputs.log
        render_files.finalize(db, render, outputs.final_video_path, outputs.thumbnail_path)
    except BaseException:
        render_files.drop_scratch(project_dir, render.id)
        for own in own_copies(project_dir, render.id):  # its copies (keep_music, keep_voice)
            own.unlink(missing_ok=True)
        raise
    if script is None and plan is None:
        raise ValueError("a compose without a plan must say its script")
    spoken = plan.cleaned_voice_script if script is None else script
    final = Path(render.final_video_path)
    render.composition_json = {
        "version": 1,
        "shots": [{
            "shot_id": c.shot_id, "shot_order": c.shot_order, "shot_type": c.shot_type,
            "take_id": c.take_id, "clip_path": str(c.path), "fingerprint": c.fingerprint,
            "provider_model": c.provider_model,
            # The shot's own length, and the length the last clip was held
            # to so the voiceover ends before the picture (None: not held).
            "planned_seconds": c.planned_seconds if c.planned_seconds is not None else c.seconds,
            "held_seconds": c.seconds if c.planned_seconds is not None else None,
            # How long a held clip played before the hold (the hold's cap
            # counts from it; a hook-lab opening holds it the same way).
            "own_seconds": round(held_from(c), 3) if c.planned_seconds is not None else None,
            "seconds": round(u, 3), **clip_record(db, project, c),
        } for c, u in zip(clips, used, strict=True)],
        "audio_path": str(audio) if audio else "",
        "voice_fingerprint": voice_fingerprint,
        "voice": voice,
        # Seconds of the voiceover's end the video cut off (the hold of the
        # last shot is capped): 0.0 when the whole voice is heard.
        "voice_cut_seconds": voice_cut,
        "captions": [{"start": round(t.start, 3), "end": round(t.end, 3), "text": t.text} for t in timed],
        "body_seconds": round(sum(used), 3),
        "end_card_seconds": END_CARD_SECONDS if look["cta_text"] else 0.0,
        "duration_seconds": round(_probe_duration(final), 3) if final.exists() else None,
        "aspect_ratio": look["aspect_ratio"] or project.aspect_ratio or "",
        "avatar_id": project.primary_avatar_id,
        "script": spoken or "",
        "hook": (hook_text if hook_text is not None
                 else (plan.hook if script is None else first_sentence(spoken or ""))),
        "hook_window_seconds": hook_window,
        "hook_variant_id": hook_variant_id,
        "settings": look,
        **(extra or {}),
    }
    if hook_variant_id is not None:
        render.hook_variant_id = hook_variant_id
    db.commit()
    return outputs


def file_sha256(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def keep_music(look: dict, project_dir: Path, render_id: int) -> dict:
    """`look` with its music bed pinned to this render: the project's
    music file keeps its name (music.<ext>) when music is made or uploaded
    again, so the render keeps its own copy
    (`render_<id>_music.<ext>`, a hard link when the disk allows it) and
    its checksum. Another opening of this render is composed with that
    copy, never with whatever music the project has by then. (The logo
    needs nothing: each upload is a new file.)"""
    import os
    import shutil

    src = Path(look.get("music_path") or "") if look.get("music_path") else None
    if src is None or not src.is_file():
        return look
    dst = project_dir / f"render_{render_id}_music{src.suffix}"
    if src != dst:
        dst.unlink(missing_ok=True)
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy2(src, dst)
    return {**look, "music_path": str(dst), "music_sha256": file_sha256(dst)}


_VOICE_COPY = re.compile(r"render_\d+_voice\.\w+")


def own_copies(project_dir: Path, render_id: int) -> list[Path]:
    """The render's own copies of its music bed and uploaded voiceover
    (keep_music, keep_voice): removed with the render's files."""
    return [*project_dir.glob(f"render_{render_id}_music.*"), *project_dir.glob(f"render_{render_id}_voice.*")]


def is_voice_copy(path: Path) -> bool:
    """A render's own copy of an uploaded voiceover (keep_voice)."""
    return bool(_VOICE_COPY.fullmatch(path.name))


def keep_voice(project: models.VideoProject, audio: Optional[Path], project_dir: Path,
               render_id: int) -> Optional[Path]:
    """`audio`, pinned to this render when it is an uploaded voiceover: the
    upload keeps its name (voiceover.<ext>) when a new one is uploaded, so
    the render keeps its own copy (`render_<id>_voice.<ext>`, a hard link
    when the disk allows it), like keep_music does for the music. A
    synthesized voiceover needs nothing: each synthesis is a new file."""
    import os
    import shutil

    if audio is None or not audio.is_file():
        return audio
    upload = Path(project.voiceover_upload_path) if project.voiceover_upload_path else None
    if audio != upload and not is_voice_copy(audio):
        return audio
    dst = project_dir / f"render_{render_id}_voice{audio.suffix}"
    if audio != dst:
        dst.unlink(missing_ok=True)
        try:
            os.link(audio, dst)
        except OSError:
            shutil.copy2(audio, dst)
    return dst


def voice_identity(db: Session, project: models.VideoProject, audio: Optional[Path], voice_fp: str) -> dict:
    """What a render's voiceover was spoken with, recorded in its
    composition_json["voice"]: {"source": "upload"} for an uploaded
    recording, {"source": "tts", voice_id, default_voice, model, options}
    for a synthesized one, {"source": "silent"} without one. {} when it
    isn't known (an older voiceover from a render that didn't record it)."""
    if audio is None:
        return {"source": "silent"}
    upload = Path(project.voiceover_upload_path) if project.voiceover_upload_path else None
    if audio == upload or is_voice_copy(audio):
        return {"source": "upload"}
    if voice_fp and fingerprints.voice_source(project) == "tts" \
            and voice_fp == fingerprints.voice_fingerprint(db, project):
        return {"source": "tts", **fingerprints.tts_identity(db, project)}
    # An older voiceover kept under the clips: what the render that made it recorded.
    R = models.Render
    q = (db.query(R).filter(R.project_id == project.id, R.audio_path == str(audio),
                            R.hook_variant_id.is_(None), R.composition_json.isnot(None))
         .order_by(R.id.desc()))
    if voice_fp:
        q = q.filter(R.voice_fingerprint == voice_fp)
    for r in q.limit(20):
        voice = (r.composition_json or {}).get("voice")
        if voice:
            return dict(voice)
    return {}


def compose_settings(db: Session, project: models.VideoProject, plan: Optional[StoryboardPlan]) -> dict:
    """The project's compose look right now (CTA, captions, music, brand,
    disclosure), as recorded in composition_json["settings"]: a hook-lab
    variant is composed with its base render's, so only its opening differs."""
    brand = _brand_kit_for(db, project)
    music = _music_path_if_any(project)
    logo = Path(brand.logo_path) if brand and brand.logo_path and Path(brand.logo_path).exists() else None
    disclosure = _disclosure_for(project, plan, brand) if plan is not None else None
    return {
        "cta_text": project.cta_text or "",
        "caption_style": project.caption_style or "clean_white",
        "disclosure_text": disclosure or "",
        "aspect_ratio": project.aspect_ratio or "",
        "music_path": str(music) if music else "",
        "music_volume": float(project.music_volume or 0.25),
        "end_card_bg_color": brand.end_card_bg_color if brand else "#0E0E12",
        "end_card_text_color": brand.end_card_text_color if brand else "#FFFFFF",
        "logo_path": str(logo) if logo else "",
        "caption_color": (brand.primary_color if brand else "") or "",
    }


def compose_render(db: Session, render_id: int) -> models.Render:
    """FFmpeg composition for a storyboard render whose clips are all in
    (called once by maybe_compose)."""
    render = db.get(models.Render, render_id)
    project = db.get(models.VideoProject, render.project_id)
    plan = StoryboardPlan.model_validate(project.generated_plan_json)
    try:
        _check_cancel(db, render)
        clips = shot_clips(project)
        audio = Path(render.audio_path) if render.audio_path else None
        timed = base_captions(plan, sum(clip_seconds(c) for c in clips), audio)
        _compose(db, project, render, clips, audio, timed, plan=plan, voice_fingerprint=render.voice_fingerprint or "")
        render.status = "completed"
        _settle_project(db, project, "completed")
        events.render_event(db, render, project, "completed")
        db.commit()
        _settle_render_cost(db, render)
        render_files.prune(db, project.id)
        _after_compose(db, project.id, clips)
        return render
    except RenderCancelled:
        # The project's status is the cancel's own (it wrote it): by now a
        # Retry may have claimed the project again.
        render.status = "cancelled"
        render.error = ""
        db.commit()
        _after_compose(db, project.id)
        return render
    except Exception as e:  # noqa: BLE001
        log.exception("compose failed")
        _fail_render(db, render, project, str(e), composing=True)
        _after_compose(db, project.id)
        raise


def _settle_render_cost(db: Session, render: models.Render) -> None:
    """Actual cost = what providers reported for this render's jobs."""
    from . import spend

    render.actual_cost = spend.render_actual_cost(db, render)
    db.commit()


def _latest_voiceover(db: Session, project: models.VideoProject) -> Optional[str]:
    """The newest render's voiceover file, if it's still on disk."""
    latest = _latest_audio_render(db, project.id)
    return latest.audio_path if latest is not None else None


def _submit_regen(db: Session, project: models.VideoProject, shot: models.VideoShot, *, after: str) -> None:
    """Re-roll one shot the same way a full render makes it: talking-head
    shots go to the lip-sync model with their slice of the latest voiceover
    (falling back to the video model, with a note, if that isn't possible);
    everything else goes to the video model."""
    note = ""
    if shot.shot_type == "talking_head" and project.generated_plan_json:
        voice_fp = fingerprints.voice_fingerprint(db, project)
        audio = _reusable_voiceover(db, project, voice_fp)
        if audio is None:
            latest = _latest_audio_render(db, project.id)
            audio, voice_fp = (latest.audio_path, latest.voice_fingerprint) if latest is not None else (None, "")
        if audio is not None:
            ok = submit_talking_head(
                db, project, shot, plan=StoryboardPlan.model_validate(project.generated_plan_json),
                audio_path=audio, start=_shot_start(project, shot), render_id=None, after=after,
                voice_fingerprint=voice_fp,
            )
            if ok is True:
                return
            note = ok or ""
            shot = db.get(models.VideoShot, shot.id)
    submit_shot_clip(db, project, shot, after=after, note=note)


def regenerate_shot(
    db: Session, project_id: int, shot_id: int, *, recompose: bool = True
) -> None:
    """Regenerate one shot's clip (async). With `recompose`, the project is
    recomposed once the new clip is back."""
    project = db.get(models.VideoProject, project_id)
    shot = db.get(models.VideoShot, shot_id)
    if not project or not shot or shot.project_id != project.id:
        raise ValueError("shot not found in project")
    if project.mode == "ambient_loop":
        # Backstop for the API's 409: an Ambient loop clip is made on the
        # Ambient page (from the scene picture), never re-rolled here.
        raise ValueError("an Ambient scene's clip can't be re-rolled as a storyboard shot")
    if not recompose:
        _submit_regen(db, project, shot, after="none")
        return
    # The same barrier as the bulk re-roll: until the clip is submitted,
    # nothing may read "regenerating" with no clip pending as "all back".
    project.status = "submitting"
    db.commit()
    try:
        _submit_regen(db, project, shot, after="recompose")
    finally:
        _rerolls_submitted(db, project_id)


def _rerolls_submitted(db: Session, project_id: int) -> None:
    """Every re-roll of a request is submitted (or failed to be): recompose
    when the last clip is back, or now if they all are already."""
    from sqlalchemy import update as sa_update

    db.rollback()
    P = models.VideoProject
    ours = db.execute(sa_update(P).where(P.id == project_id, P.status == "submitting")
                      .values(status="regenerating").execution_options(synchronize_session=False))
    db.commit()
    if ours.rowcount == 1:  # else cancelled meanwhile: the project isn't ours any more
        db.refresh(db.get(P, project_id))
        maybe_recompose(db, project_id)


def regenerate_shots_bulk(
    db: Session, project_id: int, shot_ids: list[int], *, recompose: bool = True
) -> list[int]:
    """Regenerate several shots at once (submitted in parallel); recompose
    once, after the last one is back. Returns the ids that were submitted."""
    project = db.get(models.VideoProject, project_id)
    if project is None:
        raise ValueError(f"project {project_id} not found")
    if project.mode == "ambient_loop":
        raise ValueError("an Ambient scene's clip can't be re-rolled as a storyboard shot")
    by_id = {s.id: s for s in project.shots}
    targets = [by_id[i] for i in shot_ids if i in by_id and by_id[i].shot_type != "end_card"]
    if recompose and targets:
        # Barrier: maybe_recompose only acts on "regenerating", so a clip that
        # completes while the rest are still being submitted (mock/inline, or
        # a very fast provider) can't recompose with the others' old clips.
        project.status = "submitting"
        db.commit()
    from ..providers.openrouter_errors import CREDIT, kind_of

    submitted: list[int] = []
    # A credit error stops it: the remaining shots would meet the same limit.
    # (Credit held by running jobs isn't one: those clips wait in line.)
    for shot in targets:
        if recompose:
            db.refresh(project)
            if project.status != "submitting":
                break  # cancelled: nothing more is sent
        try:
            _submit_regen(db, project, shot, after="recompose" if recompose else "none")
            submitted.append(shot.id)
        except Exception as e:  # noqa: BLE001
            log.exception("bulk regen failed for shot %s", shot.id)
            if kind_of(e) == CREDIT:
                break
    if recompose and targets:
        _rerolls_submitted(db, project_id)
    return submitted


def _latest_completed_audio(db: Session, project_id: int) -> Optional[Path]:
    """Find the audio file from the latest render that has one, if it still exists on disk."""
    rows = (
        db.query(models.Render)
        .filter(models.Render.project_id == project_id, models.Render.hook_variant_id.is_(None))
        .order_by(models.Render.created_at.desc())
        .all()
    )
    for r in rows:
        if r.audio_path and Path(r.audio_path).exists():
            return Path(r.audio_path)
    return None


def _recompose_voiceover(db: Session, project: models.VideoProject) -> tuple[Optional[Path], str]:
    """The voiceover a recompose puts under the clips, and its fingerprint.

    The current one (made with "Make voiceover", or by the last render) when
    it is on disk, so a shot re-rolled against it stays in step and the
    captions match what is said. The last render's voiceover instead when the
    lip-synced clips were all cut from that one (nothing was re-rolled
    against the new voiceover yet): swapping it would put every one of them
    out of step. An uploaded voiceover is the upload file itself: each
    render plays its own copy of it (keep_voice), so a newly uploaded
    recording is found there, never under an older render."""
    old_audio = _latest_completed_audio(db, project.id)
    source_render = _latest_audio_render(db, project.id)
    # Same voiceover file as before: keep knowing what it was made from.
    old_fp = (source_render.voice_fingerprint
              if source_render is not None and old_audio and source_render.audio_path == str(old_audio)
              else "")
    voice_fp = fingerprints.voice_fingerprint(db, project)
    if fingerprints.voice_source(project) == "upload":
        current = project.voiceover_upload_path if voice_fp != old_fp else None
        if current is not None and old_audio is not None and Path(current) == old_audio:
            # An older render played the upload file itself: it holds the new recording now.
            return old_audio, voice_fp
    else:
        current = _reusable_voiceover(db, project, voice_fp) if voice_fp else None
    if current is None or (old_audio is not None and Path(current) == old_audio):
        return old_audio, old_fp
    clips = _lipsynced_clips(project)
    if (old_fp and any(_clip_follows_voice(db, project, s, old_fp) for s in clips)
            and not any(_clip_follows_voice(db, project, s, voice_fp) for s in clips)):
        return old_audio, old_fp
    return Path(current), voice_fp


def is_own_voice(project: models.VideoProject, audio: Optional[Path]) -> bool:
    """`audio` is an uploaded voiceover: the upload file itself
    (voiceover.<ext>), or a render's own copy of one (keep_voice).
    Synthesized voiceovers are voice_<...>.m4a, never these names."""
    if audio is None:
        return False
    audio = Path(audio)
    upload = project.voiceover_upload_path
    return (is_voice_copy(audio) or audio.name.startswith("voiceover.")
            or bool(upload and audio == Path(upload)))


def recompose_plays_own_voice(db: Session, project: models.VideoProject) -> bool:
    """A recompose would put an uploaded voiceover under the clips: the
    source is the upload, or a source switched to tts falls back to the
    audio of a render that played one."""
    audio, _ = _recompose_voiceover(db, project)
    return audio is not None and audio.exists() and is_own_voice(project, audio)


def _spoken_texts(db: Session, project: models.VideoProject, audio: Optional[Path],
                  audio_fp: str) -> Optional[dict]:
    """{script, hook_text} to record for a recompose whose voiceover is not
    the current script's (the edited script has not been voiced yet, so the
    old voiceover is kept): what that audio says, from the render that made
    it, or empty so readers don't take the unspoken plan text for it. None
    when the audio is the current script's (the plan's text is right)."""
    if audio is None or fingerprints.voice_source(project) != "tts":
        return None
    if audio_fp and audio_fp == fingerprints.voice_fingerprint(db, project):
        return None
    R = models.Render
    q = (db.query(R).filter(R.project_id == project.id, R.audio_path == str(audio),
                            R.hook_variant_id.is_(None), R.composition_json.isnot(None))
         .order_by(R.id.desc()))
    if audio_fp:
        q = q.filter(R.voice_fingerprint == audio_fp)
    for r in q.limit(20):
        comp = r.composition_json or {}
        if comp.get("script"):
            return {"script": str(comp["script"]), "hook_text": str(comp.get("hook") or "")}
    return {"script": "", "hook_text": "", "extra": {"spoken_unknown": True}}


def recompose_project(db: Session, project_id: int) -> models.Render:
    """Re-run only the FFmpeg composition step, reusing existing shot clips + audio.

    Used when a single shot has been regenerated and the user wants the final video
    rebuilt without paying for audio synthesis or other shots again. Creates a new
    Render row so the history of versions is preserved.
    """
    project = db.get(models.VideoProject, project_id)
    if project is None:
        raise ValueError(f"project {project_id} not found")
    if not project.generated_plan_json:
        if project.status == "generating":
            # Claimed (Retry, or a re-roll's recompose) but nothing to put
            # together: don't leave it spinning with its claim consumed.
            project.status = stranded_status(project)
            db.commit()
        raise ValueError("project has no storyboard plan yet")

    plan = StoryboardPlan.model_validate(project.generated_plan_json)

    try:
        clips = shot_clips(project)
    except ValueError:
        if project.status == "generating":
            # Claimed by Retry (or a re-roll's recompose): don't leave it spinning.
            project.status = "failed"
            db.commit()
        raise

    audio, audio_fp = _recompose_voiceover(db, project)
    from . import content_mode

    if audio is not None and is_own_voice(project, audio) and not content_mode.own_audio_allowed():
        # A clean deployment: an uploaded voiceover (one from before the
        # switch, or a render's copy of it) can't be checked, so it is
        # never put under a video, whichever way the recompose came.
        if project.status == "generating":
            project.status = "failed"
            db.commit()
        raise VoiceoverFailed(content_mode.VOICEOVER_UPLOAD_OFF)

    render = models.Render(
        project_id=project.id,
        status="rendering",
        audio_path=str(audio) if audio else "",
        voice_fingerprint=audio_fp,
    )
    db.add(render)
    db.flush()
    events.render_event(db, render, project, "started", detail="Putting the video together")
    db.commit()
    db.refresh(render)

    try:
        spoken = _spoken_texts(db, project, audio, audio_fp)
        timed = base_captions(plan, sum(clip_seconds(c) for c in clips), audio, (spoken or {}).get("script"))
        _check_cancel(db, render)
        _compose(db, project, render, clips, audio, timed, plan=plan, voice_fingerprint=audio_fp,
                 **(spoken or {}))
        render.status = "completed"
        _settle_project(db, project, "completed")
        events.render_event(db, render, project, "completed")
        db.commit()
        render_files.prune(db, project.id)
        _after_compose(db, project.id, clips)
        return render
    except RenderCancelled:
        log.info("recompose %s cancelled by user", render.id)
        # As compose_render: the cancel wrote the project's status.
        render.status = "cancelled"
        render.error = ""
        db.commit()
        _after_compose(db, project.id)
        return render
    except Exception as e:  # noqa: BLE001
        log.exception("recompose failed")
        render.status = "failed"
        render.error = str(e)[:800]
        if project.status == "generating":
            _settle_project(db, project, "failed")  # nothing else will move it on
        events.render_event(db, render, project, "failed", error=str(e))
        db.commit()
        _after_compose(db, project.id)
        raise


STUDIO_DELETED = "deleted"  # tombstone: the row stays so its id is never reused
STUDIO_RUNNING = ("pending", "submitted", "polling")


def studio_failed_alert(error: str) -> None:
    """One ops alert per burst of Studio failures (a failed batch is one alert)."""
    alerts.send("studio-failed", "Studio job failed", (error or "")[:600])


def check_start_picture(db: Session, row, negative: str = "", opens_on: Sequence[int] = ()) -> None:  # noqa: ANN001
    """The safety check of a clip that starts from a picture (a Studio clip
    or a storyboard shot): the words behind the picture together with the
    clip's own (picture_change.check_request). `opens_on`: the reference
    pictures it opens on when none was chosen (picture_change.opening_assets).
    Raises UnsafeScriptError."""
    from .picture_change import check_request

    check_request(db, row, negative, kind="video", opens_on=opens_on)


def shot_opens_on(db: Session, project: models.VideoProject, shot: models.VideoShot) -> list[int]:
    """The reference pictures a shot's clip opens on: none when a starting
    picture was chosen for it (it is the one picture sent)."""
    from .picture_change import opening_assets

    if shot.starts_from_picture:
        return []
    return opening_assets(db, _resolve_model(db, shot.model_override or _active_model("video")),
                          shot.reference_strategy or "input_references", reference_asset_ids(project, shot))


def check_shot_start(db: Session, project: models.VideoProject, shot: models.VideoShot, negative: str) -> None:
    """check_start_picture for a storyboard shot, whichever picture its clip
    starts from, before anything is made. Not for a talking head that will
    be lip-synced: it uses none of them (when it falls back to a clip after
    all, submit_shot_clip checks)."""
    from ..providers import get_avatar

    if shot.shot_type == "talking_head" and _hero_portrait(db, project) is not None and get_avatar():
        return
    opens_on = shot_opens_on(db, project, shot)
    if shot.starts_from_picture or opens_on:
        check_start_picture(db, shot, negative, opens_on)


def filtered_opening(db: Session, row, refs: list[ImageRef], opens_on: Sequence[int],  # noqa: ANN001
                     negative: str = "") -> list[ImageRef]:
    """`refs` (from the same asset ids, in the same order) with the content
    filter kept on for those the clip opens on, when it must be
    (picture_change.filter_on)."""
    from dataclasses import replace

    from .picture_change import filter_on

    n = len(opens_on)
    if not n or not filter_on(db, row, negative, opens_on):
        return refs
    return [replace(r, cast_picture=True, adult_ok=False) for r in refs[:n]] + refs[n:]


def studio_first_frame(db: Session, job: Union[models.AssetGenerationJob, models.VideoShot],
                       negative: str = "") -> Optional[ImageRef]:
    """The picture an "Animate this" clip (or a storyboard shot's clip, when
    one was chosen for it) starts from, at a URL the provider
    can fetch, or None when the job has none. Raises ValueError when the
    picture is gone. The content filter stays on for a picture whose words,
    with the clip's, name a minor (picture_change.filter_on)."""
    from dataclasses import replace

    from .picture_change import filter_on

    ref = _first_frame(db, job)
    if ref is not None and filter_on(db, job, negative):
        ref = replace(ref, cast_picture=True, adult_ok=False)
    return ref


def _first_frame(db: Session, job: Union[models.AssetGenerationJob, models.VideoShot]) -> Optional[ImageRef]:
    if job.first_frame_job_id:
        src = db.get(models.AssetGenerationJob, job.first_frame_job_id)
        if (src is None or src.status == STUDIO_DELETED or src.output_kind != "image"
                or not src.result_path or not Path(src.result_path).exists()):
            raise ValueError("the picture this clip starts from was deleted")
        from . import public_media
        from .content_mode import adult_ok_avatars

        # A cutout or upscale of a Cast picture, or a saved frame of a clip
        # made from one, is still that character's picture (a newly made
        # Studio picture isn't).
        marked = adult_ok_avatars()
        avatar_id, source_id = studio_cast_source(db, src, marked)
        return ImageRef(url=public_media.publish(storage.reference_copy(Path(src.result_path))),
                        role="scene" if avatar_id is None else "character",
                        name="first frame", frame_type="first_frame",
                        adult_ok=avatar_adult_ok(avatar_id, source_id, marked))
    if job.first_frame_asset_id:
        asset = db.get(models.Asset, job.first_frame_asset_id)
        if asset is None or not (asset.mime_type or "").startswith("image/"):
            raise ValueError("the picture this clip starts from was deleted")
        from .content_mode import adult_ok_avatars

        # A Cast character's picture is that character's likeness, first
        # frame or not: unless the character is marked "adult content
        # allowed", the content filter stays on for it.
        cast = asset.owner_kind == "avatar" and asset.asset_type != "logo"
        return ImageRef(url=storage.public_url_for_token(asset.public_token),
                        role="character" if cast else "scene",
                        name="first frame", frame_type="first_frame",
                        adult_ok=cast and _exempt_asset(asset, adult_ok_avatars()))
    return None


def _studio_job_deleted(db: Session, job_id: int) -> bool:
    status = db.query(models.AssetGenerationJob.status).filter(
        models.AssetGenerationJob.id == job_id).scalar()
    return status is None or status == STUDIO_DELETED


def _ran_on(image) -> Optional[dict]:
    """The Sogni editor the provider's last picture really ran on (reference
    pictures go to Sogni's edit_image), else None: other providers have no
    last_route."""
    from ..providers import sogni as _sogni

    return _sogni.ran_on(getattr(image, "last_route", None)) if image is not None else None


def _options_with_ran_on(options: Optional[dict], ran_on: Optional[dict]) -> dict:
    """A job's options with "ran_on" set (or dropped); the rest (an
    upscale's factor) stays as it is."""
    out = {k: v for k, v in dict(options or {}).items() if k != "ran_on"}
    if ran_on:
        out["ran_on"] = ran_on
    return out


def studio_clip_audio(job: models.AssetGenerationJob) -> bool:
    """Whether a Studio clip asks its video model for sound: yes unless
    it was turned off (options "audio": false). A clip made before the
    choice existed counts as yes."""
    audio = (job.options_json or {}).get("audio")
    return audio if isinstance(audio, bool) else True


def options_with_audio(options: Optional[dict], audio: bool) -> dict:
    """A job's options with "audio" set; the rest stays as it is."""
    return {**dict(options or {}), "audio": bool(audio)}


def _finish_studio_image(db: Session, job: models.AssetGenerationJob, data: bytes, *,
                         sized: bool = False, ran_on: Optional[dict] = None) -> models.AssetGenerationJob:
    """Store a finished picture for a Studio job and complete it. Deleted
    in Studio while the provider worked: the picture is dropped (it was
    still billed). The write is conditional too, so a delete or cancel in
    between can't be undone by this result. `sized` also records the
    picture's real size (operation results: cutouts and upscales);
    `ran_on`, the Sogni editor that really made it (options["ran_on"])."""
    if _studio_job_deleted(db, job.id):
        db.rollback()
        return job
    ext, _mime, w, h = storage.image_info(data)
    path = storage.save_generated_bytes(data, extension=ext, subdir_name="images")
    values = {"result_path": str(path), "status": "completed",
              "provider": job.provider, "provider_model": job.provider_model}
    if sized and w and h:
        values.update(result_width=w, result_height=h)
    if ran_on or "ran_on" in (job.options_json or {}):
        values["options_json"] = _options_with_ran_on(job.options_json, ran_on)
    done = db.query(models.AssetGenerationJob).filter(
        models.AssetGenerationJob.id == job.id,
        models.AssetGenerationJob.status.in_(STUDIO_RUNNING),
    ).update(values, synchronize_session=False)
    if done:
        events.studio_event(db, job, "completed")
    db.commit()
    if not done:
        Path(path).unlink(missing_ok=True)
    db.refresh(job)
    return job


def change_source(db: Session, job: models.AssetGenerationJob) -> ImageRef:
    """The picture a "Change this" job changes, at a URL the provider can
    fetch. Sent as studio_first_frame sends a clip's starting picture: a
    Cast character's picture, or a copy of one however many steps back, is
    that character's likeness, and unless the character is marked "adult
    content allowed" the content filter stays on for it. ValueError when
    the picture is gone."""
    if job.source_asset_id:
        refs = _asset_refs(db, [job.source_asset_id])
        if not refs:
            raise ValueError("The original picture was deleted")
        return refs[0]
    src = db.get(models.AssetGenerationJob, job.source_job_id) if job.source_job_id else None
    if (src is None or src.status == STUDIO_DELETED or src.output_kind != "image"
            or not src.result_path or not Path(src.result_path).exists()):
        raise ValueError("The original picture was deleted")
    from . import public_media
    from .content_mode import adult_ok_avatars

    marked = adult_ok_avatars()
    avatar_id, source_id = studio_cast_source(db, src, marked)
    return ImageRef(url=public_media.publish(storage.reference_copy(Path(src.result_path))),
                    role="scene" if avatar_id is None else "character",
                    adult_ok=avatar_adult_ok(avatar_id, source_id, marked))


def _run_picture_change(db: Session, job: models.AssetGenerationJob) -> models.AssetGenerationJob:
    """A new version of the job's source picture, changed as its prompt says
    (picture_change). The prompt is checked like any picture's (in the API
    before it is queued, and by the provider); no avoid list is added, so
    the sentence stays what the user wrote.

    The picture holds half of what is asked for, so the check also reads the
    whole request (picture_change.whole_request: the words the picture was
    made from, then the sentence), as it would read one prompt saying both.
    When that names a minor, the picture is sent as a Cast picture nobody's
    tick covers, which turns the provider's own content check on, as a
    prompt naming one does. The same when the picture's history is longer
    than is read (picture_change.history)."""
    from dataclasses import replace

    from ..providers import get_image
    from ..providers import runware as _runware
    from ..providers import sogni as _sogni
    from . import image_ops, picture_change
    from .image_settings import best_image_settings, nearest_listed_aspect

    picture_change.check_request(db, job, kind="image")
    ref = change_source(db, job)
    if picture_change.filter_on(db, job):
        ref = replace(ref, cast_picture=True, adult_ok=False)
    model = _resolve_model(db, job.provider_model or _active_model("image"))
    if (_runware.is_runware(model) and provider_label("image", model) == "runware"
            and not _runware.takes_reference_pictures(model, fetch=True)):
        # Its own description, read now, says it works from words only:
        # nothing is paid for a picture that would ignore the original.
        raise ValueError(f"{model} can't work from a picture; try another model")
    image = get_image(model) if routes_per_model("image", model) else get_image()
    job.provider = provider_label("image", model)
    job.provider_model = model
    db.commit()
    settings = dict(best_image_settings(model, job.aspect_ratio or "9:16") or {})
    if _sogni.is_sogni(model):
        # Its editor changes this picture as told, keeping the picture's own shape.
        settings["reference_intent"] = "same_place"
    else:
        # The shape nearest the picture's own that the model offers (a 3:4
        # picture stays 3:4 where it can), not only Studio's three.
        try:
            w, h = image_ops.source_dims(db, source_job_id=job.source_job_id, source_asset_id=job.source_asset_id)
        except image_ops.OpError:
            w, h = 0, 0
        near = nearest_listed_aspect(model, w, h)
        if near:
            settings["aspect_ratio"] = near
    data = image.generate(model=model, prompt=job.prompt, references=[ref], negative_prompt="",
                          settings=settings or None)
    return _finish_studio_image(db, job, data, ran_on=_ran_on(image))


def _run_studio_operation(db: Session, job: models.AssetGenerationJob) -> models.AssetGenerationJob:
    """Remove the background of, or upscale, the job's source picture (a
    Studio result or a Cast picture), or save a frame of a Studio clip. No
    prompt, so no safety check: the operation makes nothing new, it only
    cuts out, enlarges or copies a frame of a clip made from a checked
    prompt, or joins such clips; the result stays the picture it was made
    from wherever it is used next (studio_cast_source). A frame of an
    uploaded video is checked before it is stored, in the API, and so is a
    frame of a clip with pictures of one: video_ops.checked_grab."""
    from ..providers import get_image_op
    from . import image_ops, photo_uploads, picture_change, video_ops
    from . import model_registry as reg

    if job.operation == video_ops.OP:
        # A frame of a Studio clip, queued because the API couldn't grab it
        # itself (no ffmpeg there), or run again: grabbed here, free.
        data, seconds = video_ops.grab_for_job(db, job)
        return video_ops.finish(db, job, data, seconds)
    if job.operation == video_ops.JOIN_OP:
        # Finished Studio clips played back to back, joined here: free.
        return video_ops.run_join(db, job)
    if job.operation == video_ops.UPLOAD_OP:
        # Finished when it was uploaded; there is nothing to run again.
        raise ValueError("An uploaded video can't be made again; upload it again")
    if job.operation == photo_uploads.OP:
        raise ValueError("An uploaded photo can't be made again; upload it again")
    if job.operation == picture_change.OP:
        return _run_picture_change(db, job)
    kind = image_ops.kind_for(job.operation)
    model = job.provider_model or reg.active_model(kind)
    provider = get_image_op(kind, model)
    job.provider = reg.provider_for(kind, model)
    job.provider_model = model
    db.commit()
    raw, mime = image_ops.load_source(db, job)
    data = provider.run(job.operation, model, raw, mime, dict(job.options_json or {}))  # type: ignore[arg-type]
    return _finish_studio_image(db, job, data, sized=True)


def run_studio_job(db: Session, job_id: int) -> models.AssetGenerationJob:
    job = db.get(models.AssetGenerationJob, job_id)
    if job is None:
        raise ValueError(f"studio job {job_id} not found")
    # The worker's claim already set "submitted"; this only moves a job
    # started another way, and never undoes a Cancel that landed between
    # the claim and here.
    from sqlalchemy import update as _update

    moved = db.execute(_update(models.AssetGenerationJob)
                       .where(models.AssetGenerationJob.id == job_id,
                              models.AssetGenerationJob.status.in_(("pending", "submitted")))
                       .values(status="submitted")).rowcount
    db.commit()
    db.refresh(job)
    if moved != 1:
        log.info("studio job %s is %s; not starting it", job_id, job.status)
        return job
    image = None
    try:
        if job.operation:
            return _run_studio_operation(db, job)
        # The user's order, each with its role and name (an ingredient was
        # always sent as a "scene" before, in database order).
        refs = _asset_refs(db, list(job.reference_asset_ids_json or []))

        if job.output_kind == "image":
            from ..providers import get_image

            model = _resolve_model(
                db,
                job.provider_model or _active_model("image"),
            )
            image = get_image(model) if routes_per_model("image", model) else get_image()
            job.provider = provider_label("image", model)
            job.provider_model = model
            db.commit()
            # Scenes and objects are landscape; characters, and pictures made
            # for nobody, are portraits (Studio's 9:16 tiles). Without it
            # Sogni made square images.
            from .image_settings import best_image_settings

            aspect = job.aspect_ratio or ("16:9" if job.owner_kind == "ingredient" else "9:16")
            data = image.generate(model=model, prompt=job.prompt, references=refs,
                                  negative_prompt=effective_negative("image", job.negative_prompt or ""),
                                  settings=best_image_settings(model, aspect) or None)
            # Deleted in Studio while the provider worked: drop the image
            # (it was still billed). The write below is conditional too, so
            # a delete in between can't be undone by this result.
            return _finish_studio_image(db, job, data, ran_on=_ran_on(image))
        else:  # video_clip — async: completes via webhook / sweeper
            from . import video_jobs

            model = _resolve_model(db, job.provider_model or _active_model("video"))
            video = get_video(model) if routes_per_model("video", model) else get_video()
            job.provider = provider_label("video", model)
            job.provider_model = model
            moved = db.query(models.AssetGenerationJob).filter(
                models.AssetGenerationJob.id == job.id,
                models.AssetGenerationJob.status.in_(("pending", "submitted")),
            ).update({"status": "polling", "provider": job.provider, "provider_model": model},
                     synchronize_session=False)
            db.commit()
            db.refresh(job)
            if not moved:
                return job  # cancelled or deleted before anything was sent

            from .picture_change import opening_assets

            negative = effective_negative("video", job.negative_prompt or "")
            # Sound unless turned off: a Studio clip is used as it is (a
            # storyboard shot's sound is laid in by the renderer instead).
            audio = studio_clip_audio(job)
            settings_extra: dict = {"generate_audio": audio}
            if job.aspect_ratio:  # unset: the model's own default, as before
                settings_extra["aspect_ratio"] = job.aspect_ratio
            strategy = "input_references"
            first = studio_first_frame(db, job, negative)
            opens_on = [] if first is not None else opening_assets(
                db, model, strategy, _asset_ids(job.reference_asset_ids_json))
            check_start_picture(db, job, negative, opens_on)
            refs = filtered_opening(db, job, refs, opens_on, negative)
            if first is not None:
                # "Animate this": the clip starts on that picture. Frame
                # images and input references don't mix, so it is the one
                # picture sent (it already shows whoever is in it).
                refs, strategy = [first], "frame_images"

            def start(callback):
                return video.submit(
                    model=model, prompt=job.prompt, references=refs,
                    negative_prompt=negative, reference_strategy=strategy,
                    duration_seconds=float(job.duration_seconds or 5.0),
                    settings={**settings_extra, **({"callback_url": callback} if callback else {})} or None,
                )

            if _studio_job_deleted(db, job.id):
                db.rollback()
                return job
            # "audio" prices the clip with or without sound where that differs.
            vj = video_jobs.submit(db, purpose="studio", ref_id=job.id, project_id=None, start=start,
                                   context={"audio": audio}, webhooks=uses_webhooks(model), model=model)
            job.provider_job_id = vj.provider_job_id
            db.refresh(job)
            return job
        db.commit()
        return job
    except Exception as e:  # noqa: BLE001
        db.rollback()
        values: dict = {"status": "failed", "error": str(e)[:500]}
        # A Sogni edit that started and then failed says which editor it
        # was tried on; a start Sogni refused ran nothing, so says nothing.
        ran_on = _ran_on(image)
        if ran_on:
            values["options_json"] = _options_with_ran_on(job.options_json, ran_on)
        # Only a job still running gets the failure; a deleted (or
        # cancelled) one keeps its state.
        failed = db.query(models.AssetGenerationJob).filter(
            models.AssetGenerationJob.id == job_id,
            models.AssetGenerationJob.status.in_(STUDIO_RUNNING),
        ).update(values, synchronize_session=False)
        if failed:
            row = db.get(models.AssetGenerationJob, job_id)
            if row is not None:
                events.studio_event(db, row, "failed", error=str(e))
        db.commit()
        if failed:
            studio_failed_alert(str(e))
        raise


PICK_AN_OWNER = "Pick a character or scene to save this picture to"


def save_studio_result_as_asset(
    db: Session,
    job: models.AssetGenerationJob,
    *,
    asset_type: Optional[str] = None,
    owner_kind: Optional[str] = None,
    owner_id: Optional[int] = None,
) -> models.Asset:
    """File a completed studio image into a cast member's asset library.

    Defaults to the job's own owner. Each call makes a new asset owning its
    own copy of the image, so one result can go to several characters and
    deleting the asset never takes the Studio result with it (or the other
    way round)."""
    if job.status not in ("completed", "saved") or not job.result_path:
        raise ValueError("studio job is not completed")
    if job.output_kind != "image":
        # We only file image results into the visual asset library; clips stay in /studio.
        raise ValueError("only image studio results can be saved as cast assets")
    import hashlib
    import uuid

    from .s3 import mirror_to_s3

    kind = owner_kind or job.owner_kind
    oid = owner_id if owner_id is not None else job.owner_id
    if kind == NOBODY:
        raise ValueError(PICK_AN_OWNER)
    if asset_type is None:
        asset_type = "lifestyle" if kind == "avatar" else "reference"
    src = Path(job.result_path)
    raw = src.read_bytes()
    ext, mime, width, height = storage.image_info(raw)
    # Same place uploads live, so the asset is an ordinary owned file.
    subdir = get_settings().data_path / "uploads" / kind / str(oid)
    subdir.mkdir(parents=True, exist_ok=True)
    dest = subdir / f"{uuid.uuid4().hex}.{ext}"
    dest.write_bytes(raw)
    mirror_to_s3(dest, content_type=mime)
    asset = models.Asset(
        owner_kind=kind,
        avatar_id=oid if kind == "avatar" else None,
        ingredient_id=oid if kind == "ingredient" else None,
        asset_type=asset_type,
        original_filename=src.name,
        file_path=str(dest),
        mime_type=mime,
        width=width,
        height=height,
        checksum=hashlib.sha256(raw).hexdigest(),
        source="generated",
        generation_job_id=job.id,
    )
    db.add(asset)
    db.flush()
    job.result_asset_id = asset.id
    job.status = "saved"
    if job.for_avatar_id is None and job.for_ingredient_id is None:
        job.for_avatar_id, job.for_ingredient_id = asset.avatar_id, asset.ingredient_id
    job.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(asset)
    if kind == "avatar":
        from . import cast_pictures

        # A ticked character's new picture is checked off this request.
        cast_pictures.picture_added(oid, asset)
    return asset


# --- Custom model training ---


def run_training_job(db: Session, job_id: int) -> None:
    """Drive a CustomModel row through submit → poll → terminal.

    Picks the right TrainingProvider based on `kind` via the registry,
    so a `voice_clone` against a configured ElevenLabs key hits Voice
    Lab, `character_lora` against Replicate hits Replicate, everything
    else falls back to the mock provider that's deterministic + instant.

    Side effects on success:
      - cm.status = 'completed', cm.provider_model_id = trained id
      - For voice clones, the owning Avatar's `elevenlabs_voice_id` is
        set to the cloned voice so the existing TTS path uses it.
    """
    from time import sleep

    from ..providers import get_training
    from ..providers.base import TrainingAsset

    cm = db.get(models.CustomModel, job_id)
    if cm is None:
        raise ValueError(f"custom_model {job_id} not found")

    cm.status = "training"
    events.training_event(db, cm, "started")
    db.commit()

    try:
        provider = get_training(cm.kind)
        assets = (
            db.query(models.Asset)
            .filter(models.Asset.id.in_(cm.training_asset_ids_json or []))
            .all()
        )
        if not assets:
            raise ValueError("no training assets resolved")
        ta = [
            TrainingAsset(
                local_path=a.file_path, mime_type=a.mime_type, asset_id=a.id
            )
            for a in assets
        ]
        submitted = provider.submit(
            kind=cm.kind, name=cm.name or "untitled", assets=ta, config=cm.config_json or {}
        )
        cm.provider = submitted.provider
        cm.provider_job_id = submitted.provider_job_id
        db.commit()

        # Poll until terminal. Mock returns succeeded on the 2nd call;
        # real providers take minutes/hours.
        deadline = 60 * 60 * 2  # 2 hours
        elapsed = 0
        while True:
            st = provider.poll(submitted)
            cm.progress = max(cm.progress, st.progress)
            db.commit()
            if st.state == "succeeded":
                cm.status = "completed"
                cm.provider_model_id = st.provider_model_id
                cm.progress = 1.0
                cm.cost_usd = st.cost_usd
                cm.completed_at = datetime.utcnow()
                # Voice clones: write the voice id back onto the avatar so
                # the existing TTS rendering path uses the cloned voice.
                if cm.kind == "voice_clone" and cm.owner_kind == "avatar":
                    av = db.get(models.Avatar, cm.owner_id)
                    if av is not None:
                        av.elevenlabs_voice_id = st.provider_model_id
                        av.default_voice_provider = "elevenlabs"
                events.training_event(db, cm, "completed")
                db.commit()
                if cm.cost_usd and not type(provider).__name__.startswith("Mock"):
                    from . import spend

                    spend.record(provider="replicate" if "Replicate" in type(provider).__name__ else "elevenlabs",
                                 kind="training", model=cm.kind, cost=cm.cost_usd,
                                 is_estimate=True, source="rate_card", ref=f"custom_model:{cm.id}",
                                 note="GPU seconds × rate")
                _log_provider_call(
                    db,
                    project_id=0,
                    provider=type(provider).__name__,
                    endpoint="training.complete",
                    request_summary={"kind": cm.kind, "asset_ids": cm.training_asset_ids_json},
                    response_summary={"model_id": cm.provider_model_id, "cost": cm.cost_usd},
                )
                return
            if st.state == "failed":
                cm.status = "failed"
                cm.error = st.error or "training failed"
                _training_failed(db, cm)
                _log_provider_call(
                    db,
                    project_id=0,
                    provider=type(provider).__name__,
                    endpoint="training.failed",
                    request_summary={"kind": cm.kind},
                    response_summary={"error": cm.error},
                    status="error",
                )
                return
            if elapsed > deadline:
                cm.status = "failed"
                cm.error = f"polling timed out after {deadline}s"
                _training_failed(db, cm)
                return
            sleep(2)
            elapsed += 2

    except Exception as e:  # noqa: BLE001
        cm.status = "failed"
        cm.error = str(e)[:500]
        _training_failed(db, cm)
        raise


def _training_failed(db: Session, cm: models.CustomModel) -> None:
    """Commit a failed training run, with its event and an ops alert."""
    events.training_event(db, cm, "failed", error=cm.error)
    db.commit()
    alerts.send(f"training-failed:{cm.id}", f"Training failed: {cm.name or cm.id}", (cm.error or "")[:600])


def on_studio_clip_ready(db: Session, vjob: models.VideoJob) -> None:
    job = db.get(models.AssetGenerationJob, vjob.ref_id)
    if job is None or job.status == STUDIO_DELETED:
        # The Studio job was deleted while the clip was rendering: nothing
        # will ever show this download, so don't leave it on disk.
        if vjob.result_path:
            Path(vjob.result_path).unlink(missing_ok=True)
        return
    if job.status != "polling":
        # Cancelled (or already finished): the clip was billed and its spend
        # recorded, but nothing shows it.
        if vjob.result_path:
            Path(vjob.result_path).unlink(missing_ok=True)
        return
    from sqlalchemy import update as _update

    from .renderer import _probe_duration, _probe_size

    data = Path(vjob.result_path).read_bytes()
    path = storage.save_generated_bytes(data, extension="mp4", subdir_name="clips")
    try:
        size = _probe_size(path)
        duration = _probe_duration(path)
        # Claimed atomically: two sweepers (or the handler and a sweeper)
        # applying the same clip save it once and announce it once.
        Job = models.AssetGenerationJob
        won = db.execute(_update(Job).where(Job.id == job.id, Job.status == "polling").values(
            result_path=str(path),
            result_width=size[0] if size else None, result_height=size[1] if size else None,
            result_duration_seconds=round(duration, 3) if duration > 0 else None,
            status="completed", error="", updated_at=datetime.utcnow(),
        )).rowcount
        if won != 1:
            db.rollback()
            Path(path).unlink(missing_ok=True)
            return
        db.refresh(job)
        # "Continue this clip" with "Join with the original": the join is
        # added in this same transaction, so only the completion that won
        # the claim above makes it, exactly once (video_ops.plan_auto_join).
        join = _plan_auto_join(db, job)
        events.studio_event(db, job, "completed")
        db.commit()
    except Exception:
        # Nothing saved: drop the copy and keep the provider's file, so the
        # sweeper's retry can still apply the clip.
        db.rollback()
        Path(path).unlink(missing_ok=True)
        raise
    Path(vjob.result_path).unlink(missing_ok=True)  # only once the clip is saved
    if join is not None:
        from . import video_ops

        video_ops.queue_join(db, join)


def _plan_auto_join(db: Session, job: models.AssetGenerationJob) -> Optional[models.AssetGenerationJob]:
    """video_ops.plan_auto_join, but a fault in it never costs the paid clip:
    it runs in a savepoint, so a failed insert (a constraint, a lost
    serialization) rolls back only the join, and it is noted on the clip
    instead (the clip still completes in the caller's transaction)."""
    from . import video_ops

    try:
        with db.begin_nested():
            return video_ops.plan_auto_join(db, job)
    except Exception:  # noqa: BLE001
        log.exception("studio job %s: couldn't plan the join with the original", job.id)
        opts = {k: v for k, v in (job.options_json or {}).items() if k != video_ops.JOIN_JOB}
        job.options_json = {**opts, video_ops.JOIN_NOTE: "Not joined: something went wrong"}
        return None


def on_studio_clip_failed(db: Session, vjob: models.VideoJob) -> None:
    job = db.get(models.AssetGenerationJob, vjob.ref_id)
    if job is None or job.status != "polling":
        return  # deleted, cancelled or already finished
    job.status = "failed"
    job.error = vjob.error[:500]
    events.studio_event(db, job, "failed", error=vjob.error)
    db.commit()
    studio_failed_alert(vjob.error)
